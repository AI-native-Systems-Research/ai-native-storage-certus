package certusblis

import (
	"testing"
)

// A load's copies to the GPU overlap its disk reads (batch_lookup: the warm copies drain while
// the drives read, and each cold chunk is copied as it lands), so on a slow host link the load
// ends with the copies, not with the reads plus the copies.
func TestALoadOverlapsReadsWithCopies(t *testing.T) {
	h := newHost(t, opts(2, "", ""), site(0, 4, 1e9)) // 1 MiB takes 1048.6 us on the link
	h.attach("a", 0, []int{0}, mib)
	h.store(0, "a", 1, keys("k1", "k2"), nil)
	h.store(10*msT, "a", 2, keys("k3", "k4"), nil) // demotes k1 and k2
	h.load(20*msT, "a", 3, keys("k1", "k4"))       // k1 from disk, k4 from DRAM
	h.settle(60 * 1000 * msT)
	if !h.done[3] {
		t.Fatal("load failed")
	}
	// PIN 20000..20010; LOOKUP at 20010: per-key work 2 x 5.59 -> 20022, k1's read 100 +
	// 1048.6 us -> 21171. The copies of both keys, 2097.2 us from 20010, end at 22108, after
	// the read; then the round trip -> 22118. In sequence it would be 21171 + 2098 + 10.
	if h.doneAt[3] != 22118 {
		t.Fatalf("load done at %d, want 22118", h.doneAt[3])
	}
}

// Keys the memory tier has no slot for are served one at a time through the staging buffer,
// after the scatter-gather: each key's read and its copy to the GPU, in sequence.
func TestStagedKeysAreServedOneAtATime(t *testing.T) {
	h := oneNode(t, opts(2, "", ""))
	h.attach("a", 0, []int{0}, mib)
	h.store(0, "a", 1, keys("k1", "k2"), nil)
	h.store(10*msT, "a", 2, keys("k3", "k4"), nil) // demotes k1 and k2
	// Pin k3 and k4 with a long load so promotions find no slot: k1 and k2 are staged.
	h.load(20*msT, "a", 3, keys("k3", "k4"))
	h.load(20*msT, "a", 4, keys("k1", "k2"))
	h.settle(60 * 1000 * msT)
	st := h.stores[0].(*store)
	if st.BlockState("k1", 0) != SSDOnly || st.BlockState("k2", 0) != SSDOnly {
		t.Skipf("setup: k1 %v k2 %v were not staged", st.BlockState("k1", 0), st.BlockState("k2", 0))
	}
	if !h.done[4] {
		t.Fatal("staged load failed")
	}
	// Load 4's LOOKUP follows load 3's on the channel (it ends at doneAt[3]): per-key work
	// 2 x 5.59 -> 12, then each staged key's read (100 + 1048.6 -> 1149) and its copy over the
	// 10 GB/s link (105), one after the other; the flow (210 us) ends inside that; then the
	// round trip.
	if want := h.doneAt[3] + 12 + 2*(1149+105) + 10; h.doneAt[4] != want {
		t.Fatalf("staged load done at %d, want %d (load 3 done at %d)", h.doneAt[4], want, h.doneAt[3])
	}
}
