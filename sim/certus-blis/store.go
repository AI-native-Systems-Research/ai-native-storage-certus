package certusblis

import (
	"container/list"
	"fmt"
	"hash/fnv"

	"github.com/AI-native-Systems-Research/ai-native-storage-certus/sim/certus-blis/policy"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
	"github.com/inference-sim/inference-sim/substrate/contracts/kernel"
)

func newPolicy(name string) (policy.EvictionPolicy, error) { return policy.New(name) }

// State is a block's state (design section 4). FETCHING is v2.
type State int

const (
	Absent State = iota
	Reserved
	DRAMWriteThrough
	DRAMClean
	DRAMStuck
	SSDOnly
)

func (s State) String() string {
	return [...]string{"ABSENT", "RESERVED", "DRAM_WT", "DRAM_CLEAN", "DRAM_STUCK", "SSD_ONLY"}[s]
}

// blockID is one server key: an engine key and the rank whose shard it is. Certus folds the
// rank into the key's high bits (mediums.py:22); the model keeps the pair.
type blockID struct {
	key  kvstore.Key
	rank int
}

// block is what the model keeps of one server key: no data, only where it is and who holds it.
//
//   - slot: the key has a memory-tier slot (tracked in the memory-tier pool);
//   - pending: the slot was RESERVEd for a store and not yet committed (CHECK says PENDING);
//   - mapped: the key has a dispatch-map entry (tracked in the map pool);
//   - inDRAM: the entry's location is the memory tier; otherwise it is the block device;
//   - disk: the persisted copy, if any (an entry in DRAM with a disk copy is demotable);
//   - refs: read references — load pins and the write-through pin (dispatch-map entry.rs).
type block struct {
	id        uint64
	bid       blockID
	region    int
	slot      bool
	mtH       policy.Handle
	pending   bool
	mapped    bool
	mapH      policy.Handle
	inDRAM    bool
	disk      *extent
	refs      int
	wt        bool
	promoting bool
	storer    *engineState
}

func (b *block) state() State {
	switch {
	case !b.mapped && b.slot:
		return Reserved
	case !b.mapped:
		return Absent
	case !b.inDRAM:
		return SSDOnly
	case b.wt:
		return DRAMWriteThrough
	case b.disk != nil:
		return DRAMClean
	}
	return DRAMStuck
}

type engineState struct {
	ref     kvstore.EngineRef
	gpus    []int
	layout  kvstore.KVLayout
	busy    bool
	cur     *op // the op in flight on the engine's channel
	inReady bool
	queue   []*op
	events  []kvstore.StoreEvent

	// syncUntil: the engine's channel is held by the scheduler's synchronous requests (CHECK,
	// RESERVE) until then; syncTimer re-dispatches when it frees.
	syncUntil Time
	syncTimer *timer
	// callNow and callCursor: the instant of the scheduler's last synchronous call and when
	// its requests are expected to have replied. Calls at one instant (one schedule) run one
	// after another from the cursor; a call at a later instant starts from its own now (see
	// syncRequest).
	callNow, callCursor Time

	// The connector's lookup cache (manager.py:49, 345-349, 453-487, 651-718): residency
	// answers of the last TOUCH_CHECK, used by lookups while at most ttl old.
	cache      map[kvstore.Key]bool
	cacheAt    Time
	lastLookup bool

	// groups is the connector's commit-group record (manager.py:350-358, 875-895): each key a
	// successful store committed with others, mapped to the keys of its group, oldest first in
	// groupOrder. It only chooses which keys one lookup CHECK asks about.
	groups     map[kvstore.Key]*commitGroup
	groupOrder *list.List // of kvstore.Key, least recently recorded first

	// fetches is the connector's fetch state per request ID (design section 8).
	fetches map[string]*connFetch
}

// counters are the certus_* series of design section 9, plus the model-only drop counter.
type counters struct {
	lookupHits, lookupMisses, lookupErrors        uint64
	lookupHitsDRAM, lookupHitsSSD                 uint64
	alreadyResident, backpressure, dropsOnFull    uint64
	modelDropsAfterBackpressure                   uint64
	evictions, blockedByPin, blockedUnpersisted   uint64
	scansExhausted, evictionsFromSSD, promotions  uint64
	gpuBytes, nvmeReadBytes, nvmeWriteBytes       uint64
	nvmeReadOps, nvmeWriteOps, writeThroughFailed uint64
}

// store is one Certus instance: the server on one socket of one node.
type store struct {
	pl   *plugin
	p    *params
	sp   socketParams
	site kvstore.Site
	name string

	slotBytes   int64 // per server key; uniform across the deployment
	slotAligned int64 // in memory-tier units
	capSlots    int64
	usedSlots   int64

	pol             policy.EvictionPolicy
	memPool, mapPol policy.PoolID
	blocks          map[blockID]*block // by server key; byID is the same blocks by policy key
	byID            map[uint64]*block
	nextID          uint64

	engines   map[kvstore.EngineRef]*engineState
	freeChans []int // channel slot indices, kept sorted
	ready     []*engineState
	cursor    []uint64 // per channel slot: the next drive for a commit (dispatcher lib.rs:657-673)
	cursorSet []bool
	driveSeed uint64

	drives []*drive
	parked []*job // store jobs whose RESERVE is backpressuring, oldest first

	timers   timerHeap
	seq      uint64
	flows    map[kvstore.FlowID]func()
	nextFlow kvstore.FlowID

	evictorTimer, checkpointTimer *timer
	demoterTimer                  *timer
	demoterDry                    int // consecutive demoter passes that demoted nothing

	now  Time
	acts []kvstore.Action
	ctr  counters

	req  *requester // remote fetch, requesting side; nil until it first fetches
	resp *responder // remote fetch, serving side; nil until it first serves
}

func newStore(pl *plugin, site kvstore.Site, sp socketParams) (*store, error) {
	pol, err := newPolicy(pl.p.policy)
	if err != nil {
		return nil, err
	}
	s := &store{
		pl: pl, p: &pl.p, sp: sp, site: site,
		name:    fmt.Sprintf("node%d/socket%d", site.Node.Node, sp.socketIdx),
		pol:     pol,
		blocks:  map[blockID]*block{},
		byID:    map[uint64]*block{},
		engines: map[kvstore.EngineRef]*engineState{},
		flows:   map[kvstore.FlowID]func(){},
	}
	// One policy instance, two pools (memory-tier/src/lib.rs:344; dispatch-map lib.rs:51).
	s.memPool = pol.CreatePool()
	s.mapPol = pol.CreatePool()
	for i := 0; i < sp.channels; i++ {
		s.freeChans = append(s.freeChans, i)
	}
	s.cursor = make([]uint64, sp.channels)
	s.cursorSet = make([]bool, sp.channels)
	for i := 0; i < sp.drives; i++ {
		s.drives = append(s.drives, newDrive(i, sp.drive))
	}
	return s, nil
}

func (s *store) setSlotBytes(b int64) {
	s.slotBytes = b
	s.slotAligned = divCeil(b, DefaultMemoryTierUnit) * DefaultMemoryTierUnit
	s.capSlots = s.sp.memBytes / s.slotAligned
}

func (s *store) addEngine(e kvstore.EngineRef, at kvstore.EngineSite, l kvstore.KVLayout) {
	s.engines[e] = &engineState{ref: e, gpus: append([]int(nil), at.GPUs...), layout: l}
}

func (s *store) engine(e kvstore.EngineRef) *engineState {
	es, ok := s.engines[e]
	if !ok {
		panic(fmt.Sprintf("certus %s: engine %q is not attached to this store", s.name, e))
	}
	return es
}

// --- blocks ---

func regionOf(k kvstore.Key) int {
	// The extent manager selects a region by key & 15 (extent-manager/src/lib.rs:219) of
	// Certus's u64 fold of the key; the model hashes the engine's key for the same spread.
	h := fnv.New64a()
	h.Write([]byte(k))
	return int(h.Sum64() & (ExtentRegionCount - 1))
}

func (s *store) get(bid blockID) *block {
	return s.blocks[bid]
}

func (s *store) getOrCreate(bid blockID) *block {
	if b := s.get(bid); b != nil {
		return b
	}
	s.nextID++
	b := &block{id: s.nextID, bid: bid, region: regionOf(bid.key)}
	s.blocks[bid] = b
	s.byID[b.id] = b
	return b
}

// gc forgets a block that has neither a slot nor an entry.
func (s *store) gc(b *block) {
	if b != nil && !b.slot && !b.mapped && b.refs == 0 {
		delete(s.blocks, b.bid)
		delete(s.byID, b.id)
	}
}

// BlockState reports a server key's state, for tests and reports.
func (s *store) BlockState(k kvstore.Key, rank int) State {
	if b := s.get(blockID{k, rank}); b != nil {
		return b.state()
	}
	return Absent
}

func (s *store) touchMap(b *block) {
	if b.mapped {
		_ = s.pol.Touch(b.mapH)
	}
}

func (s *store) touchMem(b *block) {
	if b.slot {
		_ = s.pol.Touch(b.mtH)
	}
}

func (s *store) freeSlot(b *block) {
	if !b.slot {
		return
	}
	_ = s.pol.Remove(b.mtH)
	b.slot = false
	b.pending = false
	b.promoting = false
	s.usedSlots--
	s.kick()
}

func (s *store) release(b *block) {
	b.refs--
	if b.refs < 0 {
		panic(fmt.Sprintf("certus %s: refcount underflow on %v", s.name, b.bid))
	}
	if b.refs == 0 && b.mapped && b.inDRAM && b.disk != nil {
		s.kick() // a DRAM entry just became demotable
	}
	s.gc(b)
}

// --- DRAM eviction (dispatcher lib.rs:1197-1337) ---

type reserveResult int

const (
	reserved reserveResult = iota
	alreadyExists
	allocationFailed
)

// evictOneClean is dispatcher evict_one_clean: scan the oldest `scan` memory-tier keys and
// demote the first one that is unpinned and persisted (dispatch-map try_evict_to_block,
// DM:548-580). Each skipped candidate counts toward exactly one refusal counter, or neither
// for a reserved slot that has no dispatch-map entry yet.
func (s *store) evictOneClean(scan int) bool {
	for _, k := range s.pol.EvictionCandidates(s.memPool, scan) {
		b := s.byID[k]
		switch {
		case b == nil || !b.mapped:
			// KeyNotFound: a RESERVEd slot. Neither counter (FR-033).
		case b.refs > 0:
			s.ctr.blockedByPin++
		case !b.inDRAM || b.disk == nil:
			// InvalidState: no SSD offset, or not a memory-tier entry. The dispatcher counts
			// every InvalidState as unpersisted (lib.rs:1233).
			s.ctr.blockedUnpersisted++
		default:
			// Demote (flip the location; no data moves), then free the slot; a Demoted event
			// (counted by certus_evictions_total when drained, not passed to vLLM).
			b.inDRAM = false
			s.ctr.evictions++
			s.fxDropMark(b)
			s.freeSlot(b)
			return true
		}
	}
	s.ctr.scansExhausted++
	return false
}

// evictAndInsert is dispatcher evict_and_insert with evict_for_space, for uniform slots: the
// already-resident refusal comes before any eviction (lib.rs:1362).
func (s *store) evictAndInsert(b *block) reserveResult {
	if b.slot {
		return alreadyExists
	}
	attempts := 0
	for s.usedSlots+1 > s.capSlots {
		attempts++
		if attempts > s.p.maxEvictAtt {
			return allocationFailed
		}
		scan := min(EvictScanStep*attempts, EvictScanMax)
		freed := s.evictOneClean(scan) || (scan < EvictScanMax && s.evictOneClean(EvictScanMax))
		if !freed {
			return allocationFailed
		}
	}
	h, err := s.pol.Track(s.memPool, b.id, policy.BlockSemantics{})
	if err != nil {
		panic(err)
	}
	b.slot, b.mtH = true, h
	s.usedSlots++
	s.armDemoter()
	return reserved
}

// --- contract: engine-facing calls ---

// enter starts a call at now: it runs whatever was due, and collects actions from here on.
func (s *store) enter(now Time) {
	if now < s.now {
		panic(fmt.Sprintf("certus %s: time went back from %d to %d", s.name, s.now, now))
	}
	s.now = now
	s.runDue()
}

func (s *store) leave() []kvstore.Action {
	s.runDue()
	a := s.acts
	s.acts = nil
	return a
}

// commitGroup is one key's entry in the commit-group record: its group's keys (shared by every
// key of the group) and the key's place in the record's order.
type commitGroup struct {
	keys []kvstore.Key
	el   *list.Element
}

// recordCommitGroup is _record_commit_group (manager.py:875-895): the keys of one successful
// commit, de-duplicated in order, cut into consecutive chunks of at most CommitGroupMax; a chunk
// of one key records nothing. The record keeps at most CommitGroupKeysMax keys, dropping the
// least recently recorded.
func (s *store) recordCommitGroup(es *engineState, keys []kvstore.Key) {
	seen := make(map[kvstore.Key]bool, len(keys))
	var uniq []kvstore.Key
	for _, k := range keys {
		if !seen[k] {
			seen[k] = true
			uniq = append(uniq, k)
		}
	}
	if es.groups == nil {
		es.groups = map[kvstore.Key]*commitGroup{}
		es.groupOrder = list.New()
	}
	for i := 0; i < len(uniq); i += CommitGroupMax {
		chunk := uniq[i:min(i+CommitGroupMax, len(uniq))]
		if len(chunk) < 2 {
			continue
		}
		for _, k := range chunk {
			if g, ok := es.groups[k]; ok {
				g.keys = chunk
				es.groupOrder.MoveToBack(g.el)
				continue
			}
			es.groups[k] = &commitGroup{keys: chunk, el: es.groupOrder.PushBack(k)}
		}
	}
	for es.groupOrder.Len() > CommitGroupKeysMax {
		front := es.groupOrder.Front()
		delete(es.groups, front.Value.(kvstore.Key))
		es.groupOrder.Remove(front)
	}
}

// groupCheck is _lookup_check for a key with a commit group (manager.py:489-540): one CHECK of
// the whole group, the looked-up key first, whose answers fill the lookup cache. Expired or
// empty maps are dropped first and restart the fill time; fresh ones keep their older one.
func (s *store) groupCheck(es *engineState, k kvstore.Key, group []kvstore.Key, now Time) bool {
	if len(es.cache) == 0 || now-es.cacheAt > s.p.lookupTTL {
		s.dropCache(es)
		es.cacheAt = now
	}
	if es.cache == nil {
		es.cache = map[kvstore.Key]bool{}
	}
	es.cache[k] = s.checkResident(es, k, true)
	for _, g := range group {
		if g != k {
			es.cache[g] = s.checkResident(es, g, true)
		}
	}
	return es.cache[k]
}

// Lookup is the connector's lookup -> CHECK, answered resident only (manager.py:394,447): a
// key held in DRAM or only on disk is a Hit on every rank; a pending (reserved, uncommitted)
// key is a Miss. A CHECK refreshes the map pool of each key it finds (dispatch-map lookup).
//
// vLLM's lookup is per key, and each key the connector's lookup cache cannot answer is one
// synchronous CHECK round trip on the engine's channel. A key with a commit group CHECKs its
// whole group in that one round trip and keeps the answers (groupCheck); any other key is a
// single-key CHECK whose answer is not kept. The cost is those round trips plus the wait for the
// channel to free (see schedulerStart).
//
// v1 ignores req.Params["remote_kv_source"] (and certus_fetch_from): the FETCH path (design
// section 8) is v2, so a request that names a peer is answered as a local lookup.
func (s *store) Lookup(e kvstore.EngineRef, req kvstore.ReqContext, keys []kvstore.Key, now Time) ([]kvstore.LookupResult, kvstore.SchedulerCost) {
	es := s.engine(e)
	// Lookup returns no actions, so it runs nothing that is due: it reads the state as it is.
	// Times it computes are relative to the call's own now.
	es.lastLookup = true
	out := make([]kvstore.LookupResult, len(keys))
	checks := 0
	f := s.fetchFor(es, req, now)
	for i, k := range keys {
		if f != nil {
			// A request that fetches is answered from the server's key states (check_states,
			// manager.py:547-555), one CHECK a key, not from the lookup cache.
			if r, ok := s.fetchLookup(es, f, k, now); ok {
				checks++
				out[i] = r
				continue
			}
		}
		// Freshness is per key: a group CHECK earlier in this call may have refilled the maps.
		if s.p.lookupTTL > 0 && now-es.cacheAt <= s.p.lookupTTL {
			if hit, ok := es.cache[k]; ok {
				out[i] = toResult(hit)
				continue
			}
		}
		checks++
		if g, ok := es.groups[k]; ok && s.p.lookupTTL > 0 {
			out[i] = toResult(s.groupCheck(es, k, g.keys, now))
			continue
		}
		out[i] = toResult(s.checkResident(es, k, true))
	}
	if checks == 0 {
		return out, 0
	}
	cost := s.syncRequest(es, now, checks, 0)
	s.armSync(es, now)
	return out, cost
}

// syncRequest books n synchronous scheduler round trips on the engine's channel for a call at
// now, plus `after` more time the call holds the scheduler once they are done (a RESERVE that
// runs as an op), and returns the call's cost.
//
// The engine's clock is trusted across calls: a call at a later instant starts from that
// instant, not from the end of the scheduler's earlier requests. An engine whose schedules run
// nothing does not advance its clock by the cost it is charged (the cost is carried to the next
// batch that runs), and it may look the same waiting requests up again at the next instant;
// chaining those calls would push the scheduler's hold on the channel ever further past the
// engine's clock and starve the engine's own loads and stores behind it. Calls at one instant
// are one schedule's, so they chain, and each is charged only from where the previous one ended.
func (s *store) syncRequest(es *engineState, now Time, n int, after Time) kvstore.SchedulerCost {
	virt := now
	if es.callNow == now {
		virt = max(now, es.callCursor)
	}
	end := s.schedulerStart(es, virt) + Time(n)*s.rtt()
	es.syncUntil = max(es.syncUntil, end)
	es.callNow, es.callCursor = now, end+after
	return end + after - virt
}

func toResult(hit bool) kvstore.LookupResult {
	if hit {
		return kvstore.Hit
	}
	return kvstore.Miss
}

// checkResident is one CHECK of a key across the engine's ranks, resident only: a pending
// shard reads as absent, and every found shard's map-pool position is refreshed when touch.
func (s *store) checkResident(es *engineState, k kvstore.Key, touch bool) bool {
	hit := true
	for r := 0; r < es.layout.Ranks; r++ {
		b := s.get(blockID{k, r})
		if b == nil || b.pending || !b.mapped {
			hit = false
			continue
		}
		if touch {
			s.touchMap(b)
		}
	}
	return hit
}

func (s *store) dropCache(es *engineState) { es.cache = nil }

// Touch is the connector's touch -> TOUCH_CHECK (manager.py:651): the dispatcher's touch
// refreshes the map pool, then the memory-tier pool (dispatcher lib.rs:4222-4238), and the
// answers fill the lookup cache. A touch after a lookup, or one that finds the cache expired,
// restarts it; consecutive touches keep the oldest fill time.
//
// TOUCH_CHECK is a synchronous round trip in the connector too, but the contract's Touch
// carries no scheduler cost, so it is not charged and does not hold the channel.
func (s *store) Touch(e kvstore.EngineRef, _ kvstore.ReqContext, keys []kvstore.Key, now Time) []kvstore.Action {
	es := s.engine(e)
	s.enter(now)
	if es.lastLookup || now-es.cacheAt > s.p.lookupTTL {
		s.dropCache(es)
		es.lastLookup = false
	}
	if len(es.cache) == 0 {
		es.cacheAt = now
	}
	for _, k := range keys {
		for r := 0; r < es.layout.Ranks; r++ {
			b := s.get(blockID{k, r})
			if b == nil || !b.mapped {
				continue // dm.touch fails before mt.touch
			}
			s.touchMap(b)
			s.touchMem(b)
		}
		if s.p.lookupTTL > 0 {
			if es.cache == nil {
				es.cache = map[kvstore.Key]bool{}
			}
			es.cache[k] = s.checkResident(es, k, false)
		}
	}
	return s.leave()
}

// RequestFinished forgets the request's fetch state (manager.py:639-642); a fetch in flight
// carries on and lands for later requests.
func (s *store) RequestFinished(e kvstore.EngineRef, req kvstore.ReqContext, now Time) []kvstore.Action {
	es := s.engine(e)
	s.enter(now)
	delete(es.fetches, req.ID)
	return s.leave()
}

// ScheduleEnd is on_schedule_end (manager.py:600-637), where the connector sends the step's
// fetches: one synchronous FETCH op per request whose run was gathered in the step.
func (s *store) ScheduleEnd(e kvstore.EngineRef, now Time) (kvstore.SchedulerCost, []kvstore.Action) {
	es := s.engine(e)
	s.enter(now)
	cost := s.sendFetches(es, now)
	return cost, s.leave()
}

// BeginStore is prepare_store (manager.py:724-827): a batched CHECK, then a batched RESERVE,
// both synchronous round trips on the engine's channel, then COPY_TO_STORE and COMMIT as
// requests the worker and the scheduler send later. Its cost is the wait for the channel plus
// the two round trips.
//
// Known gap (v2: a blocked scheduler): a RESERVE that backpressures holds the real scheduler
// for up to the batch deadline, which is not known at the call. The model charges only the
// round trips, accepts the keys the CHECK passed, and parks the RESERVE; a key refused then
// (already resident, or dropped at the deadline) is accepted but never stored, and gets no
// Stored event.
func (s *store) BeginStore(e kvstore.EngineRef, j kvstore.Job, now Time) ([]kvstore.Key, kvstore.SchedulerCost, []kvstore.Action) {
	es := s.engine(e)
	s.enter(now)
	if err := j.Validate(); err != nil {
		s.emit(kvstore.CompleteJob{Job: j.ID, OK: false})
		return nil, 0, s.leave()
	}
	// The Reserve may evict blocks kept lookup answers still call resident: drop them all.
	s.dropCache(es)
	var accepted []kvstore.Key
	for _, k := range j.Keys {
		present := true
		for r := 0; r < es.layout.Ranks; r++ {
			b := s.get(blockID{k, r})
			if b == nil {
				present = false
				continue
			}
			if !b.pending {
				s.touchMap(b) // CHECK -> dm.lookup refreshes the map pool
			}
		}
		if !present {
			accepted = append(accepted, k)
		}
	}
	if len(accepted) == 0 {
		cost := s.syncRequest(es, now, 1, 0) // the CHECK
		s.armSync(es, s.now)
		return nil, cost, s.leave()
	}
	// The CHECK, then the RESERVE, which runs as the next op on the channel.
	cost := s.syncRequest(es, now, 1, s.rtt())
	jb := &job{id: j.ID, eng: es, keys: accepted}
	// The RESERVE goes next on the channel, ahead of the worker's queued requests, as the
	// scheduler holds the channel's lock across prepare_store.
	es.queue = append([]*op{{kind: opReserve, job: jb}}, es.queue...)
	s.markReady(es)
	s.armSync(es, s.now)
	// A hold that is already over (a zero round trip) arms no wake, so the RESERVE starts now,
	// as submit starts an op; a hold still running leaves it to armSync's wake.
	s.dispatch()
	return accepted, cost, s.leave()
}

// BeginLoad is prepare_load's PIN and the worker's LOOKUP, as requests on the channel.
func (s *store) BeginLoad(e kvstore.EngineRef, j kvstore.Job, now Time) []kvstore.Action {
	es := s.engine(e)
	s.enter(now)
	if err := j.Validate(); err != nil {
		s.emit(kvstore.CompleteJob{Job: j.ID, OK: false})
		return s.leave()
	}
	jb := &job{id: j.ID, eng: es, load: true, keys: append([]kvstore.Key(nil), j.Keys...), ok: true}
	s.submit(&op{kind: opPin, job: jb})
	return s.leave()
}

// FlowLanded resumes what waited on the flow.
func (s *store) FlowLanded(f kvstore.FlowID, now Time) []kvstore.Action {
	s.enter(now)
	fn, ok := s.flows[f]
	if !ok {
		panic(fmt.Sprintf("certus %s: flow %d is not this store's", s.name, f))
	}
	delete(s.flows, f)
	fn()
	return s.leave()
}

// NextWake is the earliest pending item (the plugin's NextWake takes the earliest over its
// stores). Every action-returning call runs what is due at its
// instant, and nothing is ever armed at or before the instant it is armed in without running
// in that call, so after such a call the answer is strictly after now. (Lookup, which returns
// no actions, runs nothing; an item due at its instant is answered again and run by the Wake.)
func (s *store) NextWake(_ Time) (Time, bool) {
	return s.nextWake()
}

// Wake runs what is due.
func (s *store) Wake(now Time) []kvstore.Action {
	s.enter(now)
	return s.leave()
}

// TakeEvents drains the engine's events: a Stored event when a store of its commits, and a
// Removed event when the disk evictor removes a key it stored. Demotions are not events for
// vLLM (manager.py take_events keeps only REMOVED).
func (s *store) TakeEvents(e kvstore.EngineRef) []kvstore.StoreEvent {
	es := s.engine(e)
	ev := es.events
	es.events = nil
	for _, x := range ev {
		if x.Removed {
			s.dropCache(es) // a removed block may still be in the kept answers
			break
		}
	}
	return ev
}

func (s *store) emit(a kvstore.Action) { s.acts = append(s.acts, a) }

func (s *store) startFlow(d kernel.TransferDemand, then func()) {
	s.nextFlow++
	id := s.nextFlow
	s.flows[id] = then
	s.emit(kvstore.StartFlow{Flow: id, Demand: d})
}

// Metrics returns the store's series (design section 9) with node and socket labels.
func (s *store) Metrics(now Time) engine.Metrics {
	return s.metrics(now)
}
