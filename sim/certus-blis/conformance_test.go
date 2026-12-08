package certusblis

import (
	"strings"
	"testing"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore/kvstoretest"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/plan"
)

// The plugin passes the store contract's conformance suite (BC-H1-1 to BC-H1-8): two sockets on
// each of two nodes; two engines sharing socket 0's store on node 0 (so commuting calls reach one
// store), one on socket 1, and one on node 1; with room for every key the suite stores, with and
// without remote fetch configured.
func TestConformance(t *testing.T) {
	layout := kvstore.KVLayout{KeyBytes: mib, BlocksPerKey: 1, TokensPerBlock: 64, Ranks: 1}
	at := func(node int, gpus ...int) kvstore.EngineSite {
		return kvstore.EngineSite{Node: plan.Endpoint{Node: node}, GPUs: gpus}
	}
	engines := []kvstoretest.Engine{
		{Ref: "a", Site: at(0, 0), Layout: layout},
		{Ref: "b", Site: at(0, 1), Layout: layout},
		{Ref: "c", Site: at(0, 2), Layout: layout},
		{Ref: "d", Site: at(1, 1), Layout: layout},
	}
	fetch := strings.Replace(opts(64, "", ""), "  control_rtt_us: 10\n",
		"  control_rtt_us: 10\n  fetch: {one_way_us: 110, qp_bytes_per_second: 6.0e9}\n", 1)
	for name, o := range map[string]string{"local": opts(64, "", ""), "fetch configured": fetch} {
		t.Run(name, func(t *testing.T) {
			kvstoretest.Run(t, kvstoretest.Suite{New: New,
				Config:  kvstore.Config{Options: []byte(o), Sites: []kvstore.Site{site(0, 4, 10e9), site(1, 4, 10e9)}, Seed: 1},
				Engines: engines})
		})
	}
}
