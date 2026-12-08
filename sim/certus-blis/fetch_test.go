package certusblis

import (
	"fmt"
	"reflect"
	"strings"
	"testing"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
)

// twoNodes is a host per node with the default two-socket layout of opts, extra appended under
// timing (fetch settings) and at the top level.
func twoNodes(t *testing.T, slots int, fetch string) *fakeHost {
	o := opts(slots, "", "")
	if fetch != "" {
		o = strings.Replace(o, "  control_rtt_us: 10\n", "  control_rtt_us: 10\n  fetch: "+fetch+"\n", 1)
	}
	return newHost(t, o, site(0, 4, 10e9), site(1, 4, 10e9))
}

// fromPeer is a request naming engine `peer` as its KV source, as the sidecar writes it.
func fromPeer(id, peer string) kvstore.ReqContext {
	return kvstore.ReqContext{ID: id, Params: map[string]any{
		"remote_kv_source": map[string]any{"kv_request_id": id, "remote_host": peer, "remote_port": 7777}}}
}

func nkeys(prefix string, n int) []kvstore.Key {
	out := make([]kvstore.Key, n)
	for i := range out {
		out[i] = kvstore.Key(fmt.Sprintf("%s%d", prefix, i))
	}
	return out
}

func results(r kvstore.LookupResult, n int) []kvstore.LookupResult {
	out := make([]kvstore.LookupResult, n)
	for i := range out {
		out[i] = r
	}
	return out
}

// A request whose keys the computing engine's instance lacks and the named peer holds:
// lookups answer pending until the FETCH lands, then hit; the load serves them as fetched hits,
// not DRAM hits; the counters close as the server's do.
func TestFetchFromAPeer(t *testing.T) {
	h := twoNodes(t, 64, "")
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 1, []int{0}, mib)
	ks := nkeys("k", 6)
	h.store(0, "b", 1, ks, nil)
	h.run(10 * msT)
	req := fromPeer("r1", "b")
	var before, after []kvstore.LookupResult
	var cost kvstore.SchedulerCost
	h.lookupReq(20*msT, "a", req, ks, &before, nil)
	h.scheduleEnd(20*msT, "a", &cost)
	h.lookupReq(40*msT, "a", req, ks, &after, nil)
	h.load(40*msT, "a", 2, ks)
	h.settle(60 * 1000 * msT)

	if !reflect.DeepEqual(before, results(kvstore.HitPending, 6)) {
		t.Fatalf("before the fetch: %v", before)
	}
	if cost <= 0 {
		t.Fatalf("FETCH op cost %d, want a round trip", cost)
	}
	if !reflect.DeepEqual(after, results(kvstore.Hit, 6)) {
		t.Fatalf("after the fetch: %v", after)
	}
	if !h.done[2] {
		t.Fatal("the load of fetched keys failed")
	}
	a := 0 // node 0 socket 0
	for name, want := range map[string]float64{
		"certus_fetch_requests_total": 1, "certus_fetch_keys_requested_total": 6, "certus_fetch_keys_started_total": 6,
		"certus_fetch_hits_total": 6, "certus_fetch_bytes_total": 6 * mib, "certus_fetch_misses_total": 0,
		"certus_fetch_truncated_total": 0, "certus_lookup_hits_fetched_total": 6, "certus_lookup_hits_dram_total": 0,
		"certus_lookup_hits_total": 6, "certus_fetched_unused_total": 0,
	} {
		if got := h.metric(a, name); got != want {
			t.Fatalf("%s = %v, want %v", name, got, want)
		}
	}
	for _, k := range ks {
		if st := h.state(a, string(k)); st != DRAMClean && st != DRAMWriteThrough {
			t.Fatalf("fetched %s is %v at the requester, want in DRAM", k, st)
		}
	}
}

// A run is cut at a miss: keys not yet issued are truncated, and a hit after the miss in the
// same window is still published. keys_started = hits + misses + truncated.
func TestAFetchMissCutsTheRun(t *testing.T) {
	// Windows of two keys: [k0 k1] [k2 k3] [k4 k5]; the peer lacks k2.
	h := twoNodes(t, 64, fmt.Sprintf("{window_bytes: %d}", 2*mib))
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 1, []int{0}, mib)
	ks := nkeys("k", 6)
	h.store(0, "b", 1, []kvstore.Key{ks[0], ks[1], ks[3], ks[4], ks[5]}, nil)
	h.run(10 * msT)
	req := fromPeer("r1", "b")
	var after []kvstore.LookupResult
	h.lookupReq(20*msT, "a", req, ks, nil, nil)
	h.scheduleEnd(20*msT, "a", nil)
	h.lookupReq(60*msT, "a", req, ks, &after, nil)
	h.settle(60 * 1000 * msT)

	want := []kvstore.LookupResult{kvstore.Hit, kvstore.Hit, kvstore.Miss, kvstore.Hit, kvstore.Miss, kvstore.Miss}
	if !reflect.DeepEqual(after, want) {
		t.Fatalf("after the fetch: %v, want %v", after, want)
	}
	m := func(n string) float64 { return h.metric(0, n) }
	if m("certus_fetch_hits_total") != 3 || m("certus_fetch_misses_total") != 1 || m("certus_fetch_truncated_total") != 2 {
		t.Fatalf("hits %v misses %v truncated %v, want 3 1 2", m("certus_fetch_hits_total"), m("certus_fetch_misses_total"), m("certus_fetch_truncated_total"))
	}
	if m("certus_fetch_keys_started_total") != m("certus_fetch_hits_total")+m("certus_fetch_misses_total")+m("certus_fetch_truncated_total") {
		t.Fatal("keys_started != hits + misses + truncated")
	}
}

// Past the budget the connector stops waiting: a still-pending key reads as a miss, so vLLM
// recomputes, while the fetch carries on.
func TestTheFetchBudgetEndsTheWait(t *testing.T) {
	h := twoNodes(t, 64, "{one_way_us: 400000}") // each message takes 0.4 s each way
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 1, []int{0}, mib)
	ks := nkeys("k", 2)
	h.store(0, "b", 1, ks, nil)
	h.run(10 * msT)
	req := fromPeer("r1", "b")
	var mid, late []kvstore.LookupResult
	h.lookupReq(20*msT, "a", req, ks, nil, nil)
	h.scheduleEnd(20*msT, "a", nil)
	h.lookupReq(300*msT, "a", req, ks, &mid, nil)
	// The budget is 500 ms from the first lookup plus 2 x 2.5 ms: past it at 600 ms.
	h.lookupReq(600*msT, "a", req, ks, &late, nil)
	h.settle(60 * 1000 * msT)
	if !reflect.DeepEqual(mid, results(kvstore.HitPending, 2)) {
		t.Fatalf("within the budget: %v", mid)
	}
	if !reflect.DeepEqual(late, results(kvstore.Miss, 2)) {
		t.Fatalf("past the budget: %v, want misses (recompute)", late)
	}
	if h.metric(0, "certus_fetch_hits_total") != 2 {
		t.Fatal("the fetch did not carry on and land")
	}
}

// A FETCH above max_keys is refused whole: nothing starts, it is not counted as a request, and
// the request falls back to plain lookups.
func TestAFetchAboveMaxKeysIsRefused(t *testing.T) {
	h := twoNodes(t, 64, "{max_keys: 2}")
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 1, []int{0}, mib)
	ks := nkeys("k", 3)
	h.store(0, "b", 1, ks, nil)
	h.run(10 * msT)
	req := fromPeer("r1", "b")
	var after []kvstore.LookupResult
	h.lookupReq(20*msT, "a", req, ks, nil, nil)
	h.scheduleEnd(20*msT, "a", nil)
	h.lookupReq(30*msT, "a", req, ks, &after, nil)
	h.settle(60 * 1000 * msT)
	if !reflect.DeepEqual(after, results(kvstore.Miss, 3)) {
		t.Fatalf("after a refused FETCH: %v", after)
	}
	if h.metric(0, "certus_fetch_requests_total") != 0 || h.metric(0, "certus_fetch_keys_started_total") != 0 {
		t.Fatal("a refused FETCH was counted or started")
	}
}

// The collecting phase: resident keys before the first miss hit; missing keys answer pending
// and join the run until a key that is not a miss closes it; keys after that are plain.
func TestTheRunClosesAtTheFirstKeyThatIsNotAMiss(t *testing.T) {
	h := twoNodes(t, 64, "")
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 1, []int{0}, mib)
	ks := nkeys("k", 5)
	h.store(0, "a", 1, []kvstore.Key{ks[0], ks[3]}, nil) // a holds k0 and k3
	h.store(0, "b", 2, ks, nil)
	h.run(10 * msT)
	var got []kvstore.LookupResult
	h.lookupReq(20*msT, "a", fromPeer("r1", "b"), ks, &got, nil)
	h.scheduleEnd(20*msT, "a", nil)
	h.settle(60 * 1000 * msT)
	want := []kvstore.LookupResult{kvstore.Hit, kvstore.HitPending, kvstore.HitPending, kvstore.Hit, kvstore.Miss}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("collecting: %v, want %v", got, want)
	}
	if h.metric(0, "certus_fetch_keys_requested_total") != 2 {
		t.Fatalf("the run named %v keys, want 2", h.metric(0, "certus_fetch_keys_requested_total"))
	}
}

// A peer that holds the keys only on disk serves them through its block readers and bounce
// reserve: its drives are read, and the requester publishes them.
func TestAPeerServesDiskBlocksThroughItsReaders(t *testing.T) {
	// The peer's memory tier holds 16 slots (a 2 MiB bounce reserve); storing 24 keys demotes
	// the oldest to disk.
	h := twoNodes(t, 16, "")
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 1, []int{0}, mib)
	ks := nkeys("k", 24)
	for i, k := range ks {
		h.store(Time(i)*20*msT, "b", kvstore.JobID(i+1), []kvstore.Key{k}, nil)
	}
	h.run(1000 * msT)
	b := 2 // node 1 socket 0
	onDisk := 0
	for _, k := range ks[:4] {
		if h.state(b, string(k)) == SSDOnly {
			onDisk++
		}
	}
	if onDisk == 0 {
		t.Fatal("setup: no key of the peer is on disk only")
	}
	readsBefore := h.metric(b, "certus_nvme_read_ops_total")
	var after []kvstore.LookupResult
	req := fromPeer("r1", "b")
	h.lookupReq(1100*msT, "a", req, ks[:4], nil, nil)
	h.scheduleEnd(1100*msT, "a", nil)
	h.lookupReq(1300*msT, "a", req, ks[:4], &after, nil)
	h.settle(60 * 1000 * msT)
	if h.metric(b, "certus_nvme_read_ops_total") <= readsBefore {
		t.Fatal("the peer served disk blocks without reading its drives")
	}
	if !reflect.DeepEqual(after, results(kvstore.Hit, 4)) {
		t.Fatalf("after the fetch: %v", after)
	}
	if h.state(b, string(ks[0])) != SSDOnly {
		t.Fatal("serving promoted a disk block at the peer")
	}
}

// A fetched block that expires unserved is an unused fetch: fetch_hits = lookup_hits_fetched +
// fetched_unused.
func TestAnUnservedFetchedBlockCountsAsUnused(t *testing.T) {
	h := twoNodes(t, 64, "{mark_ttl_s: 1}")
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 1, []int{0}, mib)
	ks := nkeys("k", 3)
	h.store(0, "b", 1, ks, nil)
	h.run(10 * msT)
	req := fromPeer("r1", "b")
	h.lookupReq(20*msT, "a", req, ks, nil, nil)
	h.scheduleEnd(20*msT, "a", nil)
	h.load(100*msT, "a", 2, ks[:1])   // one served while marked
	h.load(3000*msT, "a", 3, ks[1:2]) // one served after its mark expired
	h.settle(60 * 1000 * msT)
	m := func(n string) float64 { return h.metric(0, n) }
	if m("certus_lookup_hits_fetched_total") != 1 || m("certus_fetched_unused_total") != 2 {
		t.Fatalf("fetched %v unused %v, want 1 and 2", m("certus_lookup_hits_fetched_total"), m("certus_fetched_unused_total"))
	}
	if m("certus_fetch_hits_total") != m("certus_lookup_hits_fetched_total")+m("certus_fetched_unused_total") {
		t.Fatal("fetch_hits != lookup_hits_fetched + fetched_unused")
	}
}

// Without a named source a lookup is the plain one, and nothing is fetched.
func TestNoSourceNoFetch(t *testing.T) {
	h := twoNodes(t, 64, "")
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 1, []int{0}, mib)
	ks := nkeys("k", 2)
	h.store(0, "b", 1, ks, nil)
	var got []kvstore.LookupResult
	h.lookupReq(20*msT, "a", kvstore.ReqContext{ID: "r1"}, ks, &got, nil)
	h.scheduleEnd(20*msT, "a", nil)
	h.settle(60 * 1000 * msT)
	if !reflect.DeepEqual(got, results(kvstore.Miss, 2)) || h.metric(0, "certus_fetch_requests_total") != 0 {
		t.Fatalf("no source: %v, %v requests", got, h.metric(0, "certus_fetch_requests_total"))
	}
}

// Sending the FETCH extends the budget by 2.5 ms per key, so a fetch that lands after 500 ms but
// within the extension is still waited for.
func TestSendingExtendsTheBudget(t *testing.T) {
	h := twoNodes(t, 64, "{one_way_us: 255000}") // a window's round trip is over 0.5 s
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 1, []int{0}, mib)
	ks := nkeys("k", 20) // 20 x 2.5 ms = 50 ms more: waited for until 570 ms
	h.store(0, "b", 1, ks, nil)
	h.run(10 * msT)
	req := fromPeer("r1", "b")
	var got []kvstore.LookupResult
	h.lookupReq(20*msT, "a", req, ks, nil, nil)
	h.scheduleEnd(20*msT, "a", nil)
	h.lookupReq(525*msT, "a", req, ks, &got, nil) // past 500 ms from the first lookup, before 570
	h.settle(60 * 1000 * msT)
	if !reflect.DeepEqual(got, results(kvstore.HitPending, 20)) {
		t.Fatalf("within the extended budget: %v", got)
	}
}

// The global in-flight cap holds a second run back, FIFO, until the first's window replies; both
// complete, and the wait is counted.
func TestTheInflightCapQueuesRuns(t *testing.T) {
	h := twoNodes(t, 64, fmt.Sprintf("{inflight_bytes: %d}", mib)) // one key in flight in all
	h.attach("a", 0, []int{0}, mib)
	h.attach("a2", 0, []int{1}, mib) // same instance (node 0 socket 0) as a
	h.attach("b", 1, []int{0}, mib)
	h.store(0, "b", 1, nkeys("x", 2), nil)
	h.store(0, "b", 2, nkeys("y", 2), nil)
	h.run(10 * msT)
	h.lookupReq(20*msT, "a", fromPeer("r1", "b"), nkeys("x", 2), nil, nil)
	h.lookupReq(20*msT, "a2", fromPeer("r2", "b"), nkeys("y", 2), nil, nil)
	h.scheduleEnd(20*msT, "a", nil)
	h.scheduleEnd(20*msT, "a2", nil)
	h.settle(60 * 1000 * msT)
	if h.metric(0, "certus_fetch_hits_total") != 4 {
		t.Fatalf("hits %v, want all 4 keys fetched", h.metric(0, "certus_fetch_hits_total"))
	}
	if h.metric(0, "certus_fetch_window_waits_total") < 1 {
		t.Fatal("the cap held no run back")
	}
}
