package certusblis

import (
	"testing"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
)

// The background memory-tier evictor demotes persisted, unpinned entries ahead of demand. With
// the threshold below the low watermark, as --memory-tier-eviction-threshold 0.5 against the
// default 0.70 gives:
//   - at 80% a pass demotes until under 70%;
//   - each later pass demotes one entry (the first under 70% ends it) while utilization stays
//     at or above 50%;
//   - so a 10-slot tier holding 8 entries settles at 4.
//
// The oldest go first.
func TestTheMemoryTierEvictorDemotesAheadOfDemand(t *testing.T) {
	h := oneNode(t, opts(10, "", "memory_tier_evictor: {threshold: 0.5}\n"))
	h.attach("a", 0, []int{0}, mib)
	ks := nkeys("k", 8)
	for i, k := range ks {
		h.store(Time(i)*msT, "a", kvstore.JobID(i+1), []kvstore.Key{k}, nil)
	}
	h.settle(30 * 1000 * msT)
	if got := h.metric(0, "certus_memory_tier_used_bytes"); got != 4*mib {
		t.Fatalf("memory tier holds %v bytes, want 4 MiB (4 of 10 slots)", got)
	}
	if got := h.metric(0, "certus_evictions_total"); got != 4 {
		t.Fatalf("%v demotions, want 4", got)
	}
	for i, k := range ks {
		want := DRAMClean
		if i < 4 {
			want = SSDOnly // the oldest were demoted
		}
		if st := h.state(0, string(k)); st != want {
			t.Fatalf("%s is %v, want %v", k, st, want)
		}
	}
}

// Off by default: a tier above any threshold keeps its entries until demand evicts them.
func TestTheMemoryTierEvictorIsOffByDefault(t *testing.T) {
	h := oneNode(t, opts(10, "", ""))
	h.attach("a", 0, []int{0}, mib)
	for i, k := range nkeys("k", 8) {
		h.store(Time(i)*msT, "a", kvstore.JobID(i+1), []kvstore.Key{k}, nil)
	}
	h.settle(30 * 1000 * msT)
	if got := h.metric(0, "certus_evictions_total"); got != 0 {
		t.Fatalf("%v demotions with the evictor off", got)
	}
}

// Only persisted entries are demoted: while their write-throughs are still in flight (pinned,
// with no disk copy) the evictor demotes nothing, however full the tier is.
func TestTheMemoryTierEvictorSkipsUnpersistedEntries(t *testing.T) {
	slow := "{count: 1, capacity_bytes: 17179869184, write_op_latency_us: 20000000, max_transfer_bytes: 1048576}"
	h := oneNode(t, opts(10, slow, "memory_tier_evictor: {threshold: 0.5}\n"))
	h.attach("a", 0, []int{0}, mib)
	for i, k := range nkeys("k", 8) {
		h.store(Time(i)*msT, "a", kvstore.JobID(i+1), []kvstore.Key{k}, nil)
	}
	h.run(10 * 1000 * msT) // well before the first write-through lands
	if got := h.metric(0, "certus_evictions_total"); got != 0 {
		t.Fatalf("%v unpersisted entries demoted", got)
	}
}
