package certusblis

import (
	"strings"
	"testing"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
)

// The manifest passes the contract's form check, names the modelled build, and records a value
// the deployment set with the provenance its options state, or as a placeholder.
func TestManifest(t *testing.T) {
	opts := `
host:
  nic_socket: 0
  sockets:
    - gpus: [0, 1]
      memory_tier_bytes: 1073741824
drives:
  read_bytes_per_second: 5.97e9
  write_bytes_per_second: 3.57e9
provenance:
  drives.read_bytes_per_second: {provenance: measured, source: "SPDK perf, 128 KiB reads, per socket"}
`
	pl, err := New(kvstore.Config{Options: []byte(opts), Sites: []kvstore.Site{site(0, 2, 24e9)}, Seed: 1})
	if err != nil {
		t.Fatal(err)
	}
	m := pl.Manifest()
	if err := m.Validate(); err != nil {
		t.Fatal(err)
	}
	if m.Store.Commit != modelledCommit || m.Module != modulePath {
		t.Errorf("store %+v module %q", m.Store, m.Module)
	}
	byName := map[string]kvstore.Parameter{}
	for _, p := range m.Params {
		byName[p.Name] = p
	}
	if p := byName["drives.read_bytes_per_second"]; p.Provenance != kvstore.Measured || p.Value != "5.97e+09" || !strings.Contains(p.Source, "SPDK perf") {
		t.Errorf("a set value with stated provenance: %+v", p)
	}
	if p := byName["drives.write_bytes_per_second"]; p.Provenance != kvstore.Placeholder || !strings.Contains(p.Source, "not stated") {
		t.Errorf("a set value without stated provenance: %+v", p)
	}
	if p := byName["timing.load.per_key_us"]; p.Provenance != kvstore.Measured || !strings.Contains(p.Source, "SR665") {
		t.Errorf("a measured default: %+v", p)
	}
	kinds := map[kvstore.SurfaceKind]bool{}
	for _, s := range m.Surface {
		kinds[s.Kind] = true
	}
	for _, k := range []kvstore.SurfaceKind{kvstore.EvictionPolicy, kvstore.StorageBackend, kvstore.PlacementStrategy, kvstore.ReplicationMode} {
		if !kinds[k] {
			t.Errorf("no surface item of kind %s", k)
		}
	}
}
