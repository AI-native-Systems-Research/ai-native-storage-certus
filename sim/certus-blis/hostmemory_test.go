package certusblis

import (
	"testing"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/plan"
)

// A node's host memory is every socket's memory tier on it, summed; a node with no site holds
// none (contract: Plugin.HostBytes).
func TestHostBytesSumsTheNodesSockets(t *testing.T) {
	opts := `
host:
  nic_socket: 0
  sockets:
    - gpus: [0]
      memory_tier_bytes: 4294967296
    - gpus: [1]
`
	pl, err := New(kvstore.Config{Options: []byte(opts), Sites: []kvstore.Site{site(0, 2, 24e9), site(1, 2, 24e9)}, Seed: 1})
	if err != nil {
		t.Fatal(err)
	}
	want := int64(4<<30) + DefaultMemoryTierBytes
	for _, n := range []int{0, 1} {
		if got := pl.HostBytes(plan.Endpoint{Node: n}); got != want {
			t.Errorf("node %d holds %d bytes, want %d (4 GiB and the default tier)", n, got, want)
		}
	}
	if got := pl.HostBytes(plan.Endpoint{Node: 7}); got != 0 {
		t.Errorf("a node with no site holds %d bytes", got)
	}
}
