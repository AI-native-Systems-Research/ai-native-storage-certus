package certusblis

import (
	"fmt"
	"sort"
	"testing"
	"time"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/plan"
	"github.com/inference-sim/inference-sim/substrate/contracts/kernel"
)

// fakeHost is the host's half of the store contract, for tests: it delivers engine calls at
// stated instants, carries out the stores' actions, lands each flow after the demand's
// AloneTime (no contention), and wakes stores at their NextWake, all in time order. It fails
// the test if a store breaks a plugin-author rule it can see: a NextWake not strictly after
// now, a malformed demand, a job completed twice or never begun.
type fakeHost struct {
	t      *testing.T
	pl     kvstore.Plugin
	stores []kvstore.Store
	now    Time
	seq    uint64
	calls  []hostItem
	flows  []hostItem
	begun  map[kvstore.JobID]bool
	done   map[kvstore.JobID]bool
	doneAt map[kvstore.JobID]Time
	log    []string
	handle map[kvstore.EngineRef]kvstore.Store
	cost   map[kvstore.JobID]kvstore.SchedulerCost
	// waking is set while the host carries out a plugin wake's actions: the plugin's next wake
	// must then be strictly after now.
	waking bool
}

type hostItem struct {
	at  Time
	seq uint64
	fn  func()
}

const us = Time(1)
const msT = 1000 * us

func site(node int, gpus int, bps float64) kvstore.Site {
	s := kvstore.Site{Node: plan.Endpoint{Node: node}}
	for g := 0; g < gpus; g++ {
		s.Host = append(s.Host, kernel.LinkUse{Link: kernel.LinkID(fmt.Sprintf("host/node/%d/gpu/%d", node, g)), BytesPerSecond: bps})
	}
	return s
}

func newHost(t *testing.T, options string, sites ...kvstore.Site) *fakeHost {
	t.Helper()
	h := &fakeHost{t: t, begun: map[kvstore.JobID]bool{},
		done: map[kvstore.JobID]bool{}, doneAt: map[kvstore.JobID]Time{}, handle: map[kvstore.EngineRef]kvstore.Store{},
		cost: map[kvstore.JobID]kvstore.SchedulerCost{}}
	// The address book: an engine's address is its name.
	peer := func(addr string) (kvstore.EngineRef, bool) {
		_, ok := h.handle[kvstore.EngineRef(addr)]
		return kvstore.EngineRef(addr), ok
	}
	pl, err := New(kvstore.Config{Options: []byte(options), Sites: sites, Seed: 1, Peer: peer})
	if err != nil {
		t.Fatal(err)
	}
	h.pl, h.stores = pl, pl.Stores()
	return h
}

func (h *fakeHost) attach(e kvstore.EngineRef, node int, gpus []int, keyBytes int64) {
	h.t.Helper()
	st, err := h.pl.Attach(e, kvstore.EngineSite{Node: plan.Endpoint{Node: node}, GPUs: gpus},
		kvstore.KVLayout{KeyBytes: keyBytes, BlocksPerKey: 1, TokensPerBlock: 16, Ranks: len(gpus)})
	if err != nil {
		h.t.Fatal(err)
	}
	h.handle[e] = st
}

func (h *fakeHost) call(at Time, fn func()) {
	h.seq++
	h.calls = append(h.calls, hostItem{at: at, seq: h.seq, fn: fn})
}

func keys(ks ...string) []kvstore.Key {
	out := make([]kvstore.Key, len(ks))
	for i, k := range ks {
		out[i] = kvstore.Key(k)
	}
	return out
}

// store schedules an engine's BeginStore; accepted receives the keys the store took.
func (h *fakeHost) store(at Time, e kvstore.EngineRef, id kvstore.JobID, ks []kvstore.Key, accepted *[]kvstore.Key) {
	h.call(at, func() {
		st := h.handle[e]
		acc, cost, acts := st.BeginStore(e, kvstore.Job{ID: id, Transfer: 1000 + engine.TransferID(id), Keys: ks, Bytes: int64(len(ks))}, h.now)
		h.cost[id] = cost
		if len(acc) > 0 {
			h.begun[id] = true
		}
		if accepted != nil {
			*accepted = acc
		}
		h.logf("store %s job %d accepted %v", e, id, acc)
		h.apply(st, acts)
	})
}

func (h *fakeHost) load(at Time, e kvstore.EngineRef, id kvstore.JobID, ks []kvstore.Key) {
	h.call(at, func() {
		st := h.handle[e]
		h.begun[id] = true
		h.logf("load %s job %d", e, id)
		h.apply(st, st.BeginLoad(e, kvstore.Job{ID: id, Transfer: 1000 + engine.TransferID(id), Keys: ks, Bytes: int64(len(ks))}, h.now))
	})
}

// lookupReq schedules an engine's Lookup for a request; res and cost receive the answer.
func (h *fakeHost) lookupReq(at Time, e kvstore.EngineRef, req kvstore.ReqContext, ks []kvstore.Key, res *[]kvstore.LookupResult, cost *kvstore.SchedulerCost) {
	h.call(at, func() {
		r, c := h.handle[e].Lookup(e, req, ks, h.now)
		h.logf("lookup %s %s %v -> %v cost %d", e, req.ID, ks, r, c)
		if res != nil {
			*res = r
		}
		if cost != nil {
			*cost = c
		}
		h.checkWake(h.handle[e])
	})
}

// scheduleEnd schedules an engine's ScheduleEnd; cost receives its scheduler cost.
func (h *fakeHost) scheduleEnd(at Time, e kvstore.EngineRef, cost *kvstore.SchedulerCost) {
	h.call(at, func() {
		st := h.handle[e]
		c, acts := st.ScheduleEnd(e, h.now)
		h.logf("schedule end %s cost %d", e, c)
		if cost != nil {
			*cost = c
		}
		h.apply(st, acts)
	})
}

// lookup schedules an engine's Lookup; res and cost receive the answer.
func (h *fakeHost) lookup(at Time, e kvstore.EngineRef, ks []kvstore.Key, res *[]kvstore.LookupResult, cost *kvstore.SchedulerCost) {
	h.call(at, func() {
		r, c := h.handle[e].Lookup(e, kvstore.ReqContext{}, ks, h.now)
		h.logf("lookup %s %v -> %v cost %d", e, ks, r, c)
		if res != nil {
			*res = r
		}
		if cost != nil {
			*cost = c
		}
		h.checkWake(h.handle[e])
	})
}

func (h *fakeHost) logf(f string, a ...any) {
	h.log = append(h.log, fmt.Sprintf("%d: ", h.now)+fmt.Sprintf(f, a...))
}

func (h *fakeHost) apply(st kvstore.Store, acts []kvstore.Action) {
	h.t.Helper()
	for _, a := range acts {
		switch a := a.(type) {
		case kvstore.StartFlow:
			if err := a.Demand.Check(); err != nil {
				h.t.Fatalf("flow %d: %v", a.Flow, err)
			}
			d := a.Demand.AloneTime()
			land := h.now + Time((d+time.Microsecond-1)/time.Microsecond)
			f := a.Flow
			h.logf("flow %d start %d bytes, lands %d", f, a.Demand.Bytes, land)
			h.seq++
			h.flows = append(h.flows, hostItem{at: land, seq: h.seq, fn: func() {
				h.logf("flow %d landed", f)
				h.apply(st, st.FlowLanded(f, h.now))
			}})
		case kvstore.CompleteJob:
			if !h.begun[a.Job] {
				h.t.Fatalf("job %d completed but never begun", a.Job)
			}
			if h.done[a.Job] {
				h.t.Fatalf("job %d completed twice", a.Job)
			}
			h.done[a.Job] = a.OK
			h.doneAt[a.Job] = h.now
			h.logf("job %d done ok=%v", a.Job, a.OK)
		default:
			h.t.Fatalf("unknown action %T", a)
		}
	}
	h.checkWake(st)
}

// checkWake asks the plugin for its next wake, as the simulator does after every call and every
// wake: after a wake at now it must be strictly after now, and after an engine call no earlier
// than now (contract: Plugin.NextWake).
func (h *fakeHost) checkWake(_ kvstore.Store) {
	h.t.Helper()
	w, ok := h.pl.NextWake(h.now)
	if !ok {
		return
	}
	if h.waking && w <= h.now {
		h.t.Fatalf("the plugin's NextWake %d is not after its wake at %d", w, h.now)
	}
	if w < h.now {
		h.t.Fatalf("the plugin's NextWake %d is before now %d", w, h.now)
	}
}

func popEarliest(items *[]hostItem) hostItem {
	sort.SliceStable(*items, func(i, j int) bool {
		a, b := (*items)[i], (*items)[j]
		if a.at != b.at {
			return a.at < b.at
		}
		return a.seq < b.seq
	})
	it := (*items)[0]
	*items = (*items)[1:]
	return it
}

// run processes events in time order until none is left before `until`. At one instant the
// order is: landed flows, then store wakes, then engine calls.
func (h *fakeHost) run(until Time) {
	h.t.Helper()
	for {
		next, kind := Time(-1), ""
		consider := func(at Time, k string) {
			if at < until && (next < 0 || at < next) {
				next, kind = at, k
			}
		}
		if len(h.flows) > 0 {
			f := h.flows
			sort.SliceStable(f, func(i, j int) bool { return f[i].at < f[j].at || (f[i].at == f[j].at && f[i].seq < f[j].seq) })
			consider(f[0].at, "flow")
		}
		if w, ok := h.pl.NextWake(h.now); ok && w < until && (next < 0 || w < next) {
			next, kind = w, "wake"
		}
		if len(h.calls) > 0 {
			c := h.calls
			sort.SliceStable(c, func(i, j int) bool { return c[i].at < c[j].at || (c[i].at == c[j].at && c[i].seq < c[j].seq) })
			if c[0].at < until && (next < 0 || c[0].at < next) {
				next, kind = c[0].at, "call"
			}
		}
		if next < 0 {
			return
		}
		if next < h.now {
			h.t.Fatalf("time went back: %d < %d (%s)", next, h.now, kind)
		}
		h.now = next
		switch kind {
		case "flow":
			popEarliest(&h.flows).fn()
		case "wake":
			h.waking = true
			for _, g := range h.pl.Wake(h.now) {
				h.apply(g.Store, g.Actions)
			}
			h.checkWake(nil)
			h.waking = false
		case "call":
			popEarliest(&h.calls).fn()
		}
	}
}

// settle runs until nothing is left, then checks liveness: every begun job completed.
func (h *fakeHost) settle(limit Time) {
	h.t.Helper()
	h.run(limit)
	if w, ok := h.pl.NextWake(h.now); ok && w < limit {
		h.t.Fatalf("the plugin still has a wake at %d", w)
	}
	h.checkLiveness()
}

func (h *fakeHost) checkLiveness() {
	h.t.Helper()
	if len(h.flows) > 0 {
		h.t.Fatalf("%d flows never landed", len(h.flows))
	}
	var ids []int
	for id := range h.begun {
		if _, ok := h.done[id]; !ok {
			ids = append(ids, int(id))
		}
	}
	sort.Ints(ids)
	if len(ids) > 0 {
		h.t.Fatalf("jobs %v begun and never completed", ids)
	}
}

func (h *fakeHost) metric(store int, name string) float64 {
	h.t.Helper()
	v, err := h.stores[store].Metrics(h.now).Value(name)
	if err != nil {
		h.t.Fatal(err)
	}
	return v
}

func (h *fakeHost) state(i int, k string) State {
	return h.stores[i].(*store).BlockState(kvstore.Key(k), 0)
}
