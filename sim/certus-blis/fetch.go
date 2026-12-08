package certusblis

import (
	"sort"

	"github.com/AI-native-Systems-Research/ai-native-storage-certus/sim/certus-blis/policy"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
	"github.com/inference-sim/inference-sim/substrate/contracts/kernel"
)

// Remote fetch (FETCH, design section 8): the connector's three phases, the requester's runs
// and windows, and the transfer endpoint's serving, between two of the plugin's own stores.
//
// The two ends are separate stores, each driven by the simulator on its own clock. They talk by
// arming work in each other (other.at): the simulator asks NextWake of every store of a plugin
// after any call into one of them, so the armed work runs in the other store's own call, at its
// instant, and returns its own actions. Every message is armed strictly after the arming
// instant (one-way latency of at least 1 us).

// --- the connector (manager.py:115-139, 454-642) ---

type fetchPhase int

const (
	fetchCollecting fetchPhase = iota // gathering the run of misses this step
	fetchSent                         // FETCH sent; run keys are pending until they land
	fetchDone                         // budget spent or FETCH refused: plain lookups
)

// connFetch is one request's fetch state in the connector (manager.py _Fetch).
type connFetch struct {
	phase    fetchPhase
	peer     *store
	deadline Time
	run      []kvstore.Key // logical keys answered HIT_PENDING while collecting, in order
	inRun    map[kvstore.Key]bool
	closed   bool
	started  map[kvstore.Key]bool // the trimmed run: keys whose every rank started
}

// fetchFor returns the request's fetch state, creating it at its first lookup, or nil when
// the request does not fetch (no peer resolves, the peer is this store, or fetch is off).
func (s *store) fetchFor(es *engineState, req kvstore.ReqContext, now Time) *connFetch {
	if !s.p.fetch.enabled || req.ID == "" {
		return nil
	}
	if f, ok := es.fetches[req.ID]; ok {
		return f
	}
	peer := s.pl.peerStore(req.Params)
	if peer == nil || peer == s {
		return nil
	}
	if es.fetches == nil {
		es.fetches = map[string]*connFetch{}
	}
	// The budget counts from the request's first lookup, whatever that key's state.
	f := &connFetch{peer: peer, deadline: now + s.p.fetch.budget, inRun: map[kvstore.Key]bool{}}
	es.fetches[req.ID] = f
	return f
}

// localState is a key's state across the engine's ranks, as CHECK answers it: resident on every
// rank, pending on some rank (a store or a fetch reserved it), or missing.
type localState int

const (
	keyMissing localState = iota
	keyPending
	keyResident
)

func (s *store) localState(es *engineState, k kvstore.Key) localState {
	st := keyResident
	for r := 0; r < es.layout.Ranks; r++ {
		b := s.get(blockID{k, r})
		switch {
		case b != nil && b.pending:
			return keyPending
		case b == nil || !b.mapped:
			st = keyMissing
		default:
			s.touchMap(b)
		}
	}
	return st
}

// fetchLookup answers one key for a request that fetches, or reports false when the plain
// lookup answers it (the done phase, or a key outside the run once sent).
func (s *store) fetchLookup(es *engineState, f *connFetch, k kvstore.Key, now Time) (kvstore.LookupResult, bool) {
	if f.phase != fetchDone && now >= f.deadline {
		f.phase = fetchDone // budget spent: vLLM loads what landed and recomputes the rest
	}
	switch f.phase {
	case fetchCollecting:
		switch s.localState(es, k) {
		case keyResident:
			if len(f.run) > 0 {
				f.closed = true // the first key that is not a miss closes the run
			}
			return kvstore.Hit, true
		case keyPending:
			return kvstore.Miss, true // in someone else's store: not fetched
		}
		if f.closed {
			return kvstore.Miss, true
		}
		if !f.inRun[k] {
			f.inRun[k] = true
			f.run = append(f.run, k)
		}
		return kvstore.HitPending, true
	case fetchSent:
		if !f.started[k] {
			return 0, false
		}
		switch s.localState(es, k) {
		case keyPending:
			return kvstore.HitPending, true
		case keyResident:
			return kvstore.Hit, true
		}
		return kvstore.Miss, true
	}
	return 0, false
}

// sendFetches is _send_fetches at on_schedule_end: one synchronous FETCH op per request whose
// run was gathered this step, in request order; the run is trimmed to its leading logical keys
// whose every rank started, and the budget grows by the per-key allowance.
func (s *store) sendFetches(es *engineState, now Time) kvstore.SchedulerCost {
	var ids []string
	for id, f := range es.fetches {
		if f.phase == fetchCollecting && len(f.run) > 0 {
			ids = append(ids, id)
		}
	}
	sort.Strings(ids)
	var cost kvstore.SchedulerCost
	for _, id := range ids {
		f := es.fetches[id]
		cost += s.syncRequest(es, now, 1, 0)
		ranks := es.layout.Ranks
		var bids []blockID
		for _, k := range f.run {
			for r := 0; r < ranks; r++ {
				bids = append(bids, blockID{k, r})
			}
		}
		n, ok := s.fxStart(bids, f.peer)
		if !ok {
			f.phase = fetchDone // refused: never retried
			continue
		}
		f.started = map[kvstore.Key]bool{}
		for _, k := range f.run[:n/ranks] {
			f.started[k] = true
		}
		f.deadline += usCeil(s.p.fetch.budgetPerKey * float64(len(f.started)*ranks))
		f.phase = fetchSent
	}
	s.armSync(es, now)
	return cost
}

// --- the requester (lib/shmq-dispatcher/src/fetch.rs) ---

type fetchCounters struct {
	requests, keysRequested, keysStarted, notStarted uint64
	hits, bytes, misses, failed, truncated           uint64
	windowWaits, lookupHitsFetched, fetchedUnused    uint64
}

// fetchRun is one FETCH's run at the requester: its keys in order, issued window by window.
type fetchRun struct {
	peer       *store
	keys       []blockID
	next       int // next key to issue
	inWindow   int64
	outMsgs    int // the window's messages not yet replied
	cut        bool
	waiting    bool // in the global cap's FIFO
	windowKeys []*block
}

// requester is a store's fetch state as the requesting side.
type requester struct {
	inflight int64
	waiting  []*fetchRun
	owned    map[blockID]*fetchRun
	marks    map[blockID]Time // Fetched marks, by expiry
	conns    map[*store]*fetchConn
	ctr      fetchCounters
}

// fetchConn is the requester's connection to one responder: its message credits.
type fetchConn struct {
	credits int
	queue   []*fetchMsg
}

type fetchMsg struct {
	run     *fetchRun
	blocks  []*block // the requester's reserved slots, in order
	outcome []bool   // per entry, set by the responder: served
	left    int      // entries the responder has not finished
	extra   Time     // added to the message's one-way latency (the far-socket crossing)
}

func (s *store) fx() *requester {
	if s.req == nil {
		s.req = &requester{owned: map[blockID]*fetchRun{}, marks: map[blockID]Time{}, conns: map[*store]*fetchConn{}}
	}
	return s.req
}

// fxStart is Fetcher::start (fetch.rs:180-236): it refuses a FETCH above max_keys, then starts
// the leading keys that are not store-pending, not resident and not owned by another run, and
// says how many started.
func (s *store) fxStart(bids []blockID, peer *store) (int, bool) {
	q := s.fx()
	if len(bids) > s.p.fetch.maxKeys {
		return 0, false // TOO_MANY: nothing starts, not counted as a request
	}
	q.ctr.requests++
	q.ctr.keysRequested += uint64(len(bids))
	n := 0
	for _, bid := range bids {
		if b := s.get(bid); b != nil && (b.pending || b.mapped) {
			break
		}
		if _, owned := q.owned[bid]; owned {
			break
		}
		n++
	}
	q.ctr.keysStarted += uint64(n)
	q.ctr.notStarted += uint64(len(bids) - n)
	if n == 0 {
		return 0, true
	}
	run := &fetchRun{peer: peer, keys: append([]blockID(nil), bids[:n]...)}
	for _, bid := range run.keys {
		q.owned[bid] = run
	}
	s.fxIssue(run)
	return n, true
}

// fxIssue issues the run's next window (fetch.rs:240-310): slots reserved one at a time with no
// backpressure wait (a refused reservation cuts the run), at most the window's bytes per run
// (the first key always fits) and the global cap across runs; a run the cap blocks with
// nothing in flight waits, FIFO.
func (s *store) fxIssue(run *fetchRun) {
	q := s.fx()
	var batch []*block
	for run.next < len(run.keys) && !run.cut {
		need := s.slotAligned
		if run.inWindow > 0 && run.inWindow+need > s.p.fetch.window {
			break
		}
		if q.inflight+need > s.p.fetch.inflight {
			if run.inWindow == 0 && !run.waiting {
				run.waiting = true
				q.waiting = append(q.waiting, run)
				q.ctr.windowWaits++
			}
			break
		}
		bid := run.keys[run.next]
		b := s.getOrCreate(bid)
		if s.evictAndInsert(b) != reserved {
			s.gc(b)
			s.fxCut(run)
			break
		}
		b.pending = true
		run.next++
		run.inWindow += need
		q.inflight += need
		batch = append(batch, b)
	}
	if len(batch) == 0 {
		return
	}
	run.windowKeys = batch
	// One transfer call per window, cut into messages of at most message_entries entries.
	for i := 0; i < len(batch); i += s.p.fetch.msgEntries {
		end := min(i+s.p.fetch.msgEntries, len(batch))
		m := &fetchMsg{run: run, blocks: batch[i:end]}
		m.outcome = make([]bool, len(m.blocks))
		m.left = len(m.blocks)
		if i == 0 && s.farFromNIC() {
			m.extra = usCeil(s.p.fetch.farSock) // once per window: the far socket's crossing
		}
		run.outMsgs++
		s.fxSend(m)
	}
}

// fxCut ends a run at its next key: every key not yet issued is truncated.
func (s *store) fxCut(run *fetchRun) {
	q := s.fx()
	if run.cut {
		return
	}
	run.cut = true
	for _, bid := range run.keys[run.next:] {
		delete(q.owned, bid)
		q.ctr.truncated++
	}
	run.next = len(run.keys)
}

func (s *store) conn(peer *store) *fetchConn {
	q := s.fx()
	c := q.conns[peer]
	if c == nil {
		c = &fetchConn{credits: s.p.fetch.msgCredits}
		q.conns[peer] = c
	}
	return c
}

// fxSend sends a message when a credit is free; otherwise it queues behind the connection's
// earlier messages.
func (s *store) fxSend(m *fetchMsg) {
	c := s.conn(m.run.peer)
	if c.credits == 0 {
		c.queue = append(c.queue, m)
		return
	}
	c.credits--
	lat := s.oneWay() + m.extra
	peer := m.run.peer
	peer.at(s.now+lat, func() { peer.svServe(s, m) })
}

func (s *store) oneWay() Time { return max(1, usCeil(s.p.fetch.oneWay)) }

func (s *store) farFromNIC() bool {
	return s.sp.socketIdx != s.pl.nicSocket(s.site.Node)
}

// fxReply is the responder's reply to a message, at the requester (fetch.rs:325-389): a hit is
// published like a committed store (an entry pinned by its write-through, a Fetched mark); a
// miss releases its slot and cuts the run; a hit after a miss in the same window is still
// published. When the window's last reply is in, the run issues its next window, and freed
// headroom goes to this run first, then to the waiting runs.
func (s *store) fxReply(m *fetchMsg) {
	q := s.fx()
	run := m.run
	for i, b := range m.blocks {
		delete(q.owned, b.bid)
		if !b.slot || !b.pending {
			continue // its slot was taken back meanwhile
		}
		if m.outcome[i] {
			b.pending = false
			h, err := s.pol.Track(s.mapPol, b.id, policy.BlockSemantics{})
			if err != nil {
				panic(err)
			}
			b.mapped, b.mapH, b.inDRAM = true, h, true
			b.refs++
			b.wt = true
			s.enqueueWrite(s.nextDrive(0), b)
			q.marks[b.bid] = s.now + s.p.fetch.markTTL
			q.ctr.hits++
			q.ctr.bytes += uint64(s.slotBytes)
		} else {
			s.freeSlot(b)
			s.gc(b)
			q.ctr.misses++
			s.fxCut(run)
		}
	}
	c := s.conn(run.peer)
	c.credits++
	if len(c.queue) > 0 {
		next := c.queue[0]
		c.queue = c.queue[1:]
		s.fxSend(next)
	}
	run.outMsgs--
	if run.outMsgs > 0 {
		return
	}
	q.inflight -= run.inWindow
	run.inWindow = 0
	run.windowKeys = nil
	if run.next < len(run.keys) && !run.cut {
		s.fxIssue(run)
	}
	for len(q.waiting) > 0 {
		w := q.waiting[0]
		if q.inflight+s.slotAligned > s.p.fetch.inflight {
			break
		}
		q.waiting = q.waiting[1:]
		w.waiting = false
		s.fxIssue(w)
	}
}

// fxServed attributes a load's serve of a block from the memory tier (attribute,
// fetch.rs:417-441): the first serve of a marked block counts as fetched, not as a DRAM hit; an
// expired mark counts as unused. It reports whether the serve was a fetched one.
func (s *store) fxServed(b *block) bool {
	if s.req == nil {
		return false
	}
	exp, ok := s.req.marks[b.bid]
	if !ok {
		return false
	}
	delete(s.req.marks, b.bid)
	if s.now >= exp {
		s.req.ctr.fetchedUnused++
		return false
	}
	s.req.ctr.lookupHitsFetched++
	return true
}

// fxDropMark is a marked block leaving the memory tier unserved: an unused fetch.
func (s *store) fxDropMark(b *block) {
	if s.req == nil {
		return
	}
	if _, ok := s.req.marks[b.bid]; ok {
		delete(s.req.marks, b.bid)
		s.req.ctr.fetchedUnused++
	}
}

// --- the responder (components/certus-transfer-endpoint) ---

// responder is a store's state as the serving side: its block readers and bounce reserve, and
// per requester its send credits and the writes waiting for one.
type responder struct {
	readers   int
	bounce    int64
	bounceCap int64
	deferred  []*svEntry
	conns     map[*store]*svConn
}

type svConn struct {
	credits int
	queue   []*svWrite
}

type svEntry struct {
	from *store
	m    *fetchMsg
	i    int
}

type svWrite struct {
	e      *svEntry
	bounce bool   // the bytes are in the bounce reserve (freed when the write completes)
	pinned *block // the responder's block, unpinned when the write completes (DRAM serving)
}

func (s *store) sv() *responder {
	if s.resp == nil {
		bounce := min(s.p.fetch.bounce, s.sp.memBytes/8)
		s.resp = &responder{readers: s.p.fetch.readers, bounce: bounce, bounceCap: bounce, conns: map[*store]*svConn{}}
	}
	return s.resp
}

// svServe is one message arriving at the responder: one dispatch-map lookup per entry, which
// pins it (serve.rs:153-210), after the per-key cost; a memory-tier block is written straight
// from its slot, a disk block is read into the bounce reserve by a block reader and written from
// there, and an absent block is a miss. The reply goes when every entry is done.
func (s *store) svServe(from *store, m *fetchMsg) {
	t := s.now
	for i := range m.blocks {
		t += usCeil(s.p.fetch.perKey)
		e := &svEntry{from: from, m: m, i: i}
		s.at(t, func() { s.svResolve(e) })
	}
}

func (s *store) svResolve(e *svEntry) {
	bid := e.m.blocks[e.i].bid
	b := s.get(bid)
	switch {
	case b == nil || !b.mapped || s.slotBytes != e.from.slotBytes:
		s.svDone(e, false)
	case b.inDRAM:
		s.touchMap(b)
		b.refs++
		s.svQueueWrite(&svWrite{e: e, pinned: b})
	default:
		s.touchMap(b)
		b.refs++
		s.svRead(e, b)
	}
}

// svRead reads a disk block into the bounce reserve, or defers it when no reader or bounce
// space is free (the entry is unpinned and looked up again later; endpoint.rs:954-1001).
func (s *store) svRead(e *svEntry, b *block) {
	r := s.sv()
	if r.bounceCap < s.slotAligned {
		// A bounce reserve that cannot hold one block never serves it: the real server fails the
		// message at its reply deadline. Answered as not served.
		s.release(b)
		s.svDone(e, false)
		return
	}
	if r.readers == 0 || r.bounce < s.slotAligned {
		s.release(b)
		r.deferred = append(r.deferred, e)
		return
	}
	r.readers--
	r.bounce -= s.slotAligned
	d := s.drives[b.disk.drive]
	a := d.aligned(s.slotBytes)
	end := d.read(s.now, a, divCeil(a, d.p.readChunk), &s.ctr)
	s.at(max(end, s.now+1), func() {
		s.release(b) // unpinned after the read; no promotion
		r.readers++
		s.svQueueWrite(&svWrite{e: e, bounce: true})
		s.svRetryDeferred()
	})
}

func (s *store) svRetryDeferred() {
	r := s.sv()
	for len(r.deferred) > 0 && r.readers > 0 && r.bounce >= s.slotAligned {
		e := r.deferred[0]
		r.deferred = r.deferred[1:]
		s.svResolve(e)
	}
}

func (s *store) svConnTo(to *store) *svConn {
	r := s.sv()
	c := r.conns[to]
	if c == nil {
		c = &svConn{credits: s.p.fetch.sendCredits}
		r.conns[to] = c
	}
	return c
}

// svQueueWrite starts an RDMA write when a send credit is free (8 per connection).
func (s *store) svQueueWrite(w *svWrite) {
	c := s.svConnTo(w.e.from)
	if c.credits == 0 {
		c.queue = append(c.queue, w)
		return
	}
	c.credits--
	s.startFlow(s.fetchDemand(w.e.from), func() { s.svWritten(w) })
}

func (s *store) svWritten(w *svWrite) {
	r := s.sv()
	if w.pinned != nil {
		s.release(w.pinned)
	}
	if w.bounce {
		r.bounce += s.slotAligned
		s.svRetryDeferred()
	}
	c := s.svConnTo(w.e.from)
	c.credits++
	if len(c.queue) > 0 {
		next := c.queue[0]
		c.queue = c.queue[1:]
		s.svQueueWrite(next)
	}
	s.svDone(w.e, true)
}

// svDone records an entry's outcome; the message's reply goes when its last entry is done.
func (s *store) svDone(e *svEntry, served bool) {
	e.m.outcome[e.i] = served
	e.m.left--
	if e.m.left > 0 {
		return
	}
	from, m := e.from, e.m
	from.at(s.now+s.oneWay(), func() { from.fxReply(m) })
}

// fetchDemand is one entry's bytes from this responder to the requester: over the connection's
// queue pair (shared by the connection's writes), the responder's NIC egress and the
// requester's NIC ingress (a host's own NIC links between its two sockets), into the requester's
// memory tier, so over no GPU link.
func (s *store) fetchDemand(to *store) kernel.TransferDemand {
	links := []kernel.LinkUse{{Link: kernel.LinkID("certus/qp/" + s.name + "/" + to.name), BytesPerSecond: s.p.fetch.qpBps, Streams: 1}}
	if s.site.NICEgress.BytesPerSecond > 0 {
		links = append(links, kernel.LinkUse{Link: s.site.NICEgress.Link, BytesPerSecond: s.site.NICEgress.BytesPerSecond, Streams: 1})
	}
	if to.site.NICIngress.BytesPerSecond > 0 {
		links = append(links, kernel.LinkUse{Link: to.site.NICIngress.Link, BytesPerSecond: to.site.NICIngress.BytesPerSecond, Streams: 1})
	}
	return kernel.TransferDemand{Bytes: s.slotBytes, Links: links}
}
