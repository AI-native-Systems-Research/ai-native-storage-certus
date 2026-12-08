package certusblis

import (
	"sort"
	"time"

	"github.com/AI-native-Systems-Research/ai-native-storage-certus/sim/certus-blis/policy"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
	"github.com/inference-sim/inference-sim/substrate/contracts/kernel"
)

// An op is one shm-queue request on an engine's channel. A TP=1 vLLM process claims one
// channel for its scheduler and worker together (spec.py:232-243), so an engine has at most
// one request in flight; an instance has `channels` worker slots, so at most that many
// requests are served at once (main.rs:148). A request that cannot start waits, FIFO, until
// the op ahead of it replies — a parked continuation, resumed by that reply.
//
// The server-side effect of an op happens when it starts being served; its reply arrives one
// control round trip (timing.control_rtt_us) after its server-side work is done.
type opKind int

const (
	opReserve opKind = iota
	opCopy
	opCommit
	opPin
	opLookup
)

type op struct {
	kind opKind
	job  *job
	slot int
	// estEnd is when the op is expected to reply, as far as it is known: exact for a round
	// trip or a device phase, a lower bound once a flow is in flight (its AloneTime; the
	// arbiter may stretch it), and 0 (unknown) while a RESERVE is parked in backpressure.
	estEnd Time
}

// job is one load or store as the store tracks it.
type job struct {
	id   kvstore.JobID // the simulator-assigned job.ID (unique per store), never Job.Transfer
	eng  *engineState
	load bool
	keys []kvstore.Key
	ok   bool

	// store: RESERVE progress over the expanded (key, rank) list
	op        *op
	ent       int // next entry of keys x ranks to reserve
	entOK     []bool
	deadline  Time
	chain     bool  // the current entry has failed and is retrying
	t0        Time  // first failed attempt of the current entry
	lastTick  int64 // retry index of the last attempt (0 = t0)
	dropTimer *timer
	tickTimer *timer
	reserved  []*block // committed together by COMMIT
	storedKey []kvstore.Key

	// load
	pinned   []*block
	promote  []*block
	served   []int // per rank: blocks served
	nserved  int   // logical keys with at least one rank served
	gpuBytes int64
}

func (s *store) submit(o *op) {
	es := o.job.eng
	es.queue = append(es.queue, o)
	s.markReady(es)
	s.dispatch()
}

func (s *store) markReady(es *engineState) {
	if !es.busy && !es.inReady && len(es.queue) > 0 {
		es.inReady = true
		s.ready = append(s.ready, es)
	}
}

// dispatch starts queued ops while the instance has a free worker slot. An engine whose
// channel the scheduler holds (syncUntil) waits for it, keeping its place in the ready list.
func (s *store) dispatch() {
	for len(s.freeChans) > 0 {
		i := -1
		for k, es := range s.ready {
			if es.syncUntil <= s.now {
				i = k
				break
			}
			s.armSync(es, s.now)
		}
		if i < 0 {
			return
		}
		es := s.ready[i]
		s.ready = append(s.ready[:i], s.ready[i+1:]...)
		es.inReady = false
		o := es.queue[0]
		es.queue = es.queue[1:]
		es.busy = true
		es.cur = o
		o.slot = s.freeChans[0]
		s.freeChans = s.freeChans[1:]
		s.startOp(o)
	}
}

// armSync re-dispatches when the scheduler's hold on an engine's channel ends, if the engine
// has requests waiting for it.
//
// now is the calling instant. It is s.now for an action-returning call, which enters at its
// instant, but not for Lookup, which runs nothing and so leaves s.now at the last call that did: a
// hold that ends at or before the caller's instant is over and needs no wake, and one armed there
// would make NextWake answer that instant.
func (s *store) armSync(es *engineState, now Time) {
	if len(es.queue) == 0 || es.busy || es.syncUntil <= now || es.syncTimer.live() {
		return
	}
	es.syncTimer = s.at(es.syncUntil, s.dispatch)
}

// schedulerStart is when a synchronous scheduler request issued at now gets the engine's
// channel: after the op in flight on the channel (it reaches the head of the channel ahead of
// queued worker requests), and, if the engine has no op in flight and the instance has no free
// worker slot, after the first in-flight op of the instance is expected to reply. The
// scheduler's own earlier requests are the caller's to order (syncRequest).
func (s *store) schedulerStart(es *engineState, now Time) Time {
	t := now
	if es.busy {
		return max(t, estEnd(es.cur, now))
	}
	if len(s.freeChans) == 0 {
		first := Time(-1)
		for _, o := range s.engines {
			if o.busy {
				if e := estEnd(o.cur, now); first < 0 || e < first {
					first = e
				}
			}
		}
		t = max(t, first)
	}
	return t
}

func estEnd(o *op, now Time) Time {
	if o == nil || o.estEnd == 0 {
		return now
	}
	return max(o.estEnd, now)
}

func (s *store) finishOp(o *op) {
	es := o.job.eng
	es.busy = false
	es.cur = nil
	s.freeChans = append(s.freeChans, o.slot)
	sort.Ints(s.freeChans)
	s.markReady(es)
	s.dispatch()
}

func (s *store) rtt() Time { return usCeil(s.p.controlRTT) }

// reply ends an op one round trip from now, then runs then.
func (s *store) reply(o *op, then func()) {
	done := func() {
		s.finishOp(o)
		if then != nil {
			then()
		}
	}
	o.estEnd = s.now + s.rtt()
	if d := s.rtt(); d > 0 {
		s.after(d, done)
	} else {
		done()
	}
}

func (s *store) startOp(o *op) {
	switch o.kind {
	case opReserve:
		s.startReserve(o)
	case opCopy:
		s.startCopy(o)
	case opCommit:
		s.startCommit(o)
	case opPin:
		s.startPin(o)
	case opLookup:
		s.startLookup(o)
	}
}

// --- store: RESERVE with backpressure (dispatcher lib.rs:3900-3975, translate.rs:859-908) ---

func (s *store) startReserve(o *op) {
	j := o.job
	j.op = o
	j.entOK = make([]bool, len(j.keys)*j.eng.layout.Ranks)
	// One backpressure budget for the whole batch (translate.rs:880).
	j.deadline = s.now + s.p.backpressure
	s.runReserve(j)
}

func (s *store) entry(j *job, i int) blockID {
	r := j.eng.layout.Ranks
	return blockID{key: j.keys[i/r], rank: i % r}
}

// runReserve reserves the batch's entries in order until one must wait or all are done.
func (s *store) runReserve(j *job) {
	for j.ent < len(j.entOK) {
		if !s.attemptReserve(j) {
			return // parked
		}
	}
	s.finishReserve(j)
}

// attemptReserve makes one reserve attempt for the current entry at now. It returns false when
// the entry parks to retry.
func (s *store) attemptReserve(j *job) bool {
	bid := s.entry(j, j.ent)
	b := s.getOrCreate(bid)
	switch s.evictAndInsert(b) {
	case reserved:
		b.pending = true
		j.entOK[j.ent] = true
	case alreadyExists:
		// Someone else holds a slot for the key: refused before evicting, and counted
		// (lib.rs:3966-3973); no backpressure.
		s.ctr.alreadyResident++
	case allocationFailed:
		if s.now < j.deadline {
			s.ctr.backpressure++
			s.park(j)
			return false
		}
		// Past the batch deadline: the connector drops the key, and no server counter sees it
		// (design section 10). The model counts it in a model-only series.
		s.ctr.modelDropsAfterBackpressure++
		s.gc(b)
	}
	j.ent++
	j.chain = false
	return true
}

// park waits for the retry that can succeed. The server retries every poll interval
// (lib.rs:3948) while holding the request; a retry can succeed only after something frees a
// slot or makes a DRAM entry demotable, so instead of polling the model arms only (a) the
// retry tick after such a change (kick) and (b) the first tick at or past the deadline, whose
// attempt fails the entry. The retries in between, which would have failed, are counted as
// backpressure events when the entry resumes.
func (s *store) park(j *job) {
	j.op.estEnd = 0 // the reply waits on another party: not known
	if !j.chain {
		j.chain = true
		j.t0 = s.now
		j.lastTick = 0
	}
	s.parked = append(s.parked, j)
	m := s.deadlineTick(j)
	j.dropTimer = s.at(j.t0+Time(m)*s.p.bpPoll, func() { s.resume(j, m) })
}

// deadlineTick is the index of the first retry at or past the batch deadline.
func (s *store) deadlineTick(j *job) int64 {
	return divCeil(int64(j.deadline-j.t0), int64(s.p.bpPoll))
}

func (s *store) unpark(j *job) {
	if j.dropTimer.live() {
		j.dropTimer.cancel()
	}
	if j.tickTimer.live() {
		j.tickTimer.cancel()
	}
	j.dropTimer, j.tickTimer = nil, nil
	for i, p := range s.parked {
		if p == j {
			s.parked = append(s.parked[:i], s.parked[i+1:]...)
			break
		}
	}
}

// kick tells every parked reservation that a retry may now succeed: each arms its next retry
// tick, unless one is armed already or the next tick is its deadline tick.
func (s *store) kick() {
	for _, j := range s.parked {
		if j.tickTimer.live() {
			continue
		}
		n := int64(s.now-j.t0)/int64(s.p.bpPoll) + 1
		if n >= s.deadlineTick(j) {
			continue
		}
		j := j
		j.tickTimer = s.at(j.t0+Time(n)*s.p.bpPoll, func() { s.resume(j, n) })
	}
}

// resume is the retry at tick n.
func (s *store) resume(j *job, n int64) {
	s.unpark(j)
	if skipped := n - j.lastTick - 1; skipped > 0 {
		s.ctr.backpressure += uint64(skipped)
	}
	j.lastTick = n
	s.runReserve(j)
}

// finishReserve keeps the keys whose every rank reserved, aborts the rest (manager.py's
// orphan abort; its ABORT round trip is not charged), and replies.
func (s *store) finishReserve(j *job) {
	r := j.eng.layout.Ranks
	for i, k := range j.keys {
		all := true
		for x := 0; x < r; x++ {
			all = all && j.entOK[i*r+x]
		}
		for x := 0; x < r; x++ {
			b := s.get(blockID{k, x})
			if !j.entOK[i*r+x] {
				continue
			}
			if all {
				j.reserved = append(j.reserved, b)
			} else {
				s.freeSlot(b)
				s.gc(b)
			}
		}
		if all {
			j.storedKey = append(j.storedKey, k)
		}
	}
	s.reply(j.op, func() {
		if len(j.reserved) == 0 {
			s.emit(kvstore.CompleteJob{Job: j.id, OK: true})
			return
		}
		s.submit(&op{kind: opCopy, job: j})
	})
}

// copyCost is the device-phase cost of copying n keys in one direction, in us: the per-key
// cost (measured on contiguous slots) plus the per-piece cost of each piece beyond the first.
func copyCost(c copyParams, n int) float64 {
	return float64(n)*c.perKey + float64(n*(c.pieces-1))*c.perPiece
}

// demand is a copy of perRank[r] keys between DRAM and each rank's GPU, over that GPU's link
// to host memory; the ranks' copies run at once.
func (s *store) demand(es *engineState, perRank []int) kernel.TransferDemand {
	var ds []kernel.TransferDemand
	for r, n := range perRank {
		if n == 0 {
			continue
		}
		l := s.site.Host[es.gpus[r]]
		ds = append(ds, kernel.TransferDemand{
			Bytes: int64(n) * es.layout.KeyBytes,
			Links: []kernel.LinkUse{{Link: l.Link, BytesPerSecond: l.BytesPerSecond, Streams: 1}},
		})
	}
	return kernel.Concurrent(ds...)
}

// stagedCopy is one key's copy from the staging buffer to the engine's GPUs, alone on the
// slowest of their host links (serve_cold_staged copies one key per buffer checkout).
func (s *store) stagedCopy(es *engineState) Time {
	rate := 0.0
	for _, g := range es.gpus {
		if r := s.site.Host[g].BytesPerSecond; rate == 0 || r < rate {
			rate = r
		}
	}
	if rate <= 0 {
		return 0
	}
	return usCeil(float64(es.layout.KeyBytes) / rate * 1e6)
}

// deviceThenFlow waits until the device phase ends at `end`, starts the flow (if it moves
// anything), and runs then when the last byte lands.
func (s *store) deviceThenFlow(o *op, end Time, d kernel.TransferDemand, then func()) {
	o.estEnd = max(end, s.now) + usCeil(float64(d.AloneTime().Nanoseconds())/1e3)
	start := func() {
		if d.Bytes == 0 && len(d.Links) == 0 {
			then()
			return
		}
		s.startFlow(d, then)
	}
	if end > s.now {
		s.at(end, start)
	} else {
		start()
	}
}

// --- store: COPY_TO_STORE (dispatcher copy_gpu_to_memory_async, lib.rs:3977) ---

func (s *store) startCopy(o *op) {
	j := o.job
	perRank := make([]int, j.eng.layout.Ranks)
	for _, b := range j.reserved {
		s.touchMem(b) // mt.get refreshes the memory-tier pool
		perRank[b.bid.rank]++
	}
	end := s.now + s.rtt() + usCeil(copyCost(s.p.store, len(j.storedKey)))
	s.deviceThenFlow(o, end, s.demand(j.eng, perRank), func() {
		// The copy is done: vLLM's transfer completes, and its complete_store sends COMMIT and
		// records the keys as a commit group (manager.py:845-860).
		s.finishOp(o)
		s.emit(kvstore.CompleteJob{Job: j.id, OK: true})
		s.recordCommitGroup(j.eng, j.storedKey)
		s.submit(&op{kind: opCommit, job: j})
	})
}

// --- store: COMMIT (copy_gpu_to_memory_completed, lib.rs:4071-4173) ---

func (s *store) startCommit(o *op) {
	j := o.job
	committed := map[kvstore.Key]int{}
	for _, b := range j.reserved {
		if !b.pending || !b.slot {
			continue // aborted meanwhile
		}
		s.touchMem(b)
		b.pending = false
		if b.mapped {
			// The key gained a dispatch-map entry since the CHECK (AlreadyExists): the slot is
			// not the entry's, so it is freed and the key is not committed.
			s.freeSlot(b)
			continue
		}
		h, err := s.pol.Track(s.mapPol, b.id, policy.BlockSemantics{})
		if err != nil {
			panic(err)
		}
		b.mapped, b.mapH, b.inDRAM = true, h, true
		b.storer = j.eng
		// Pinned by its write-through (read_ref 1), queued round-robin per committing
		// worker thread (next_store_drive, lib.rs:662).
		b.refs++
		b.wt = true
		s.enqueueWrite(s.nextDrive(o.slot), b)
		committed[b.bid.key]++
	}
	for _, k := range j.storedKey {
		if committed[k] == j.eng.layout.Ranks {
			j.eng.events = append(j.eng.events, kvstore.StoreEvent{Key: k, Tier: s.p.eventTier})
		}
	}
	s.reply(o, nil)
}

// nextDrive is next_store_drive: a cursor per worker thread, seeded from a global counter.
func (s *store) nextDrive(slot int) int {
	if len(s.drives) <= 1 {
		return 0
	}
	if !s.cursorSet[slot] {
		s.cursorSet[slot] = true
		s.cursor[slot] = s.driveSeed
		s.driveSeed++
	}
	c := s.cursor[slot]
	s.cursor[slot]++
	return int(c % uint64(len(s.drives)))
}

// --- load: PIN (manager.py:899-938, promote=false; dispatch-map take_read) ---

func (s *store) startPin(o *op) {
	j := o.job
	for _, k := range j.keys {
		for r := 0; r < j.eng.layout.Ranks; r++ {
			b := s.get(blockID{k, r})
			if b == nil || !b.mapped {
				continue // PIN FAILURE: the LOOKUP will miss
			}
			b.refs++ // PIN refreshes neither pool
			j.pinned = append(j.pinned, b)
		}
	}
	s.reply(o, func() { s.submit(&op{kind: opLookup, job: j}) })
}

// --- load: LOOKUP (dispatcher lookup batch, lib.rs:2650-3110) ---

type coldRead struct {
	b      *block
	staged bool
}

func (s *store) startLookup(o *op) {
	j := o.job
	ranks := j.eng.layout.Ranks
	j.served = make([]int, ranks)
	var warmH []policy.Handle
	var cold []*block
	servedKey := make([]bool, len(j.keys))
	for i, k := range j.keys {
		for r := 0; r < ranks; r++ {
			b := s.get(blockID{k, r})
			if b == nil || !b.mapped {
				s.ctr.lookupMisses++
				j.ok = false
				continue
			}
			s.touchMap(b) // dm.lookup refreshes the map pool
			if b.inDRAM {
				warmH = append(warmH, b.mtH)
				s.ctr.lookupHits++
				if !s.fxServed(b) {
					s.ctr.lookupHitsDRAM++ // net of fetched serves (metrics.rs:286-288)
				}
				j.served[r]++
				servedKey[i] = true
				continue
			}
			cold = append(cold, b)
		}
	}
	// Warm hits' memory-tier recency is refreshed in one batch before the cold prep
	// (lib.rs:2769).
	_ = s.pol.BatchTouch(warmH)

	// Cold entries, per drive in drive order (the per_drive grouping, lib.rs:2850-2866):
	// allocate a slot (may evict); no slot -> staged.
	perDrive := make([][]coldRead, len(s.drives))
	for _, b := range cold {
		d := b.disk.drive
		perDrive[d] = append(perDrive[d], coldRead{b: b})
	}
	var promoted, staged []*block
	for d := range perDrive {
		for i := range perDrive[d] {
			cr := &perDrive[d][i]
			switch s.evictAndInsert(cr.b) {
			case reserved:
				cr.b.promoting = true
				promoted = append(promoted, cr.b)
			case allocationFailed:
				cr.staged = true
				staged = append(staged, cr.b)
			case alreadyExists:
				// Another slot holds the key (a concurrent promotion or store): the dispatcher
				// records this as a prep failure, so the key's load fails (lib.rs:2935).
				s.ctr.lookupErrors++
				j.ok = false
				cr.b = nil
			}
		}
	}
	for _, b := range promoted {
		s.ctr.lookupHits++
		s.ctr.lookupHitsSSD++
		j.served[b.bid.rank]++
	}
	for _, b := range staged {
		s.ctr.lookupHits++
		s.ctr.lookupHitsSSD++
		j.served[b.bid.rank]++
	}
	j.promote = promoted
	for i, k := range j.keys {
		for r := 0; r < ranks && !servedKey[i]; r++ {
			if b := s.get(blockID{k, r}); b != nil && (b.promoting || containsBlock(staged, b)) {
				servedKey[i] = true
			}
		}
		if servedKey[i] {
			j.nserved++
		}
	}

	// Device phase, in the server's order (batch_lookup, lib.rs:2510-2512, 2764-3110): the
	// worker's per-key work (classify, the warm copies queued, the cold prep) comes first; then
	// the cold reads, a scatter-gather per drive; then the staging post-pass, one key at a
	// time through one staging buffer (SSD -> staging -> GPU), after the scatter-gather.
	issueEnd := s.now + usCeil(copyCost(s.p.load, j.nserved))
	diskEnd := issueEnd
	for d, crs := range perDrive {
		var bytes, cmds int64
		for _, cr := range crs {
			if cr.b == nil || cr.staged {
				continue
			}
			a := s.drives[d].aligned(s.slotBytes)
			bytes += a
			cmds += divCeil(a, s.drives[d].p.readChunk)
		}
		if bytes > 0 {
			diskEnd = maxTime(diskEnd, s.drives[d].read(issueEnd, bytes, cmds, &s.ctr))
		}
	}
	t := diskEnd
	for _, b := range staged {
		dr := s.drives[b.disk.drive]
		a := dr.aligned(s.slotBytes)
		t = dr.read(t, a, divCeil(a, dr.p.readChunk), &s.ctr)
		t += s.stagedCopy(j.eng) // the staging buffer's copy to the GPU, before its next read
	}
	diskEnd = maxTime(diskEnd, t)
	// The copies to the GPU overlap the reads: the warm copies drain while the drives read
	// (lib.rs:2764-2767), and each cold chunk is copied as it lands (the scatter-gather's
	// pipe streams). So the flow starts now, and the reads are its floor: the copies end at
	// the later of the reads' end and the bytes' time on the link. The reply, and its round
	// trip, follow the warm stream's sync (lib.rs:3109-3115). The last cold chunk's own copy
	// after its read is not added (a 128 KiB chunk).
	d := s.demand(j.eng, j.served)
	d.Floor = time.Duration(diskEnd-s.now) * time.Microsecond
	for _, n := range j.served {
		s.ctr.gpuBytes += uint64(n) * uint64(j.eng.layout.KeyBytes)
	}
	done := func() {
		for _, b := range j.promote {
			if b.promoting && b.slot && b.mapped {
				// promote_block_to_memory_tier: DRAM_CLEAN with the disk copy kept.
				b.promoting = false
				b.inDRAM = true
				s.ctr.promotions++
			}
		}
		s.finishOp(o)
		s.emit(kvstore.CompleteJob{Job: j.id, OK: j.ok})
		// complete_load -> UNPIN, at the completion instant (its round trip is not charged).
		for _, b := range j.pinned {
			s.release(b)
		}
		j.pinned = nil
	}
	s.deviceThenFlow(o, s.now, d, func() {
		if r := s.rtt(); r > 0 {
			s.at(s.now+r, done)
			return
		}
		done()
	})
	o.estEnd += s.rtt()
}

func containsBlock(bs []*block, b *block) bool {
	for _, x := range bs {
		if x == b {
			return true
		}
	}
	return false
}
