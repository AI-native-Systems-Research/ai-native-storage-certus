package certusblis

// The background memory-tier evictor (dispatcher background.rs MemoryTierEvictor, lib.rs
// 2348-2372): DRAM to SSD demotion ahead of demand, on when --memory-tier-eviction-threshold is
// above 0 (the deployed arms left it at 0; design section 6).
//
// The server's thread polls every interval (2 s) while utilization is below the threshold. At
// or above it, each pass:
//   - scales its batch from 1x at the threshold to 8x at a full tier (1 + 7 * pressure^2);
//   - widens the scan up to 4x after dry passes, when most candidates are pinned;
//   - demotes the oldest memory-tier entries that are unpinned and persisted, stopping once
//     utilization falls below the low watermark;
//   - then sleeps 200 ms, or 500 ms after a pass that demoted nothing.
//
// The model arms the first pass at the next interval tick after utilization reaches the
// threshold, and stops when a pass finds it below.

func (s *store) memUtilization() float64 {
	if s.sp.memBytes <= 0 {
		return 0
	}
	return float64(s.usedSlots*s.slotAligned) / float64(s.sp.memBytes)
}

func (s *store) armDemoter() {
	d := s.p.demoter
	if d.threshold <= 0 || s.demoterTimer.live() || s.memUtilization() < d.threshold {
		return
	}
	s.demoterTimer = s.at(max(nextMultiple(s.now, d.interval), s.now+1), s.runDemoter)
}

func (s *store) runDemoter() {
	s.demoterTimer = nil
	d := s.p.demoter
	util := s.memUtilization()
	if util < d.threshold {
		s.demoterDry = 0
		return
	}
	pressure := 1.0
	if headroom := 1 - d.threshold; headroom > 0 {
		pressure = min((util-d.threshold)/headroom, 1)
	}
	batch := max(int(float64(d.batch)*(1+7*pressure*pressure)), 1)
	scan := batch * min(s.demoterDry+1, 4)
	demoted := 0
	for _, k := range s.pol.EvictionCandidates(s.memPool, scan) {
		b := s.byID[k]
		// try_evict_to_block refuses a reserved slot, a pinned entry, and one with no disk copy.
		if b == nil || !b.mapped || b.refs > 0 || !b.inDRAM || b.disk == nil {
			continue
		}
		b.inDRAM = false
		s.ctr.evictions++
		s.fxDropMark(b)
		s.freeSlot(b)
		demoted++
		if s.memUtilization() < d.lowWater {
			break
		}
	}
	next := Time(200_000)
	if demoted == 0 {
		s.demoterDry++
		next = 500_000
	} else {
		s.demoterDry = 0
	}
	s.demoterTimer = s.at(s.now+next, s.runDemoter)
}
