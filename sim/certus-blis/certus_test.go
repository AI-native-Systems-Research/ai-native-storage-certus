package certusblis

import (
	"fmt"
	"reflect"
	"strings"
	"testing"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
)

const mib = 1 << 20

// opts builds a two-socket host: GPUs 0,1 on socket 0 and 2,3 on socket 1, a memory tier of
// `slots` 1 MiB slots per instance, two drives each. extra is appended at the top level.
func opts(slots int, drive string, extra string) string {
	if drive == "" {
		drive = "{count: 2, capacity_bytes: 17179869184, read_bytes_per_second: 1.0e9, write_bytes_per_second: 1.0e9, read_op_latency_us: 100, write_op_latency_us: 3000, max_transfer_bytes: 1048576}"
	}
	return fmt.Sprintf(`
host:
  nic_socket: 0
  sockets:
    - gpus: [0, 1]
      memory_tier_bytes: %d
      drives: %s
    - gpus: [2, 3]
      memory_tier_bytes: %d
      drives: %s
timing:
  control_rtt_us: 10
%s`, slots*mib, drive, slots*mib, drive, extra)
}

func oneNode(t *testing.T, o string) *fakeHost {
	return newHost(t, o, site(0, 4, 10e9))
}

func TestRegistered(t *testing.T) {
	r, ok := kvstore.BySpec("CertusShmqOffloadingSpec", "certus_shmq_connector.spec")
	if !ok || r.Name != "certus" {
		t.Fatalf("registration %+v %v", r, ok)
	}
}

func TestDRAMHitLoad(t *testing.T) {
	h := oneNode(t, opts(4, "", ""))
	h.attach("a", 0, []int{0}, mib)
	var acc []kvstore.Key
	h.store(0, "a", 1, keys("k1"), &acc)
	var res []kvstore.LookupResult
	h.lookup(5*msT, "a", keys("k1", "nope"), &res, nil)
	h.load(5*msT, "a", 2, keys("k1"))
	h.settle(60 * 1000 * msT)

	if !reflect.DeepEqual(acc, keys("k1")) {
		t.Fatalf("accepted %v", acc)
	}
	if !reflect.DeepEqual(res, []kvstore.LookupResult{kvstore.Hit, kvstore.Miss}) {
		t.Fatalf("lookup %v", res)
	}
	// Store: CHECK 0..10 and RESERVE 10..20 hold the scheduler (cost 20); copy device
	// 20+10+6, flow 105 us -> 141.
	if h.doneAt[1] != 141 || !h.done[1] || h.cost[1] != 20 {
		t.Fatalf("store done at %d ok %v", h.doneAt[1], h.done[1])
	}
	// The lookup's two CHECKs hold the channel 5000..5020; PIN 5020..5030, LOOKUP at 5030:
	// the 105 us flow overlaps the 6 us per-key work -> 5135, then the round trip -> 5145.
	if h.doneAt[2] != 5145 || !h.done[2] {
		t.Fatalf("load done at %d ok %v", h.doneAt[2], h.done[2])
	}
	for name, want := range map[string]float64{
		"certus_lookup_hits_total":           1,
		"certus_lookup_hits_dram_total":      1,
		"certus_lookup_hits_ssd_total":       0,
		"certus_gpu_bytes_transferred_total": mib,
		"certus_nvme_write_bytes_total":      mib,
		"certus_memory_tier_used_bytes":      mib,
		"certus_memory_tier_free_bytes":      3 * mib,
	} {
		if got := h.metric(0, name); got != want {
			t.Errorf("%s = %v, want %v", name, got, want)
		}
	}
	if s := h.state(0, "k1"); s != DRAMClean {
		t.Fatalf("k1 %v", s)
	}
	ev := h.handle["a"].TakeEvents("a")
	if len(ev) != 1 || ev[0].Key != "k1" || ev[0].Removed || ev[0].Tier != "STORAGE" {
		t.Fatalf("events %+v", ev)
	}
}

func TestDiskHitPromotesAndEvicts(t *testing.T) {
	h := oneNode(t, opts(2, "", ""))
	h.attach("a", 0, []int{0}, mib)
	h.store(0, "a", 1, keys("k1", "k2"), nil)
	h.store(10*msT, "a", 2, keys("k3", "k4"), nil) // demotes k1, k2 (written through by now)
	var res []kvstore.LookupResult
	h.lookup(20*msT, "a", keys("k1"), &res, nil)
	h.load(20*msT, "a", 3, keys("k1"))
	h.settle(60 * 1000 * msT)

	if res[0] != kvstore.Hit {
		t.Fatalf("a disk-only key must be a hit: %v", res)
	}
	if !h.done[3] {
		t.Fatal("load failed")
	}
	want := map[string]State{"k1": DRAMClean, "k2": SSDOnly, "k3": SSDOnly, "k4": DRAMClean}
	for k, w := range want {
		if s := h.state(0, k); s != w {
			t.Errorf("%s: %v, want %v", k, s, w)
		}
	}
	for name, w := range map[string]float64{
		"certus_lookup_hits_ssd_total":  1,
		"certus_lookup_hits_dram_total": 0,
		"certus_evictions_total":        3,
		"certus_nvme_read_bytes_total":  mib,
		"certus_model_promotions_total": 1,
	} {
		if got := h.metric(0, name); got != w {
			t.Errorf("%s = %v, want %v", name, got, w)
		}
	}
	// The lookup's CHECK holds the channel to 20010; PIN 20010..20020; LOOKUP at 20020: the
	// per-key work (6) -> 20026, the disk read 100 + 1048.6 us -> 21175; the 105 us flow
	// overlaps it, so the copies end with the read; then the round trip -> 21185.
	if h.doneAt[3] != 21185 {
		t.Fatalf("disk load done at %d", h.doneAt[3])
	}
}

func TestStoreDeclinesAndAlreadyResident(t *testing.T) {
	h := oneNode(t, opts(4, "", ""))
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 0, []int{1}, mib)
	h.store(0, "a", 1, keys("k0"), nil)
	// A's channel is busy with a load's PIN from 1000, so A's CHECK of k1 waits for the PIN's
	// reply (1010) and its RESERVE runs at 1020; B's CHECK at 1002 still sees k1 absent and B
	// reserves it at 1012; A's RESERVE then finds the slot and is refused as already resident,
	// before any eviction.
	h.load(1000, "a", 2, keys("k0"))
	var accA, accB, accB2, accA2 []kvstore.Key
	h.store(1001, "a", 3, keys("k1"), &accA)
	h.store(1002, "b", 4, keys("k1"), &accB)
	// While B's k1 is reserved and uncommitted, a CHECK sees it pending: declined.
	h.store(1015, "b", 5, keys("k1"), &accA2)
	// Once B's commit is in, k1 is resident: declined. k0 is resident too.
	h.store(5*msT, "b", 6, keys("k1", "k0", "k9"), &accB2)
	h.settle(60 * 1000 * msT)

	if !reflect.DeepEqual(accA, keys("k1")) || !reflect.DeepEqual(accB, keys("k1")) {
		t.Fatalf("both CHECKs pass: %v %v", accA, accB)
	}
	if len(accA2) != 0 {
		t.Fatalf("pending key accepted: %v", accA2)
	}
	if !reflect.DeepEqual(accB2, keys("k9")) {
		t.Fatalf("resident keys accepted: %v", accB2)
	}
	if got := h.metric(0, "certus_store_already_resident_total"); got != 1 {
		t.Fatalf("already_resident %v", got)
	}
	if !h.done[3] {
		t.Fatal("A's store job must still complete (it moved nothing)")
	}
	if h.cost[3] != 1020+10-1001 || h.cost[4] != 20 {
		t.Fatalf("scheduler costs %d and %d", h.cost[3], h.cost[4])
	}
	// B's own RESERVE replies at 1022; a store declining every key then costs its CHECK only.
	if h.cost[5] != 1022+10-1015 {
		t.Fatalf("a store that declines every key costs its CHECK only: %d", h.cost[5])
	}
	if ev := h.handle["a"].TakeEvents("a"); len(ev) != 1 || ev[0].Key != "k0" {
		t.Fatalf("A stored only k0: %+v", ev)
	}
	if ev := h.handle["b"].TakeEvents("b"); len(ev) != 2 || ev[0].Key != "k1" || ev[1].Key != "k9" {
		t.Fatalf("B stored k1, k9: %+v", ev)
	}
}

// slowWrite makes each write-through take 50 ms.
const slowWrite = "{count: 1, capacity_bytes: 17179869184, write_op_latency_us: 50000, write_bytes_per_second: 1.0e9, max_transfer_bytes: 1048576}"

func TestEvictionSkipsWriteThroughPinThenResumes(t *testing.T) {
	h := oneNode(t, opts(1, slowWrite, ""))
	h.attach("a", 0, []int{0}, mib)
	h.store(0, "a", 1, keys("k1"), nil)
	var acc []kvstore.Key
	h.store(1*msT, "a", 2, keys("k2"), &acc)
	h.run(30 * msT)
	if s := h.state(0, "k1"); s != DRAMWriteThrough {
		t.Fatalf("k1 %v", s)
	}
	// RESERVE at 1000: both scans see only k1, pinned by its write-through.
	if got := h.metric(0, "certus_evictions_blocked_by_pin_total"); got != 2 {
		t.Fatalf("blocked_by_pin %v", got)
	}
	if got := h.metric(0, "certus_evictions_blocked_unpersisted_total"); got != 0 {
		t.Fatalf("a pinned entry is not counted unpersisted: %v", got)
	}
	h.settle(60 * 1000 * msT)
	// k1's write-through lands at 141 + 50000 + 1049 = 51190; the parked RESERVE (t0 = 1010)
	// retries at its next 20 ms tick, 61010, after two retries that would have failed.
	if got := h.metric(0, "certus_store_backpressure_events_total"); got != 3 {
		t.Fatalf("backpressure %v", got)
	}
	if got := h.metric(0, "certus_eviction_scans_exhausted_total"); got != 2 {
		t.Fatalf("scans exhausted %v", got)
	}
	if s := h.state(0, "k1"); s != SSDOnly {
		t.Fatalf("k1 %v", s)
	}
	if s := h.state(0, "k2"); s != DRAMClean {
		t.Fatalf("k2 %v", s)
	}
	// Reply 61020, copy device 61036, flow 105 -> 61141. The scheduler was charged only the
	// two round trips: the backpressure stall is the known gap.
	if h.doneAt[2] != 61141 || !h.done[2] || h.cost[2] != 20 {
		t.Fatalf("store 2 done at %d", h.doneAt[2])
	}
}

// tinyDrive's regions cannot hold a 1 MiB element (slab 64 KiB), so every write-through fails.
const tinyDrive = "{count: 1, capacity_bytes: 16777216}"

func TestFailedWriteThroughStuckAndDropAtDeadline(t *testing.T) {
	h := oneNode(t, opts(1, tinyDrive, "store: {backpressure_ms: 100}\n"))
	h.attach("a", 0, []int{0}, mib)
	h.store(0, "a", 1, keys("k1"), nil)
	var acc []kvstore.Key
	h.store(1*msT, "a", 2, keys("k2"), &acc)
	h.settle(60 * 1000 * msT)

	if s := h.state(0, "k1"); s != DRAMStuck {
		t.Fatalf("k1 %v", s)
	}
	if s := h.state(0, "k2"); s != Absent {
		t.Fatalf("k2 %v", s)
	}
	for name, w := range map[string]float64{
		// two scans at 1010, two at the deadline retry 101010
		"certus_evictions_blocked_unpersisted_total": 4,
		"certus_evictions_blocked_by_pin_total":      0,
		"certus_eviction_scans_exhausted_total":      4,
		// attempts at 1010, 21010, 41010, 61010, 81010 are before the deadline 101010
		"certus_store_backpressure_events_total":            5,
		"certus_model_store_drops_after_backpressure_total": 1,
		"certus_model_write_through_failures_total":         1,
		"certus_store_drops_on_full_total":                  0,
	} {
		if got := h.metric(0, name); got != w {
			t.Errorf("%s = %v, want %v", name, got, w)
		}
	}
	if !reflect.DeepEqual(acc, keys("k2")) || !h.done[2] || h.doneAt[2] != 101020 {
		t.Fatalf("store 2: accepted %v done %v at %d", acc, h.done[2], h.doneAt[2])
	}
	if ev := h.handle["a"].TakeEvents("a"); len(ev) != 1 || ev[0].Key != "k1" {
		t.Fatalf("only k1 was committed: %+v", ev)
	}
}

func TestBackpressureResumesOnUnpin(t *testing.T) {
	// k1 is clean but pinned by a slow load; a store of k2 parks and resumes on the unpin.
	h := oneNode(t, opts(1, "", ""))
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 0, []int{1}, mib)
	h.store(0, "a", 1, keys("k1"), nil)
	h.load(10*msT, "a", 2, keys("k1")) // PIN 10000; done 10125 (then UNPIN)
	h.store(10005, "b", 3, keys("k2"), nil)
	h.settle(60 * 1000 * msT)
	// RESERVE at 10015 parks (k1 pinned); the unpin at 10125 arms the tick at 30015.
	if got := h.metric(0, "certus_store_backpressure_events_total"); got != 1 {
		t.Fatalf("backpressure %v", got)
	}
	if h.doneAt[3] != 30015+10+16+105 {
		t.Fatalf("store done at %d", h.doneAt[3])
	}
	if s := h.state(0, "k2"); s != DRAMClean {
		t.Fatalf("k2 %v", s)
	}
}

func TestChannelSerialization(t *testing.T) {
	setup := func(o string, engines ...kvstore.EngineRef) *fakeHost {
		h := oneNode(t, o)
		for i, e := range engines {
			h.attach(e, 0, []int{i}, mib)
		}
		h.store(0, engines[0], 1, keys("k1", "k2"), nil)
		return h
	}
	// One engine, two loads at once: one request in flight at a time, FIFO. A's PIN 10000,
	// B's PIN 10010, A's LOOKUP 10020 -> 10135, B's LOOKUP 10135 -> 10250 (each: the flow,
	// overlapping the per-key work, then the round trip).
	h := setup(opts(4, "", ""), "a")
	h.load(10*msT, "a", 2, keys("k1"))
	h.load(10*msT, "a", 3, keys("k2"))
	h.settle(60 * 1000 * msT)
	if h.doneAt[2] != 10135 || h.doneAt[3] != 10250 {
		t.Fatalf("one engine: done at %d and %d", h.doneAt[2], h.doneAt[3])
	}
	// Two engines: each has its own channel; both loads take 125 us.
	h = setup(opts(4, "", ""), "a", "b")
	h.load(10*msT, "a", 2, keys("k1"))
	h.load(10*msT, "b", 3, keys("k2"))
	h.settle(60 * 1000 * msT)
	if h.doneAt[2] != 10125 || h.doneAt[3] != 10125 {
		t.Fatalf("two engines: done at %d and %d", h.doneAt[2], h.doneAt[3])
	}
	// Two engines, one channel on the instance: B waits for each of A's requests.
	o := strings.Replace(opts(4, "", ""), "      memory_tier_bytes", "      channels: 1\n      memory_tier_bytes", 1)
	h = setup(o, "a", "b")
	h.load(10*msT, "a", 2, keys("k1"))
	h.load(10*msT, "b", 3, keys("k2"))
	h.settle(60 * 1000 * msT)
	if h.doneAt[2] != 10135 || h.doneAt[3] != 10250 {
		t.Fatalf("one channel: done at %d and %d", h.doneAt[2], h.doneAt[3])
	}
}

func TestDiskEvictorDefersFrees(t *testing.T) {
	h := oneNode(t, opts(2, "", "disk_evictor: {threshold: 0.001, low_watermark: 0.0}\n"))
	h.attach("a", 0, []int{0}, mib)
	for i := 1; i <= 6; i++ {
		h.store(Time(i)*10*msT, "a", kvstore.JobID(i), keys(fmt.Sprintf("k%d", i)), nil)
	}
	st := h.stores[0].(*store)
	h.run(4900 * msT)
	before := st.diskUtilization()
	if before < 0.001 {
		t.Fatalf("utilization %v below the threshold", before)
	}
	for i := 1; i <= 4; i++ {
		if s := h.state(0, fmt.Sprintf("k%d", i)); s != SSDOnly {
			t.Fatalf("k%d %v", i, s)
		}
	}
	h.run(5100 * msT) // the evictor's first period, at 5 s
	if got := h.metric(0, "certus_model_ssd_evictions_total"); got != 4 {
		t.Fatalf("removed %v", got)
	}
	if got := h.metric(0, "certus_evictions_total"); got != 8 {
		t.Fatalf("eviction events %v (4 demotions + 4 removals)", got)
	}
	for i := 1; i <= 6; i++ {
		want := Absent
		if i > 4 {
			want = DRAMClean
		}
		if s := h.state(0, fmt.Sprintf("k%d", i)); s != want {
			t.Fatalf("k%d %v, want %v", i, s, want)
		}
	}
	if u := st.diskUtilization(); u != before {
		t.Fatalf("frees must wait for the checkpoint: %v -> %v", before, u)
	}
	var res []kvstore.LookupResult
	h.lookup(6000*msT, "a", keys("k1", "k5"), &res, nil)
	h.run(29900 * msT)
	if !reflect.DeepEqual(res, []kvstore.LookupResult{kvstore.Miss, kvstore.Hit}) {
		t.Fatalf("lookup after removal %v", res)
	}
	if u := st.diskUtilization(); u != before {
		t.Fatalf("frees before the checkpoint: %v -> %v", before, u)
	}
	h.run(30100 * msT) // the checkpoint at 30 s returns the extents
	after := st.diskUtilization()
	if after >= before {
		t.Fatalf("checkpoint freed nothing: %v -> %v", before, after)
	}
	var removed int
	for _, e := range h.handle["a"].TakeEvents("a") {
		if e.Removed {
			removed++
		}
	}
	if removed != 4 {
		t.Fatalf("removed events %d", removed)
	}
	h.checkLiveness()
}

func TestTwoSocketsTwoStores(t *testing.T) {
	h := oneNode(t, opts(4, "", ""))
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 0, []int{2}, mib)
	if h.handle["a"] == h.handle["b"] {
		t.Fatal("engines on two sockets share a store")
	}
	h.store(0, "a", 1, keys("ka"), nil)
	h.store(0, "b", 2, keys("kb"), nil)
	var ra, rb []kvstore.LookupResult
	h.lookup(5*msT, "a", keys("ka", "kb"), &ra, nil)
	h.lookup(5*msT, "b", keys("ka", "kb"), &rb, nil)
	h.load(6*msT, "a", 3, keys("ka"))
	h.load(6*msT, "b", 4, keys("kb"))
	h.settle(60 * 1000 * msT)
	if !reflect.DeepEqual(ra, []kvstore.LookupResult{kvstore.Hit, kvstore.Miss}) ||
		!reflect.DeepEqual(rb, []kvstore.LookupResult{kvstore.Miss, kvstore.Hit}) {
		t.Fatalf("lookups %v %v", ra, rb)
	}
	if h.doneAt[3] != h.doneAt[4] || !h.done[3] || !h.done[4] {
		t.Fatal("independent loads must take the same time")
	}
	for i := 0; i < 2; i++ {
		if got := h.metric(i, "certus_lookup_hits_dram_total"); got != 1 {
			t.Fatalf("store %d hits %v", i, got)
		}
	}
	m := h.stores[1].Metrics(h.now)
	f, _ := m.Family("certus_lookup_hits_total")
	if f.Samples[0].Labels["socket"] != "1" {
		t.Fatalf("labels %v", f.Samples[0].Labels)
	}
	if !strings.Contains(strings.Join(h.log, "\n"), "flow") {
		t.Fatal("no flows")
	}
}

func TestAttachAndOptionErrors(t *testing.T) {
	s := site(0, 4, 10e9)
	noStore := strings.Replace(opts(4, "", ""), "    - gpus: [2, 3]\n", "    - gpus: [2, 3]\n      no_store: true\n", 1)
	pl, err := New(kvstore.Config{Options: []byte(noStore), Sites: []kvstore.Site{s}})
	if err != nil {
		t.Fatal(err)
	}
	layout := kvstore.KVLayout{KeyBytes: mib, BlocksPerKey: 1, TokensPerBlock: 16, Ranks: 1}
	at := func(gpu int) kvstore.EngineSite { return kvstore.EngineSite{GPUs: []int{gpu}} }
	if _, err := pl.Attach("x", at(2), layout); err == nil || !strings.Contains(err.Error(), "no Certus instance") {
		t.Fatalf("engine on a socket without a store: %v", err)
	}
	if _, err := pl.Attach("y", at(7), layout); err == nil {
		t.Fatal("GPU on no socket accepted")
	}
	if _, err := pl.Attach("z", at(0), layout); err != nil {
		t.Fatal(err)
	}
	other := layout
	other.KeyBytes = 2 * mib
	if _, err := pl.Attach("w", at(1), other); err == nil || !strings.Contains(err.Error(), "mixed slot sizes") {
		t.Fatalf("mixed slot sizes: %v", err)
	}
	if _, err := pl.Attach("v", at(0), layout); err == nil {
		t.Fatal("two engines on one GPU accepted")
	}
	if _, err := New(kvstore.Config{Options: []byte(opts(4, "", "bogus: 1\n")), Sites: []kvstore.Site{s}}); err == nil {
		t.Fatal("unknown field accepted")
	}
	for _, name := range []string{"optimized", "session-lists"} {
		if _, err := New(kvstore.Config{Options: []byte(opts(4, "", "policy: "+name+"\n")), Sites: []kvstore.Site{s}}); err != nil {
			t.Fatalf("policy %s refused: %v", name, err)
		}
	}
	if _, err := New(kvstore.Config{Options: []byte(opts(4, "", "policy: fifo\n")), Sites: []kvstore.Site{s}}); err == nil {
		t.Fatal("an unknown policy accepted")
	}
	if _, err := New(kvstore.Config{Sites: []kvstore.Site{s}}); err == nil {
		t.Fatal("no options accepted")
	}
}

// workload drives a deterministic mixed load: two engines on one instance with a small memory
// tier, storing and loading overlapping keys, so eviction, backpressure, disk hits, promotion
// and the disk evictor all run. extra is appended to the options.
func workload(t *testing.T, extra string) *fakeHost {
	slowish := "{count: 2, capacity_bytes: 17179869184, write_op_latency_us: 3000, max_transfer_bytes: 1048576}"
	h := oneNode(t, opts(4, slowish, "disk_evictor: {threshold: 0.001, low_watermark: 0.0}\nstore: {backpressure_ms: 200}\n"+extra))
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 0, []int{1}, mib)
	var x uint64 = 12345
	rnd := func(n int) int { x = x*6364136223846793005 + 1442695040888963407; return int((x >> 33) % uint64(n)) }
	id := kvstore.JobID(0)
	for step := 0; step < 400; step++ {
		e := kvstore.EngineRef([]string{"a", "b"}[rnd(2)])
		at := Time(step)*2*msT + Time(rnd(1000))
		var ks []kvstore.Key
		for n := 1 + rnd(4); len(ks) < n; {
			k := kvstore.Key(fmt.Sprintf("k%d", rnd(40)))
			dup := false
			for _, y := range ks {
				dup = dup || y == k
			}
			if !dup {
				ks = append(ks, k)
			}
		}
		id++
		if rnd(2) == 0 {
			h.store(at, e, id, ks, nil)
			continue
		}
		jid := id
		h.call(at, func() {
			st := h.handle[e]
			var hits []kvstore.Key
			res, _ := st.Lookup(e, kvstore.ReqContext{}, ks, h.now)
			for i, r := range res {
				if r == kvstore.Hit {
					hits = append(hits, ks[i])
				}
			}
			if len(hits) == 0 {
				return
			}
			h.begun[jid] = true
			h.logf("load %s job %d %v", e, jid, hits)
			h.apply(st, st.BeginLoad(e, kvstore.Job{ID: jid, Transfer: 7, Keys: hits, Bytes: int64(len(hits))}, h.now))
		})
	}
	h.run(600 * 1000 * msT)
	h.checkLiveness()
	return h
}

func TestWorkloadLivenessAndDeterminism(t *testing.T) {
	h1 := workload(t, "")
	h2 := workload(t, "")
	if !reflect.DeepEqual(h1.log, h2.log) {
		t.Fatal("two runs logged differently")
	}
	m1, m2 := h1.pl.(*plugin).metricsOf(h1.now), h2.pl.(*plugin).metricsOf(h2.now)
	if !reflect.DeepEqual(m1, m2) {
		t.Fatal("two runs' metrics differ")
	}
	for _, name := range []string{"certus_lookup_hits_dram_total", "certus_lookup_hits_ssd_total",
		"certus_evictions_total", "certus_store_backpressure_events_total", "certus_model_ssd_evictions_total"} {
		if h1.metric(0, name) == 0 {
			t.Errorf("the workload never exercised %s", name)
		}
	}
	t.Logf("%d log lines; hits dram %v ssd %v, evictions %v, backpressure %v, blocked_by_pin %v, removed %v",
		len(h1.log), h1.metric(0, "certus_lookup_hits_dram_total"), h1.metric(0, "certus_lookup_hits_ssd_total"),
		h1.metric(0, "certus_evictions_total"), h1.metric(0, "certus_store_backpressure_events_total"),
		h1.metric(0, "certus_evictions_blocked_by_pin_total"), h1.metric(0, "certus_model_ssd_evictions_total"))
}

// The workload runs live under the two alternative policies too. Under session-lists, with
// every block in session 0, the memory-tier pool's one leaf is its newest slot, which in this
// workload is a reservation whenever DRAM eviction scans it (neither refusal counter moves), so
// DRAM eviction never succeeds and stores back off; the policy's own rules imply that under
// today's wiring; it is not a model fault.
func TestWorkloadOtherPolicies(t *testing.T) {
	for _, name := range []string{"optimized", "session-lists"} {
		h := workload(t, "policy: "+name+"\n")
		t.Logf("%s: hits dram %v ssd %v, evictions %v, backpressure %v, blocked_by_pin %v, blocked_unpersisted %v", name,
			h.metric(0, "certus_lookup_hits_dram_total"), h.metric(0, "certus_lookup_hits_ssd_total"),
			h.metric(0, "certus_evictions_total"), h.metric(0, "certus_store_backpressure_events_total"),
			h.metric(0, "certus_evictions_blocked_by_pin_total"), h.metric(0, "certus_evictions_blocked_unpersisted_total"))
		if name == "optimized" && h.metric(0, "certus_evictions_total") == 0 {
			t.Errorf("optimized: the workload never evicted")
		}
	}
}

func TestTP2KeysPerRank(t *testing.T) {
	h := oneNode(t, opts(4, "", ""))
	h.attach("tp", 0, []int{0, 1}, mib) // ranks 0, 1 on GPUs 0, 1
	h.store(0, "tp", 1, keys("k1"), nil)
	var res []kvstore.LookupResult
	h.lookup(5*msT, "tp", keys("k1"), &res, nil)
	h.load(5*msT, "tp", 2, keys("k1"))
	h.settle(60 * 1000 * msT)
	st := h.stores[0].(*store)
	if st.BlockState("k1", 0) != DRAMClean || st.BlockState("k1", 1) != DRAMClean {
		t.Fatalf("one slot per rank: %v %v", st.BlockState("k1", 0), st.BlockState("k1", 1))
	}
	if res[0] != kvstore.Hit {
		t.Fatalf("lookup %v", res)
	}
	// The ranks copy at once over their own GPUs' links: as long as one rank alone.
	if h.doneAt[1] != 141 || h.doneAt[2] != 5135 {
		t.Fatalf("done at %d and %d", h.doneAt[1], h.doneAt[2])
	}
	if got := h.metric(0, "certus_gpu_bytes_transferred_total"); got != 2*mib {
		t.Fatalf("gpu bytes %v", got)
	}
	if got := h.metric(0, "certus_memory_tier_used_bytes"); got != 2*mib {
		t.Fatalf("used %v", got)
	}
	if ev := h.handle["tp"].TakeEvents("tp"); len(ev) != 1 {
		t.Fatalf("one stored event per logical key: %+v", ev)
	}
}

func TestLookupCostBehindBusyChannel(t *testing.T) {
	h := oneNode(t, opts(4, "", ""))
	h.attach("a", 0, []int{0}, mib)
	// Stored by separate jobs, so neither key has a commit group: each CHECK is single-key.
	h.store(0, "a", 1, keys("k0"), nil)
	h.store(300, "a", 3, keys("k1"), nil)
	var c1, c2, c3 kvstore.SchedulerCost
	h.load(1000, "a", 2, keys("k0")) // PIN 1000..1010
	// The PIN holds the channel to 1010: the CHECK waits 7 us, then takes its 10 us round trip.
	h.lookup(1003, "a", keys("k1"), nil, &c1)
	// The LOOKUP starts after that CHECK (1020); its flow (overlapping the per-key work) and
	// reply are expected to end at 1135: a CHECK at 1025 waits for it, then its round trip.
	h.lookup(1025, "a", keys("k1"), nil, &c2)
	// Two uncached keys: two round trips on a free channel.
	h.lookup(5000, "a", keys("k0", "k1"), nil, &c3)
	h.settle(60 * 1000 * msT)
	if c1 != 7+10 || c2 != 1135-1025+10 || c3 != 20 {
		t.Fatalf("costs %d %d %d", c1, c2, c3)
	}
	if h.doneAt[2] != 1135 {
		t.Fatalf("load done at %d", h.doneAt[2])
	}
}

func TestLookupCacheAfterTouch(t *testing.T) {
	h := oneNode(t, opts(4, "", ""))
	h.attach("a", 0, []int{0}, mib)
	h.store(0, "a", 1, keys("k1"), nil)
	var r1, r2 []kvstore.LookupResult
	var c1, c2, c3 kvstore.SchedulerCost
	h.call(5000, func() { h.handle["a"].Touch("a", kvstore.ReqContext{}, keys("k1", "k2"), h.now) })
	h.lookup(5500, "a", keys("k1", "k2"), &r1, &c1) // both answered by the cache
	h.lookup(6001, "a", keys("k1"), &r2, &c2)       // the TTL (1000 us) has passed
	h.call(7000, func() { h.handle["a"].Touch("a", kvstore.ReqContext{}, keys("k1"), h.now) })
	var accepted []kvstore.Key
	h.store(7100, "a", 3, keys("k5"), &accepted) // prepare_store drops the kept answers
	h.lookup(7200, "a", keys("k1"), nil, &c3)
	h.settle(60 * 1000 * msT)
	if c1 != 0 || !reflect.DeepEqual(r1, []kvstore.LookupResult{kvstore.Hit, kvstore.Miss}) {
		t.Fatalf("cached lookup %v cost %d", r1, c1)
	}
	if c2 != 10 || r2[0] != kvstore.Hit {
		t.Fatalf("expired cache: %v cost %d", r2, c2)
	}
	// The store's CHECK and RESERVE hold the channel 7100..7120; the copy follows. The CHECK
	// at 7200 waits for the copy's expected end (7120 + 10 + 6 + 105 = 7241).
	if c3 != 7241-7200+10 {
		t.Fatalf("lookup after prepare_store cost %d", c3)
	}
}

// TestRepeatedLookupsDoNotStarveTheChannel reproduces an integrated-run hang: an engine whose
// schedules run nothing does not advance its clock by the cost it is charged, and it looks the
// same waiting request up again at each later instant. The scheduler's channel hold must
// follow the engine's clock, not chain those calls ever further ahead of it, or the engine's
// own load behind them waits far past the end of the run.
func TestRepeatedLookupsDoNotStarveTheChannel(t *testing.T) {
	h := oneNode(t, opts(4, "", ""))
	h.attach("a", 0, []int{0}, mib)
	h.store(0, "a", 1, keys("k1"), nil)
	var waiting []kvstore.Key
	for i := 0; i < 100; i++ {
		waiting = append(waiting, kvstore.Key(fmt.Sprintf("w%d", i)))
	}
	h.load(1000, "a", 2, keys("k1")) // PIN 1000..1010; its LOOKUP waits behind the CHECKs
	costs := make([]kvstore.SchedulerCost, 50)
	for i := range costs {
		h.lookup(1000+Time(i)*100, "a", waiting, nil, &costs[i]) // 100 CHECKs, 1000 us each call
	}
	// Two calls of one schedule (one instant) run one after the other; each is charged once.
	var s1, s2 kvstore.SchedulerCost
	h.lookup(9000, "a", keys("w0"), nil, &s1)
	h.lookup(9000, "a", keys("w1"), nil, &s2)
	h.settle(60 * 1000 * msT)
	if costs[0] != 10+1000 { // the first waits for the PIN
		t.Fatalf("first lookup cost %d", costs[0])
	}
	for i, c := range costs[1:] {
		if c != 1000 {
			t.Fatalf("lookup %d cost %d: each later call starts from its own instant", i+1, c)
		}
	}
	// The last call (5900) holds the channel to 6900; then LOOKUP 6900: flow 105, round trip 10.
	if h.doneAt[2] != 7015 {
		t.Fatalf("load done at %d", h.doneAt[2])
	}
	if s1 != 10 || s2 != 10 {
		t.Fatalf("same-instant costs %d and %d", s1, s2)
	}
}
