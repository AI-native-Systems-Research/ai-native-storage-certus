// Package certusblis is a model of Certus (this repository's KV store) as a BLIS external KV
// store plugin: version 1 of design/certus-blis-plugin.md. It models the deployed
// `full-transfer` profile's memory tier and disk tier, its replacement policy (LRU, or the
// optimized and session-lists alternatives), the shm-queue channels
// and the certus_* counters those paths produce. Remote transfer (FETCH, design section 8) is
// v2: v1 ignores a request's remote_kv_source and answers every lookup locally.
//
// The model is a passive state machine as the store contract (the substrate's
// contracts/engine/kvstore) requires: no clock, no goroutines, no randomness, and behaviour
// that never depends on Go map iteration order.
package certusblis

import (
	"errors"
	"fmt"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
	"github.com/inference-sim/inference-sim/substrate/contracts/engine/plan"
)

// Time is a simulated instant in microseconds.
type Time = kvstore.Time

// Registration names the plugin as a deployment's kv_stores block and a vLLM configuration
// (kv_connector_extra_config spec_name / spec_module_path) select it.
var Registration = kvstore.Registration{
	Name:           "certus",
	SpecName:       "CertusShmqOffloadingSpec",
	SpecModulePath: "certus_shmq_connector.spec",
	New:            New,
}

func init() { kvstore.Register(Registration) }

type plugin struct {
	opts      Options
	p         params
	stores    []*store
	sites     []kvstore.Site
	byNode    map[plan.Endpoint][]*store // a site's stores, indexed by socket (nil = none)
	layouts   map[plan.Endpoint][]socketParams
	engines   map[kvstore.EngineRef]*store
	gpuOwner  map[plan.Endpoint]map[int]kvstore.EngineRef
	slotBytes int64 // uniform per deployment (design section 3); 0 until the first Attach
	attached  bool
	peer      func(addr string) (kvstore.EngineRef, bool)
}

// New builds the run's stores: one per socket that runs a Certus instance, on every site.
func New(cfg kvstore.Config) (kvstore.Plugin, error) {
	o, err := decodeOptions(cfg.Options)
	if err != nil {
		return nil, err
	}
	p, err := o.params()
	if err != nil {
		return nil, err
	}
	if _, err := newPolicy(p.policy); err != nil {
		return nil, err
	}
	for _, n := range o.nodeOverrides() {
		if _, err := o.hostFor(n); err != nil {
			return nil, err
		}
	}
	pl := &plugin{
		opts: o, p: p, sites: cfg.Sites, peer: cfg.Peer,
		byNode:   map[plan.Endpoint][]*store{},
		layouts:  map[plan.Endpoint][]socketParams{},
		engines:  map[kvstore.EngineRef]*store{},
		gpuOwner: map[plan.Endpoint]map[int]kvstore.EngineRef{},
	}
	if len(cfg.Sites) == 0 {
		return nil, errors.New("certus: no sites")
	}
	for _, site := range cfg.Sites {
		if _, dup := pl.byNode[site.Node]; dup {
			return nil, fmt.Errorf("certus: site %+v named twice", site.Node)
		}
		socks, err := o.hostFor(site.Node.Node)
		if err != nil {
			return nil, err
		}
		pl.layouts[site.Node] = socks
		idx := make([]*store, len(socks))
		for i, sp := range socks {
			if !sp.store {
				continue
			}
			if sp.drives < 1 {
				return nil, fmt.Errorf("certus: node %d socket %d: a store needs at least one drive", site.Node.Node, i)
			}
			if sp.channels < 1 {
				return nil, fmt.Errorf("certus: node %d socket %d: channels must be at least 1", site.Node.Node, i)
			}
			st, err := newStore(pl, site, sp)
			if err != nil {
				return nil, err
			}
			idx[i] = st
			pl.stores = append(pl.stores, st)
		}
		pl.byNode[site.Node] = idx
	}
	return pl, nil
}

// Attach maps an engine to the store on its first GPU's socket.
func (pl *plugin) Attach(e kvstore.EngineRef, at kvstore.EngineSite, layout kvstore.KVLayout) (kvstore.Store, error) {
	if err := layout.Validate(); err != nil {
		return nil, err
	}
	if _, dup := pl.engines[e]; dup {
		return nil, fmt.Errorf("certus: engine %q attached twice", e)
	}
	idx, ok := pl.byNode[at.Node]
	if !ok {
		return nil, fmt.Errorf("certus: engine %q is on node %+v, which has no site", e, at.Node)
	}
	if len(at.GPUs) == 0 {
		return nil, fmt.Errorf("certus: engine %q states no GPUs", e)
	}
	if len(at.GPUs) != layout.Ranks {
		return nil, fmt.Errorf("certus: engine %q has %d GPUs and %d ranks; the model needs one GPU per rank", e, len(at.GPUs), layout.Ranks)
	}
	socks := pl.layouts[at.Node]
	sockOf := func(g int) int {
		for i, sp := range socks {
			for _, x := range sp.gpus {
				if x == g {
					return i
				}
			}
		}
		return -1
	}
	sk := sockOf(at.GPUs[0])
	if sk < 0 {
		return nil, fmt.Errorf("certus: engine %q: GPU %d is on no socket of node %d's layout", e, at.GPUs[0], at.Node.Node)
	}
	st := idx[sk]
	if st == nil {
		return nil, fmt.Errorf("certus: engine %q: socket %d of node %d runs no Certus instance", e, sk, at.Node.Node)
	}
	owners := pl.gpuOwner[at.Node]
	if owners == nil {
		owners = map[int]kvstore.EngineRef{}
		pl.gpuOwner[at.Node] = owners
	}
	for _, g := range at.GPUs {
		if sockOf(g) < 0 {
			return nil, fmt.Errorf("certus: engine %q: GPU %d is on no socket", e, g)
		}
		if g >= len(st.site.Host) {
			return nil, fmt.Errorf("certus: engine %q: GPU %d has no host link in the site", e, g)
		}
		// One copy stream per GPU: with one engine per GPU, the engine's single channel
		// serializes that GPU's copies, so the model needs no separate stream queue.
		if o, used := owners[g]; used {
			return nil, fmt.Errorf("certus: GPU %d of node %d is used by %q and %q", g, at.Node.Node, o, e)
		}
	}
	// Slots are uniform (design section 3): refuse a deployment whose engines state
	// different slot sizes rather than mis-model the first-fit allocator.
	if pl.slotBytes != 0 && pl.slotBytes != layout.KeyBytes {
		return nil, fmt.Errorf("certus: engine %q states %d-byte keys, another engine %d; mixed slot sizes are not modelled", e, layout.KeyBytes, pl.slotBytes)
	}
	if pl.slotBytes == 0 {
		pl.slotBytes = layout.KeyBytes
		for _, s := range pl.stores {
			s.setSlotBytes(layout.KeyBytes)
		}
	}
	for _, g := range at.GPUs {
		owners[g] = e
	}
	pl.engines[e] = st
	st.addEngine(e, at, layout)
	return st, nil
}

// HostBytes is the host memory the stores on node hold (contract: Plugin.HostBytes): each
// socket's memory tier (--memory-tier-size), summed over the node's sockets. Certus's staging
// buffers and SPDK's own hugepages are not modelled, so they are not counted.
func (pl *plugin) HostBytes(node plan.Endpoint) int64 {
	var total int64
	for _, s := range pl.byNode[node] {
		if s != nil {
			total += s.sp.memBytes
		}
	}
	return total
}

// Stores returns every store, in site order then socket order.
func (pl *plugin) Stores() []kvstore.Store {
	out := make([]kvstore.Store, len(pl.stores))
	for i, s := range pl.stores {
		out[i] = s
	}
	return out
}

// NextWake is the earliest pending item of any store (contract: Plugin.NextWake). Each store's
// answer is its own earliest item, whatever now is.
func (pl *plugin) NextWake(_ Time) (Time, bool) {
	var best Time
	found := false
	for _, s := range pl.stores {
		if at, ok := s.nextWake(); ok && (!found || at < best) {
			best, found = at, true
		}
	}
	return best, found
}

// Wake runs every store's work due at now, in store order, and again while waking one store
// makes another due at this instant (a requester's fetch arms its responder's work), so the
// plugin's next wake is strictly after now.
func (pl *plugin) Wake(now Time) []kvstore.StoreActions {
	var out []kvstore.StoreActions
	for round := 0; ; round++ {
		woke := false
		for _, s := range pl.stores {
			if at, ok := s.nextWake(); ok && at <= now {
				woke = true
				out = append(out, kvstore.StoreActions{Store: s, Actions: s.Wake(now)})
			}
		}
		if !woke {
			return out
		}
		if round > len(pl.stores)+8 {
			panic(fmt.Sprintf("certus: stores keep arming work at %d in one another", now))
		}
	}
}

// metricsOf is a helper for tests and reports: the metrics of every store.
func (pl *plugin) metricsOf(now Time) []engine.Metrics {
	var out []engine.Metrics
	for _, s := range pl.stores {
		out = append(out, s.Metrics(now))
	}
	return out
}

// peerStore resolves a request's fetch source to the Certus instance serving it (_fetch_peer,
// manager.py:115-131): certus_fetch_from wins, else remote_kv_source.remote_host, the pod's
// address, which Certus resolves to that pod's instance (its transfer-endpoint annotation). The
// simulator's address book stands in for the Kubernetes lookup; nil when none resolves.
func (pl *plugin) peerStore(params map[string]any) *store {
	if pl.peer == nil || params == nil {
		return nil
	}
	addr, _ := params["certus_fetch_from"].(string)
	if addr == "" {
		src, _ := params["remote_kv_source"].(map[string]any)
		addr, _ = src["remote_host"].(string)
	}
	if addr == "" {
		return nil
	}
	ref, ok := pl.peer(addr)
	if !ok {
		return nil
	}
	return pl.engines[ref]
}

// nicSocket is the socket a node's NIC sits on.
func (pl *plugin) nicSocket(node plan.Endpoint) int {
	if o, ok := pl.opts.Nodes[node.Node]; ok {
		return o.NICSocket
	}
	return pl.opts.Host.NICSocket
}
