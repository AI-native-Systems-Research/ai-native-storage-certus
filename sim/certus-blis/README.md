# certus-blis: a Certus model for the BLIS simulator

A Go plugin that models Certus as an external KV store for BLIS, written against BLIS's store
contract (`contracts/engine/kvstore` in `blis-substrate`). This is **version 1** of
[`design/certus-blis-plugin.md`](../../design/certus-blis-plugin.md): the memory tier, the disk
tier, the replacement policy (the deployed LRU, and ports of `optimized` and `session-lists`), the
shm-queue channels and the `certus_*` counters of the deployed `full-transfer` profile. It is self-contained; the Rust workspace does not build it.

The plugin registers itself as `certus` for `CertusShmqOffloadingSpec` /
`certus_shmq_connector.spec`, so a vLLM configuration that selects the real connector selects
the model unchanged. Import the package for its `init`:

```go
import _ "github.com/AI-native-Systems-Research/ai-native-storage-certus/sim/certus-blis"
```

## Building

The store contract is not yet upstream. Until it is, building needs a Go workspace that puts
BLIS's contract branch beside this module, for example:

```
go 1.24
use (
	/path/to/blis-substrate   # the branch that adds contracts/engine/kvstore
	/path/to/sim/certus-blis
)
```

then `GOWORK=/path/to/that.work go test ./...`. `go.mod` requires the `blis-substrate` version
inference-sim pins; no `replace` or `go.work` is committed.

## Packages

- `certusblis` (module root): the plugin (`New`, `Registration`), one `store` per socket that
  runs a Certus instance, options (`Options`), defaults (`defaults.go`, every number with its
  source), metrics.
- `policy`: the replacement-policy interface, mirroring `IEvictionPolicy`, and ports of the three
  policy crates, chosen by the `policy` option:
  - `lru` (default, deployed): `components/eviction-policy-lru`, an index-linked list with node
    reuse, as the crate;
  - `optimized`: `components/eviction-policy-optimized`, the same list behind a count-min
    admission gate (4 × 1024 saturating 8-bit counters fed by track only; a new key goes in at
    the head, as the next victim, unless its estimate exceeds the head key's; the sketch halves
    whenever the track count reaches a multiple of 10 × the high-water mark of the list's
    length);
  - `session-lists`: `components/eviction-policy-session-lists`, one chain per session id with
    only leaves evictable, oldest stamp first. The model, like the server today, tracks every
    block in session 0, so each pool is one chain and eviction is newest-first; under that
    wiring DRAM eviction usually finds only an in-flight reservation and fails, so stores back
    off.

## Differential test against the Rust crates

`policy/difftest_test.go` holds each port to its crate. It generates seeded random op sequences
(create pool, track, touch, batch touch, remove, next to evict, candidates, length, clear pool;
mostly valid handles, with stale handles, invalid pools, re-tracked keys and skewed keys), runs
each through the Go port and through `policy/difftest/`, a small Rust binary over the real
crates, and requires the two to print the same result line for every op. Five seeds at 300,
3 000 and 30 000 ops per policy; the long ones halve the optimized sketch dozens of times. It
runs with the package's tests:

```
GOWORK=/path/to/that.work go test ./policy -run Differential -v
```

It builds the binary once with `cargo build --release --manifest-path
policy/difftest/Cargo.toml` (seconds when warm) and skips when `cargo` is not on `PATH`. The
binary is its own Cargo workspace, outside the root one; it reaches the crates through the
symlinks in `policy/difftest/linked/` (see its `Cargo.toml` for why). Its protocol is in
`policy/difftest/src/main.rs`.

## Options

YAML, decoded strictly (unknown fields are refused). See the `Options` doc comment for the full
shape. Minimal:

```yaml
host:
  nic_socket: 0
  sockets:
    - gpus: [0, 1]
      memory_tier_bytes: 8589934592
      drives: {count: 4, capacity_bytes: 3840000000000}
    - gpus: [2, 3]
      drives: {count: 4}
```

An engine attaches to the instance on its first GPU's socket; an engine on a socket with
`no_store: true`, or a GPU the layout does not place, is an error. Engines must share one
slot size (`KVLayout.KeyBytes`), and one GPU serves one engine.

## What v1 models, and how it maps onto the contract

| Certus | Model |
|---|---|
| connector `lookup` -> CHECK (resident only) | `Lookup`: DRAM or disk = Hit; refreshes the map pool; one round trip per key the lookup cache cannot answer |
| connector `touch` -> TOUCH_CHECK | `Touch`: refreshes map pool, then memory-tier pool; fills the 1000 us lookup cache |
| `prepare_store` CHECK + RESERVE | at the `BeginStore` call: resident or pending -> declined; two round trips |
| COPY_TO_STORE / COMMIT | requests on the engine's channel |
| `prepare_load` PIN, worker LOOKUP | two requests on the engine's channel |
| `complete_load` UNPIN | at the load's `CompleteJob` |
| write-through | one FIFO per drive, QD 1, device phase only |
| disk evictor, extent checkpoint | periodic from t = 0, armed only while there is work |

Every request costs one control round trip (`timing.control_rtt_us`, an **uncalibrated**
placeholder). An engine has one request in flight; an instance serves at most `channels` at
once; others wait FIFO.

**Scheduler cost.** `Lookup` and `BeginStore` return the time they hold the engine's scheduler:
their synchronous round trips plus the wait for the engine's channel (and, if the engine has
nothing in flight, for an instance worker slot). The scheduler's requests go next on the
channel, ahead of queued worker requests. The wait uses each in-flight request's expected
reply: exact for round trips and device phases, a lower bound for a flow (its `AloneTime`;
the arbiter may stretch it), and unknown (not charged) for a RESERVE parked in backpressure.
Calls at one instant (one schedule) chain, each charged from where the previous one ended; a
call at a later instant starts from that instant, because the engine's clock, not the sum of
the costs it was charged, says when its scheduler is free.

## Known gaps and simplifications (v1)

- **Backpressure does not block the scheduler (v2: a blocked scheduler).** Certus's
  `prepare_store` holds the scheduler while RESERVE backpressures, up to the 5 s batch deadline,
  which is not known at the call. The model charges the CHECK and RESERVE round trips, accepts
  the keys the CHECK passed, and parks the RESERVE; a key refused then (already resident, or
  dropped at the deadline) completes without moving and gets no Stored event.
- The lookup cache's commit groups (one CHECK for a committed group) are not modelled; each
  uncached key costs its own round trip. TOUCH_CHECK is not charged (the contract's `Touch`
  has no cost) and does not hold the channel. A lookup's answer reflects the state at the call,
  not at the moment its CHECK would reach the server.
- A store whose every key is declined returns no job and no `CompleteJob`.
- Reads and writes on one drive do not interfere; reads queue per drive, writes queue per drive.
- The memory-tier allocator is counted in uniform slots (no fragmentation); extents are
  counted in whole slabs per region, frees deferred to the next checkpoint.
- The 30 s reaper of stale reservations, the ABORT and UNPIN round trips, and drive read
  failures are not modelled.
- Remote transfer (FETCH), `remote_kv_source`, the `fetch_*` series and cross-socket costs are
  v2.
- Every block is tracked in session 0 (`BlockSemantics{}`), as the server's wiring does today;
  real session ids for `session-lists` are not plumbed.
