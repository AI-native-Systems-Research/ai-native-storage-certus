package certusblis

import (
	"fmt"
	"reflect"
	"testing"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
)

// Keys one store committed together are one commit group: the first uncached lookup of the
// group CHECKs all of it in one round trip, and the rest are answered from the kept answers
// while they are fresh (manager.py:489-540).
func TestACommitGroupIsCheckedInOneRoundTrip(t *testing.T) {
	h := oneNode(t, opts(16, "", ""))
	h.attach("a", 0, []int{0}, mib)
	h.store(0, "a", 1, keys("g0", "g1", "g2", "g3"), nil)
	h.store(300, "a", 2, keys("solo"), nil) // a group of one records nothing
	var res []kvstore.LookupResult
	var c1, c2, c3 kvstore.SchedulerCost
	h.lookup(5000, "a", keys("g0", "g1", "g2", "g3"), &res, &c1)
	h.lookup(5500, "a", keys("g2"), nil, &c2) // the group's answers are still fresh
	h.lookup(9000, "a", keys("solo", "g1"), nil, &c3)
	h.settle(60 * 1000 * msT)
	if !reflect.DeepEqual(res, results(kvstore.Hit, 4)) || c1 != 10 {
		t.Fatalf("group lookup %v cost %d, want 4 hits in one 10 us round trip", res, c1)
	}
	if c2 != 0 {
		t.Fatalf("fresh group answer cost %d", c2)
	}
	// Past the TTL: solo is a single-key CHECK, g1 a new group CHECK.
	if c3 != 20 {
		t.Fatalf("expired answers cost %d, want two round trips", c3)
	}
}

// A store's keys are cut into consecutive groups of at most CommitGroupMax; the last, shorter
// one is a group of its own.
func TestCommitGroupsAreCutAtTheirMaximum(t *testing.T) {
	n := 2*CommitGroupMax + 2
	h := oneNode(t, opts(2*n, "", ""))
	h.attach("a", 0, []int{0}, mib)
	ks := nkeys("k", n)
	h.store(0, "a", 1, ks, nil)
	var res []kvstore.LookupResult
	var cost kvstore.SchedulerCost
	h.lookup(50*msT, "a", ks, &res, &cost)
	h.settle(60 * 1000 * msT)
	if !reflect.DeepEqual(res, results(kvstore.Hit, n)) {
		t.Fatalf("lookup %v", res)
	}
	if cost != 3*10 {
		t.Fatalf("cost %d, want three group round trips", cost)
	}
}

// A group CHECK answers resident only: a member that is not stored reads as a miss, and a
// member's miss is kept like a hit (it costs no second round trip while fresh).
func TestAGroupCheckKeepsMisses(t *testing.T) {
	h := oneNode(t, opts(16, "", ""))
	h.attach("a", 0, []int{0}, mib)
	h.store(0, "a", 1, keys("a0", "a1"), nil)
	st := h.stores[0].(*store)
	// A record naming a key that was never stored (a hint only, as after an aborted store).
	h.call(1001, func() { st.recordCommitGroup(st.engine("a"), keys("a0", "absent")) })
	var res []kvstore.LookupResult
	var c1, c2 kvstore.SchedulerCost
	h.lookup(5000, "a", keys("a0"), &res, &c1)
	var res2 []kvstore.LookupResult
	h.lookup(5100, "a", keys("absent"), &res2, &c2)
	h.settle(60 * 1000 * msT)
	if res[0] != kvstore.Hit || res2[0] != kvstore.Miss || c1 != 10 || c2 != 0 {
		t.Fatalf("a0 %v (%d), absent %v (%d)", res, c1, res2, c2)
	}
}

// The record keeps at most CommitGroupKeysMax keys, dropping the least recently recorded.
func TestTheCommitGroupRecordIsBounded(t *testing.T) {
	s := &store{}
	es := &engineState{}
	per := CommitGroupMax
	groups := CommitGroupKeysMax/per + 1
	for g := 0; g < groups; g++ {
		s.recordCommitGroup(es, nkeys(fmt.Sprintf("g%d-", g), per))
	}
	if es.groupOrder.Len() != CommitGroupKeysMax || len(es.groups) != CommitGroupKeysMax {
		t.Fatalf("record holds %d keys (%d in order), want %d", len(es.groups), es.groupOrder.Len(), CommitGroupKeysMax)
	}
	if _, ok := es.groups["g0-0"]; ok {
		t.Fatal("the oldest group was kept")
	}
	if _, ok := es.groups[kvstore.Key(fmt.Sprintf("g%d-0", groups-1))]; !ok {
		t.Fatal("the newest group was dropped")
	}
	// Re-recording a key moves it to the newest end and points it at its new group.
	s.recordCommitGroup(es, keys("g1-0", "fresh"))
	if es.groupOrder.Back().Value.(kvstore.Key) != "fresh" || !reflect.DeepEqual(es.groups["g1-0"].keys, keys("g1-0", "fresh")) {
		t.Fatal("a re-recorded key kept its old group or place")
	}
}
