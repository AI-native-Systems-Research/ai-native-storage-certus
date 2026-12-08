package certusblis

// The disk tier: data drives, their extent managers' capacity, the write-through writers, the
// disk evictor and the extent managers' checkpoints.
//
// Reads and writes on one drive are modelled as independent queues: a FIFO of write-through
// jobs at queue depth 1 (one writer thread per drive, background.rs:47-55), and a FIFO of
// cold-read batches at queue depth `read_queue_depth`. The two do not slow each other; drive
// read/write interference is not modelled in v1.

import (
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
)

// extent is a published disk copy: the drive and region it lives in, and its slab.
type extent struct {
	drive  int
	region int
	slab   *slab
}

// slab is one slab of a region: a run of equal slots (extent-manager slab.rs). Utilisation
// counts allocated slabs, not slots (extent-manager lib.rs:707-717).
type slab struct {
	slots, used int
}

// region is one of a drive's 16 regions: whole-slab accounting over its buddy space, the
// non-full slab list in the order the size-class manager keeps it (slab.rs:101), and the
// frees that wait for the next checkpoint (region.rs:124-165).
type region struct {
	usable    int64
	slabBytes int64
	maxSlabs  int64
	slabs     int64
	nonFull   []*slab
	pending   []*slab
}

type drive struct {
	idx       int
	p         driveParams
	regions   []*region
	readFree  Time // the read queue is busy until here
	wq        []*block
	writing   bool
	usedBytes int64
}

func newDrive(idx int, p driveParams) *drive {
	d := &drive{idx: idx, p: p}
	// Partition math of the dispatcher's format (lib.rs:2068-2081): 16 regions, slabs of the
	// largest power of two of sectors not above region/16, at most 1 GiB.
	regionBytes := p.capacity / ExtentRegionCount
	blocks := regionBytes / ExtentSectorBytes
	slabBytes := ExtentMaxSlabBytes
	if t := blocks / 16; t > 0 {
		pow := int64(1)
		for pow*2 <= t {
			pow *= 2
		}
		slabBytes = min(pow*ExtentSectorBytes, ExtentMaxSlabBytes)
	}
	for i := 0; i < ExtentRegionCount; i++ {
		d.regions = append(d.regions, &region{usable: regionBytes, slabBytes: slabBytes, maxSlabs: regionBytes / slabBytes})
	}
	return d
}

// aligned is a slot's size on this drive, in whole sectors.
func (d *drive) aligned(b int64) int64 { return divCeil(b, ExtentSectorBytes) * ExtentSectorBytes }

// alloc reserves one element of `elem` bytes in region r (region.rs:41-95).
func (d *drive) alloc(r int, elem int64) *slab {
	rg := d.regions[r]
	if len(rg.nonFull) > 0 {
		sl := rg.nonFull[0]
		sl.used++
		if sl.used == sl.slots {
			rg.nonFull = rg.nonFull[1:]
		}
		return sl
	}
	if elem > rg.slabBytes || rg.slabs >= rg.maxSlabs {
		return nil
	}
	sl := &slab{slots: int(rg.slabBytes / elem), used: 1}
	rg.slabs++
	if sl.used < sl.slots {
		rg.nonFull = append(rg.nonFull, sl)
	}
	return sl
}

func (d *drive) flush() {
	for _, rg := range d.regions {
		for _, sl := range rg.pending {
			wasFull := sl.used == sl.slots
			sl.used--
			switch {
			case sl.used == 0:
				rg.slabs--
				for i, x := range rg.nonFull {
					if x == sl {
						rg.nonFull = append(rg.nonFull[:i], rg.nonFull[i+1:]...)
						break
					}
				}
			case wasFull:
				rg.nonFull = append(rg.nonFull, sl)
			}
		}
		rg.pending = nil
	}
}

func (d *drive) hasPending() bool {
	for _, rg := range d.regions {
		if len(rg.pending) > 0 {
			return true
		}
	}
	return false
}

// read queues one read batch of `bytes` in `cmds` commands at or after `from`, and returns
// when it is done: a per-command latency for each queue-depth-wide wave, plus the bytes at the
// drive's read rate.
func (d *drive) read(from Time, bytes, cmds int64, c *counters) Time {
	start := maxTime(from, d.readFree)
	waves := divCeil(cmds, int64(max(1, d.p.readQD)))
	end := start + usCeil(float64(waves)*d.p.readLat+bytesUs(bytes, d.p.readBps))
	d.readFree = end
	c.nvmeReadBytes += uint64(bytes)
	c.nvmeReadOps += uint64(cmds)
	return end
}

// --- write-through (dispatcher lib.rs:1588-1700, background.rs:47-55) ---

func (s *store) enqueueWrite(drv int, b *block) {
	d := s.drives[drv]
	d.wq = append(d.wq, b)
	if !d.writing {
		s.startWrite(d)
	}
}

func (s *store) startWrite(d *drive) {
	for len(d.wq) > 0 {
		b := d.wq[0]
		d.wq = d.wq[1:]
		a := d.aligned(s.slotBytes)
		sl := d.alloc(b.region, a)
		s.armEvictor()
		if sl == nil {
			// reserve_extent failed (region full, or space not yet returned by a checkpoint):
			// nothing is written, the pin is released, and the entry stays in DRAM with no
			// disk copy — DRAM_STUCK, never demotable (design section 10).
			s.ctr.writeThroughFailed++
			b.wt = false
			s.release(b)
			continue
		}
		segs := divCeil(a, d.p.maxTransfer)
		dur := usCeil(float64(segs)*d.p.writeLat + bytesUs(a, d.p.writeBps))
		d.writing = true
		done := func() {
			b.disk = &extent{drive: d.idx, region: b.region, slab: sl}
			b.wt = false
			s.ctr.nvmeWriteBytes += uint64(a)
			s.ctr.nvmeWriteOps += uint64(segs)
			d.writing = false
			s.release(b)
			s.kick() // the entry is demotable once nothing else pins it
			s.startWrite(d)
		}
		if dur > 0 {
			s.after(dur, done)
		} else {
			done()
		}
		return
	}
}

// --- disk evictor (background.rs:473-560) and checkpoints (extent-manager lib.rs:109,318) ---

func (s *store) diskUtilization() float64 {
	var used, capacity int64
	for _, d := range s.drives {
		for _, rg := range d.regions {
			used += rg.slabs * rg.slabBytes
			capacity += rg.usable
		}
	}
	if capacity == 0 {
		return 0
	}
	return float64(used) / float64(capacity)
}

// nextMultiple is the first multiple of period strictly after now: the evictor and the
// checkpoints run on fixed periods from the start of the run (t = 0).
func nextMultiple(now, period Time) Time { return (now/period + 1) * period }

// armEvictor arms the evictor's next period while the disk is at or above its threshold.
// Below the threshold the evictor's wake would do nothing, so none is armed.
func (s *store) armEvictor() {
	if s.p.evictThresh <= 0 || s.evictorTimer.live() || s.diskUtilization() < s.p.evictThresh {
		return
	}
	s.evictorTimer = s.at(nextMultiple(s.now, s.p.evictInterval), s.runEvictor)
}

func (s *store) runEvictor() {
	s.evictorTimer = nil
	if s.diskUtilization() < s.p.evictThresh {
		return
	}
	for _, k := range s.pol.EvictionCandidates(s.mapPol, s.p.evictBatch) {
		b := s.byID[k]
		if b == nil || !b.mapped {
			continue
		}
		s.touchMap(b) // its own dm.lookup refreshes the map pool
		if b.inDRAM {
			continue // still in the memory tier: hot, skipped
		}
		if b.refs > 0 {
			continue // dm.remove refuses a pinned entry
		}
		_ = s.pol.Remove(b.mapH)
		b.mapped = false
		if b.slot {
			s.freeSlot(b) // mt.remove: a no-op unless the key holds a slot
		}
		if b.disk != nil {
			rg := s.drives[b.disk.drive].regions[b.disk.region]
			rg.pending = append(rg.pending, b.disk.slab)
			b.disk = nil
		}
		s.ctr.evictions++
		s.ctr.evictionsFromSSD++
		if b.storer != nil {
			b.storer.events = append(b.storer.events, kvstore.StoreEvent{Key: b.bid.key, Removed: true, Tier: s.p.eventTier})
		}
		s.gc(b)
		if s.diskUtilization() < s.p.evictLow {
			break
		}
	}
	s.armCheckpoint()
	s.armEvictor()
}

func (s *store) armCheckpoint() {
	if s.checkpointTimer.live() {
		return
	}
	for _, d := range s.drives {
		if d.hasPending() {
			s.checkpointTimer = s.at(nextMultiple(s.now, s.p.checkpoint), s.runCheckpoint)
			return
		}
	}
}

func (s *store) runCheckpoint() {
	s.checkpointTimer = nil
	for _, d := range s.drives {
		d.flush()
	}
	if s.evictorTimer.live() && s.diskUtilization() < s.p.evictThresh {
		s.evictorTimer.cancel()
		s.evictorTimer = nil
	}
}
