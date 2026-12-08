package certusblis

import (
	"fmt"
	"runtime/debug"
	"sort"
	"strconv"

	"github.com/inference-sim/inference-sim/substrate/contracts/engine/kvstore"
)

// The Certus build this plugin models: the server image the A30 validation ran
// (certus:fc2a2b80).
const (
	modelledRelease = "fc2a2b80"
	modelledCommit  = "fc2a2b80d10fc0b58d576919b4a09af80cbec2d1"
	modulePath      = "github.com/AI-native-Systems-Research/ai-native-storage-certus/sim/certus-blis"
)

// measuredOn is the hardware the measured defaults come from, described rather than named.
const measuredOn = "Lenovo ThinkSystem SR665 (2x AMD EPYC 7343, 512 GB), 2x NVIDIA A30 PCIe, " +
	"NVIDIA BlueField-3 (ConnectX-7) NIC, 8x Intel D7-P5620 3.2 TB NVMe under SPDK's userspace NVMe driver"

// Manifest states the plugin, the Certus build it models, the Certus surface with X9 statuses,
// the server's configuration fields with VLM-3 classes (values copied from the server's code or
// deployed configuration are fields, with the value and its location as evidence), and every
// parameter the model uses with its provenance (contract: kvstore.Manifest).
func (pl *plugin) Manifest() kvstore.Manifest {
	version, commit := buildOf(modulePath)
	return kvstore.Manifest{
		Module: modulePath, Version: version, Commit: commit,
		Store:   kvstore.StoreRelease{Name: "certus", Release: modelledRelease, Commit: modelledCommit},
		Surface: surface(),
		Fields:  pl.fields(),
		Params:  pl.paramList(),
	}
}

// buildOf is the module's version and VCS revision as the binary records them: a dependency's
// version, or the main module's revision; "devel" and "unknown" in a workspace build.
func buildOf(path string) (version, commit string) {
	version, commit = "devel", "unknown"
	info, ok := debug.ReadBuildInfo()
	if !ok {
		return
	}
	for _, d := range info.Deps {
		if d.Path == path && d.Version != "" && d.Version != "(devel)" {
			return d.Version, d.Version
		}
	}
	if info.Main.Path == path {
		for _, s := range info.Settings {
			if s.Key == "vcs.revision" {
				commit = s.Value
			}
		}
	}
	return
}

func surface() []kvstore.SurfaceItem {
	m := func(k kvstore.SurfaceKind, name string, st kvstore.SurfaceStatus, ev string) kvstore.SurfaceItem {
		return kvstore.SurfaceItem{Kind: k, Name: name, Status: st, Evidence: ev}
	}
	return []kvstore.SurfaceItem{
		m(kvstore.EvictionPolicy, "lru", kvstore.Modelled, "policy package, differential test against the Rust eviction-policy crate (policy/difftest)"),
		m(kvstore.EvictionPolicy, "optimized", kvstore.Modelled, "policy package, differential test against the Rust crate (policy/difftest)"),
		m(kvstore.EvictionPolicy, "session-lists", kvstore.Modelled, "policy package, differential test against the Rust crate (policy/difftest)"),
		m(kvstore.StorageBackend, "dram memory tier", kvstore.Modelled, "store.go: slots in whole 4 KiB units, write-through to the drives"),
		m(kvstore.StorageBackend, "nvme extents (SPDK)", kvstore.Modelled, "disk.go: extent layout, the cold-read path by job size, drive read/write budget"),
		m(kvstore.StorageBackend, "gpu-direct p2p read", kvstore.OutOfScope, "not a backend the validated deployment selects (out of scope: not deployed)"),
		m(kvstore.PlacementStrategy, "one instance per NUMA domain", kvstore.Modelled, "options.go hostFor: one store per socket that runs an instance, engines by GPU socket"),
		m(kvstore.ReplicationMode, "none", kvstore.Modelled, "Certus keeps one copy per instance; peer fetch moves blocks, it does not replicate them"),
	}
}

// fields are the server's configuration flags, the connector's environment variables and the
// server's constants the model takes, with the value the model uses and where it comes from.
func (pl *plugin) fields() []kvstore.ConfigField {
	p := pl.p
	mod := func(name, ev string) kvstore.ConfigField {
		return kvstore.ConfigField{Name: name, Class: kvstore.FieldModelled, Evidence: ev}
	}
	inert := func(name, ev string) kvstore.ConfigField {
		return kvstore.ConfigField{Name: name, Class: kvstore.FieldProvenInert, Evidence: ev}
	}
	var out []kvstore.ConfigField
	// Per-socket flags: one field each, with the values the run's sites use.
	chans, mems := map[int]bool{}, map[int64]bool{}
	for _, socks := range pl.layouts {
		for _, sp := range socks {
			if sp.store {
				chans[sp.channels] = true
				mems[sp.memBytes] = true
			}
		}
	}
	out = append(out,
		mod("--channels", fmt.Sprintf("%v per instance (default %d as the arms' manifests set it; the binary's own default is 8, apps/certus-server-yaml/src/main.rs:149)", keysInt(chans), DefaultChannels)),
		mod("--memory-tier-size", fmt.Sprintf("%v bytes per instance (default 8 GiB, the arms' manifest certus-server-numa-fc2a2b80-8G.yaml:192)", keysInt64(mems))),
		mod("--device-pci", "the drive count per instance (default 4, the arms' layout)"),
		mod("--store-backpressure-ms", fmt.Sprintf("%d ms (main.rs:194; one budget per RESERVE batch, shmq-dispatcher translate.rs:880)", int64(p.backpressure)/1000)),
		mod("--max-eviction-attempts", fmt.Sprintf("%d (main.rs:188)", p.maxEvictAtt)),
		mod("--memory-tier-eviction-threshold", fmt.Sprintf("%g (0 turns the background evictor off; the dispatcher's defaults for the rest, interfaces/src/idispatcher.rs:121-124)", p.demoter.threshold)),
		mod("CERTUS_LOOKUP_CACHE_TTL_US", fmt.Sprintf("%d us (connector manager.py:49)", int64(p.lookupTTL))),
		mod("CERTUS_FETCH_BUDGET_MS", fmt.Sprintf("%d ms (manager.py:63-75)", int64(p.fetch.budget)/1000)),
		mod("CERTUS_FETCH_BUDGET_US_PER_BLOCK", fmt.Sprintf("%g us (manager.py:78-95)", p.fetch.budgetPerKey)),
		mod("CERTUS_EVENT_MEDIUM", fmt.Sprintf("%s (unset reports STORAGE, connector compat.py:433)", p.eventTier)),
		mod("constant: reserve retry sleep", fmt.Sprintf("%d ms (dispatcher lib.rs:3948)", int64(p.bpPoll)/1000)),
		mod("constant: DRAM eviction scan", fmt.Sprintf("step %d, at most %d (dispatcher lib.rs:463-467)", EvictScanStep, EvictScanMax)),
		mod("constant: disk evictor", fmt.Sprintf("every %d s above %g of capacity down to %g, %d per batch (interfaces/src/idispatcher.rs:110-113)",
			int64(p.evictInterval)/1_000_000, p.evictThresh, p.evictLow, p.evictBatch)),
		mod("constant: extent checkpoint", fmt.Sprintf("every %d s (extent-manager/src/lib.rs:109); %d regions, %d B sectors, slabs up to %d B (iextent_manager.rs:87)",
			int64(p.checkpoint)/1_000_000, ExtentRegionCount, ExtentSectorBytes, ExtentMaxSlabBytes)),
		mod("constant: cold-read scatter-gather", fmt.Sprintf("%d B chunks, queue depth %d (dispatcher lib.rs:2788, 2869)", DefaultReadChunkBytes, DefaultReadQueueDepth)),
		mod("constant: fetch pacing", fmt.Sprintf("window %d B, %d B in flight, %d keys per FETCH (fetch.rs:47-55); %d entries per message, %d message credits, %d send credits, %d readers, bounce %d B (certus-transfer-endpoint message.rs:26-42, imemory_tier.rs:53-58); fetched mark %d s (fetch.rs:417-441)",
			p.fetch.window, p.fetch.inflight, p.fetch.maxKeys, p.fetch.msgEntries, p.fetch.msgCredits, p.fetch.sendCredits, p.fetch.readers, p.fetch.bounce, int64(p.fetch.markTTL)/1_000_000)),
		mod("constant: connector commit groups", fmt.Sprintf("%d keys a group, %d recorded (manager.py:206-207)", CommitGroupMax, CommitGroupKeysMax)),
		inert("--metrics-port", "names where metrics are served; no simulated decision reads it (the model's series are reported directly)"),
		inert("--shm-path", "names the shared-memory mailbox; the simulator connects engines to stores directly"),
		inert("--format", "the model starts every run from empty tiers, which is what --format gives"),
	)
	return out
}

// paramList is every timing value the model uses that is not one of the server's own settings:
// rates, latencies and per-key costs. A default carries the provenance defaults.go states; a
// value the deployment set carries its stated provenance (Options.Provenance), or is a
// placeholder.
func (pl *plugin) paramList() []kvstore.Parameter {
	p := pl.p
	var out []kvstore.Parameter
	add := func(path, unit string, v, def float64, defProv kvstore.Provenance, defSrc string) {
		prov, src := defProv, defSrc
		if n, ok := pl.opts.Provenance[path]; ok {
			prov, src = kvstore.Provenance(n.Provenance), n.Source
		} else if v != def {
			prov, src = kvstore.Placeholder, "set by the deployment; provenance not stated"
		}
		out = append(out, kvstore.Parameter{Name: path, Value: strconv.FormatFloat(v, 'g', -1, 64), Unit: unit, Provenance: prov, Source: src})
	}
	mSrc := func(what string) string { return measuredOn + "; " + what }
	add("timing.load.per_key_us", "us", p.load.perKey, DefaultLoadPerKeyUs, kvstore.Measured, mSrc("local fetch per key (design section 7)"))
	add("timing.load.per_piece_us", "us", p.load.perPiece, DefaultPerPieceUs, kvstore.Fitted, "derived from the A30 copy profile: 36 x 64 KiB pieces at ~11 GB/s against ~22 GB/s contiguous (defaults.go)")
	add("timing.load.pieces_per_key", "pieces", float64(p.load.pieces), DefaultPiecesPerKey, kvstore.Placeholder, "a contiguous slot, the layout CertusConnector writes; another engine layout sets its own count (defaults.go)")
	add("timing.store.per_key_us", "us", p.store.perKey, DefaultStorePerKeyUs, kvstore.Placeholder, "the load figure reused until the store direction is profiled (defaults.go)")
	add("timing.control_rtt_us", "us", p.controlRTT, DefaultControlRTTUs, kvstore.Placeholder, "one shm-queue round trip, not measured (defaults.go)")
	add("timing.fetch.per_key_us", "us", p.fetch.perKey, DefaultFetchPerKeyUs, kvstore.Measured, mSrc("responder per key (design section 7)"))
	add("timing.fetch.one_way_us", "us", p.fetch.oneWay, DefaultFetchOneWayUs, kvstore.Placeholder, "one message's one-way latency, not measured (defaults.go)")
	add("timing.fetch.far_socket_us", "us", p.fetch.farSock, DefaultFetchFarSocketUs, kvstore.Measured, mSrc("226 against 100 us per fetch, far socket from the NIC (design section 7)"))
	add("timing.fetch.qp_bytes_per_second", "bytes/s", p.fetch.qpBps, DefaultFetchQPBps, kvstore.Measured, mSrc("one RDMA queue pair carried 14.85 GB/s at 4 MiB; Certus reached 84% of it"))
	// Drives: once per distinct per-socket value across the run's sites.
	type dv struct {
		path, unit string
		v          float64
	}
	seen := map[string]bool{}
	var drives []dv
	for _, socks := range pl.layouts {
		for _, sp := range socks {
			if !sp.store {
				continue
			}
			for _, d := range []dv{
				{"drives.read_bytes_per_second", "bytes/s", sp.drive.readBps},
				{"drives.write_bytes_per_second", "bytes/s", sp.drive.writeBps},
				{"drives.read_op_latency_us", "us", sp.drive.readLat},
				{"drives.write_op_latency_us", "us", sp.drive.writeLat},
				{"drives.capacity_bytes", "bytes", float64(sp.drive.capacity)},
				{"drives.max_transfer_bytes", "bytes", float64(sp.drive.maxTransfer)},
			} {
				k := d.path + "=" + strconv.FormatFloat(d.v, 'g', -1, 64)
				if !seen[k] {
					seen[k] = true
					drives = append(drives, d)
				}
			}
		}
	}
	sort.SliceStable(drives, func(i, j int) bool { return drives[i].path < drives[j].path })
	defaults := map[string]float64{
		"drives.read_bytes_per_second": DefaultDriveReadBytesPerS, "drives.write_bytes_per_second": DefaultDriveWriteBytesPerS,
		"drives.read_op_latency_us": DefaultDriveReadOpLatencyUs, "drives.write_op_latency_us": DefaultDriveWriteOpLatUs,
		"drives.capacity_bytes": float64(DefaultDriveCapacityBytes), "drives.max_transfer_bytes": float64(DefaultDriveMaxTransfer),
	}
	for _, d := range drives {
		add(d.path, d.unit, d.v, defaults[d.path], kvstore.Placeholder, "not measured per drive (defaults.go: UNCALIBRATED)")
	}
	return out
}

func keysInt(m map[int]bool) []int {
	var out []int
	for k := range m {
		out = append(out, k)
	}
	sort.Ints(out)
	return out
}

func keysInt64(m map[int64]bool) []int64 {
	var out []int64
	for k := range m {
		out = append(out, k)
	}
	sort.Slice(out, func(i, j int) bool { return out[i] < out[j] })
	return out
}
