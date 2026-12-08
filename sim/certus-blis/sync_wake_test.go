package certusblis

import (
	"strings"
	"testing"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
)

// A Lookup runs nothing (it returns no actions), so the store's clock stays at its last
// action-returning call. With a zero control round trip, a Lookup at a later instant by an engine
// whose store request is queued behind a busy channel books a scheduler hold that ends at the
// Lookup's own instant. That hold is over, so nothing may be armed for it: a wake armed at the
// call's instant would be answered by NextWake as now, which the host refuses.
func TestLookupAtALaterInstantArmsNoWakeAtNow(t *testing.T) {
	o := strings.Replace(opts(4, "", ""), "  control_rtt_us: 10\n", "  control_rtt_us: 0\n", 1)
	o = strings.Replace(o, "    - gpus: [0, 1]\n", "    - gpus: [0, 1]\n      channels: 1\n", 1)
	h := oneNode(t, o)
	h.attach("a", 0, []int{0}, mib)
	h.attach("b", 0, []int{1}, mib)
	h.store(0, "a", 1, keys("ka"), nil) // takes the instance's only channel
	h.store(0, "b", 2, keys("kb"), nil) // queues behind it
	var res []kvstore.LookupResult
	h.lookup(10, "b", keys("kb"), &res, nil) // checkWake fails the test on a wake at 10
	h.settle(60 * 1000 * msT)
	if h.metric(0, "certus_store_backpressure_events_total") != 0 {
		t.Fatal("unexpected backpressure")
	}
}

// armSync judges a hold against the caller's instant, not the store's last entered one: a Lookup
// leaves s.now behind, and a hold ending at the Lookup's instant (a busy op past its estimated end,
// with a zero round trip) is over and arms nothing, while one ending later arms its wake.
func TestArmSyncJudgesTheHoldAgainstTheCallersInstant(t *testing.T) {
	s := &store{}
	s.now = 0 // the last action-returning call
	es := &engineState{queue: []*op{{kind: opReserve}}, syncUntil: 10}
	s.armSync(es, 10)
	if es.syncTimer.live() {
		t.Fatal("a hold ending at the caller's instant armed a wake")
	}
	s.armSync(es, 9)
	if !es.syncTimer.live() || es.syncTimer.at != 10 {
		t.Fatalf("a hold ending after the caller's instant armed %+v, want a wake at 10", es.syncTimer)
	}
}
