# certus-connector-bench

Benchmarks for the Python connector classes (`certus-shmq-connector`) that vLLM uses to talk to certus-server. Unlike `certus-fio` (which calls `Ring.populate`/`Ring.lookup` directly), these exercise the full connector code path: BLAKE2b key hashing, TP key namespacing, per-block region construction, `ThreadPoolExecutor` dispatch, and the lookup cache.

Requires a running `certus-server` with shared memory at `/dev/shm/certus-shmq`.

## Quick start

Start the server (the benchmark never starts or stops it), then run a mode. From the repo root:

```bash
# 1. the server: the settings the benchmark's defaults assume (8 GiB memory tier, evict at 0.8)
sudo target/release/certus-server \
    --drive-count 4 --channels 32 \
    --memory-tier-size 8G --memory-tier-eviction-threshold 0.8 \
    --format

# 2. the benchmark, in another shell, each with no shape flags:
export PYTHONPATH=certus-shmq-connector:apps/python:benchmarks/certus-connector-bench
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py                     # store, warm, cold, mixed eviction
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py --mode contention   # loads + stores in flight together
```

With no shape flags the default mode's store, warm and cold passes and the contention mode run
64-block jobs, 4 in flight, 32 pieces per 2 MiB block, which is vLLM 0.30's default for
Llama-3-8B (see "In-flight passes"). Nothing else is needed on the command line:

- **`--num-blocks` (the working set) is optional.** The default and contention modes derive it
  from the tier: 90% of what it holds before evicting, at most 4,000 (2,948 on the default 8 GiB).
- **`--tier-gib` is optional and defaults to 8.** To use another tier size, change only the size:
  start the server with `--memory-tier-size NG` and pass `--tier-gib N`; the working set, the
  cold tier fill and the mixed-eviction fill follow from it (no `--num-blocks` needed). The
  benchmark cannot read the tier size from the server, so a wrong value is not detected; every
  run prints `Tier assumed: ...` first (see "Memory tier size").
- `--channels` must exceed the jobs in flight (the modes tell you the number they need; 16 is enough
  for the defaults).

```bash
# a server with a 32 GiB tier
sudo target/release/certus-server --drive-count 4 --channels 32 \
    --memory-tier-size 32G --memory-tier-eviction-threshold 0.8 --format
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py --tier-gib 32
```


How the memory tier size sets `--num-blocks`, and what happens when it is set higher than the tier holds (`--no-warm`, `--allow-warm-overflow`), is summarised for all four benches in [connector-sweep: Memory tier size and `--num-blocks`](../connector-sweep/README.md#memory-tier-size-and---num-blocks).

## Prerequisites

The benchmark does **not** start or stop the server. You must start it before running any benchmark:

```bash
sudo target/release/certus-server \
    --drive-count 4 \
    --channels 32 \
    --memory-tier-size 8G \
    --memory-tier-eviction-threshold 0.8 \
    --format
```

The tier size and eviction threshold above are what the default and contention modes assume (`--tier-gib 8`,
`--eviction-threshold 0.8`); if you change them, pass the same values to the benchmark.

Server parameters (not controlled by the benchmark):

| Parameter | Default | Description |
|---|---|---|
| `--drive-count` | (required) | Number of NVMe drives (or simulated drives) |
| `--channels` | 8 | Mailbox channels = max concurrent requests. Use 16+ for the in-flight passes and contention |
| `--memory-tier-size` | (required) | DRAM cache size (e.g. `4G`) |
| `--memory-tier-eviction-threshold` | 0.0 | Start evicting when tier is this fraction full (0.7 = 70%) |
| `--shm-path` | `/dev/shm/certus-shmq` | Shared memory path |
| `--max-eviction-attempts` | 2048 | Per-reserve eviction retry limit |
| `--store-backpressure-ms` | 5000 | Max wait for reserve under pressure |
| `--format` | — | Wipe drives on startup |

To sweep drive counts, restart the server between runs and use `--tag` in the benchmark to label each:

```bash
for drives in 1 2 4; do
    sudo target/release/certus-server --drive-count $drives --channels 16 \
        --memory-tier-size 4G --memory-tier-eviction-threshold 0.7 --format &
    sleep 3
    python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
        --mode all --min-duration 5 --csv bench-results/drive_sweep.csv \
        --tag "${drives}-drive"
    sudo kill %1; wait
done
```

## Scripts

### bench_connector_lifecycle.py

End-to-end lifecycle benchmark with multiple modes. Without `--mode`, runs the default mode (store, warm load, cold load, mixed eviction). Each mode targets a different optimization surface.

**Call order.** Wherever a mode both looks up and touches the same keys (warm/cold load, the load side of mixed eviction, prefix-miss, the contention loads, scheduler-step, pattern loads), it calls `lookup` first and `touch` after, as vLLM's offloading scheduler does since vLLM 0.21 (vLLM PR #41228; still so in 0.30). `--lookup-order touch-first` restores the vLLM ≤ 0.20 order, where `touch` came first and the connector could answer that request's lookups from the touch reply; with the default batch sizes it reproduces the numbers this benchmark gave before the option existed (a lookup more than `CERTUS_LOOKUP_CACHE_TTL_US` after its touch is a Check even in this order, so very large batches can differ). With the default order a request's lookups can only be answered from an earlier request's touch reply (within the connector's `CERTUS_LOOKUP_CACHE_TTL_US`, default 1000 µs); all other lookups are one Check round trip each. A lookup that misses the cache also Checks the keys committed with it (in one `complete_store` through the same manager) in that one round trip, and the answers serve the following lookups under the same TTL. Store-only paths touch before `prepare_store`, as before.

#### Default mode (no `--mode` or `--mode default`)

Four passes, in this order. Store and warm load run `--inflight` jobs of `--job-blocks`
outstanding through vLLM 0.30's step loop (see "In-flight passes"); the cold pass is the
committed cold pass (below), with the same `--job-blocks` and `--inflight`; `--step-us` is the
poll interval of all three.

1. **Store** (`Store Lifecycle (...)`): prepare_store → touch, submit next tick, reaped →
   complete_store. Each pass's write-through drain and key removal (`reset`) are outside the
   timing; `Sustained incl. SSD write-through drain` includes them.
2. **Warm Load** (`Warm Load Lifecycle (...)`): the working set is stored, written through and
   stays resident; lookup → touch → prepare_load → submit_load, reaped → complete_load, jobs in
   a shuffled order per pass.
3. **Cold Load** (`Cold Load Lifecycle (...)`): same path, SSD→DRAM→GPU. Before every pass the
   tier is flushed and emptied (untimed); jobs of `--job-blocks` in key order. With the default
   cold shape and `--inflight 1` it is the plain sequential cold pass (one job, sleep-polled
   every `--step-us`, phase `demote`); otherwise the shaped cold pass keeps up to `--inflight`
   jobs outstanding (submitted until the slots are full, then one `get_finished()` poll per
   `--step-us`). This is not the step loop: it is the cold pass as committed before the step-loop
   refactor, kept so the cold numbers stay comparable. It has no `--verify`. The cold-load shape
   flags below change it.
4. **Mixed Eviction**: interleaved store + load of `--bs` batches under memory-tier pressure,
   one job at a time, with `take_events` drain (`--no-eviction` skips it).

`--no-warm` and `--no-cold` skip passes 2 and 3. With `--no-warm` the working set may be larger
than the tier (the warm pass needs it resident; a store-only run does not): the stores then wait
for the write-through, which is what the workbench's sustained-store guards measure
(`--no-warm --no-cold --no-eviction --num-blocks 5500`).

`--job-blocks 16 --inflight 1` runs the first three one 16-block job at a time, which is what
this mode did before it ran in flight. Measured in one server session against the committed
modes (2026-11-05, 3 runs each, alternating): warm 14.35 vs 14.16 GB/s (warm-inflight 16 x 1)
and 14.78 (old sequential pass), store 8.74 vs 8.97 and 9.13, cold 9.55 vs 9.48; at the
defaults (64 x 4) warm 23.29 vs 23.29, store 14.54 vs 14.62, cold 24.07 vs 24.13. All within
run-to-run spread (up to 12 % at 16 x 1).

```bash
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --shm-path /dev/shm/certus-shmq

# Longer run, larger eviction working set
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --min-duration 30 --working-set 2048
```

#### Prefix-miss mode (`--mode prefix-miss`)

Measures the cost curve of vLLM's `_maximal_prefix_lookup` at varying hit ratios. Pre-stores a fraction of keys, then runs a per-key sequential lookup breaking at the first miss, followed by a touch of the batch (touch first with `--lookup-order touch-first`).

```bash
# 75% prefix hit ratio (default)
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --mode prefix-miss --hit-ratio 0.75

# Compare: all-miss vs all-hit
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --mode prefix-miss --hit-ratio 0.0
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --mode prefix-miss --hit-ratio 1.0
```

Reports the latency of lookups answering hit and miss separately (`lookup_hit`, `lookup_miss`), plus average prefix length before the first miss.

#### Contention mode (`--mode contention`)

Loads and stores in flight together on one worker, as in serving: `--inflight` load jobs of
`--job-blocks` over the resident working set (default 64 × 4) and `--store-inflight` store jobs of
`--store-job-blocks` fresh keys (default 32 × 1), through the same step loop. Nothing is excluded:
the stores' write-through and any eviction it forces run inside the window, as do `take_events`
drains. Load keys evicted by then miss (`Blocks not loaded`); refused reservations are `Store drops`.
Reveals server-side contention (reserve vs pin, copy_to_store vs lookup, write-through vs promote).

```bash
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py --mode contention --min-duration 10
```

Reports `Contention: Store Thread (...)` and `Contention: Load Thread (...)` (the names are kept
from the earlier two-thread mode; both now run on the one step loop), and `Contention: Load Alone
(...)`: before the window the same loads run alone for 3 s (`CONTENTION_ALONE_SECONDS`) on the
same manager, worker and working set, so the only difference is the concurrent store. Load Alone
is printed only; the YAML, CSV and `--output` carry Store Thread and Load Thread, as before.
`Load service throughput` prints both. The two-thread mode, one 16-block batch at a time with a
second manager and worker, is gone; its numbers are not comparable with these.

`--store-interval-ms M` paces the stores: at most one store job starts every M ms (for a workload's per-session append rate times its sessions), instead of as fast as the store slots allow, which saturates the link and is a stress test.

#### Scheduler-step mode (`--mode scheduler-step`)

Simulates continuous-batching scheduler steps, driven as vLLM 0.30's offloading connector is (`offloading/scheduler.py`, `worker.py`), on the same step loop as the in-flight passes:

- Each step admits up to `--requests-per-step` new requests. Each request does a maximal-prefix lookup (per-key `lookup`, stopping at the first miss) and then a `touch` of all its keys (touch first with `--lookup-order touch-first`).
- A request's prefix hits are **one load job of its own** (vLLM: one job per request), submitted that step without waiting. At most `--inflight` load jobs are outstanding (default 4); a request that would need another one waits for a later step, lookup and all, as vLLM re-runs a delayed request's lookup.
- Hit keys another outstanding job is already loading are not loaded twice: the request waits for that job (vLLM delays a request whose hit chunks are being loaded, then finds them in its GPU prefix cache).
- Once a request's loads are reaped it computes its suffix: its store is prepared that step (`prepare_store`, then `touch`) and submitted at the start of the next, as vLLM defers stores past the step's sampling.
- Finished jobs are reaped by one non-blocking `get_finished()` per tick, then the loop sleeps to the next `--step-us` boundary (default 100 µs). Nothing waits for a particular job.
- With `--prefix-sharing shared` (default), sessions share one prefix pool and diverge at geometric points (mean = half a request), so short prefixes miss more, as with production prefix caching. With `--prefix-sharing private`, each session gets its own prefix blocks of the same lengths, so no prefix block is shared between sessions. All sessions' prefix blocks are stored up front (about `num_sessions` × the mean prefix length), which can exceed the memory tier and leave some of them on SSD. Keys are never removed between steps, so the cache fills and evicts naturally.

Until 2026-11-06 this mode merged each step's loads into one job and waited for it inside the step (one job in flight, transfer and host work in series), and `--inflight` had no effect. Its numbers from before then are not comparable with the current ones.

```bash
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --mode scheduler-step --requests-per-step 8 --num-sessions 32

# Heavier load
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --mode scheduler-step --requests-per-step 16 --num-sessions 64 \
    --min-duration 30

# vLLM <= 0.20 call order, and no prefix shared between requests
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --mode scheduler-step --lookup-order touch-first
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --mode scheduler-step --prefix-sharing private
```

Reports throughput (blocks loaded plus stored, over the timed window), steps/s and requests/s, prefix hit and suffix store counts, per-call phases (lookup, touch, prepare_load, submit_load, prepare_store, store_touch, submit_store, complete_load, complete_store, take_events; `step` = one tick's scheduling work; `reap_call` = the one `get_finished()` per tick) and each job's submit-to-reap time (`load_job`, `store_job`), with jobs outstanding and concurrency per direction.

#### Serving mode (`--mode serving`)

A trace served by a model of vLLM 0.30's V1 scheduler, with Certus real: every lookup, touch,
load, store and `get_finished()` goes to the connector at the step vLLM would make it, and only
vLLM's scheduling and the model's GPU compute are modelled. The result is time to first token
(TTFT) as serving sees it: most of it is waiting in vLLM's queue for room in the GPU KV pool,
which the tier's load speed and the order loads finish in decide. Code: `serving_sched.py`
(scheduler, KV pool, engine loop), `serving_trace.py` (traces, keys, load generation),
`serving_calibrate.py` (fit and validation against a real run). Not in `--mode all`.

- **The scheduler** (vLLM 0.30.0 `v1/core/sched/scheduler.py` with the certus fix of PR #600,
  `benchmarks/kv-offload-replay/vllm-fix-kvload-hol/`; `--stock-scheduler` drops the fix).
  Each step: running requests first, then waiting ones first come first served, within
  `--max-num-batched-tokens` (8192), `--max-num-seqs` (128) and the free blocks of the GPU KV
  pool (`--gpu-kv-tokens`, 359,952: the real run's A100-40GB pool, in 64-token blocks). A new
  request's prompt must fit the pool whole; the first request that does not fit stops the
  loop (head of line). A running request that needs a block preempts the last running one.
- **GPU prefix cache.** A finished request's blocks stay cached (LRU, evicted by allocation):
  a later turn of the conversation hits its prefix locally, capped at `num_tokens - 1` in
  vLLM's 16-token blocks. Only the rest is looked up in Certus (to the first miss; every key
  of the request is touched). Hits become one load job per request: the request allocates its
  blocks (an async load must fit the free blocks minus what in-flight prefills still need),
  waits as `WAITING_FOR_REMOTE_KVS` until the step's one `get_finished()` reaps the job, and
  is scheduled for the rest in the next step. A request whose hits another request is loading
  waits for that load and then hits the GPU cache.
- **Compute.** Chunked prefill under the token budget; with `--output-tokens` above 1, one
  decode token per running request per step. A step's GPU time is
  `--step-fixed-ms + --step-us-per-token × N + --step-ns-per-token-ctx × A`, N the tokens
  computed and A the attention pairs (n × (s + n/2) per request of n tokens from position s),
  slept through while the connector's threads move data; the step's host work (the real
  connector calls) adds to it (`--step-model-includes-host`: the model's time includes it, and
  only the rest is slept). Defaults: the fit below. An idle step (only loads in flight)
  polls every 1 ms, as vLLM's engine core does.
- **Stores.** Each step stores, per scheduled request, the full blocks it computes
  (prepare_store and touch in the step, submitted at the start of the next); blocks loaded
  from the tier are not stored again, a request without an external hit offers its whole
  prefix (the tier skips what it holds). A finished request's blocks are freed at once; a
  block reused while a store still reads it, and a preempted request's stores, are waited
  for first (vLLM's fences and flush). A store the tier cannot allocate is retried.
- **Requests** come from `--trace`: the nested CC-weka JSONL (one conversation per line, the
  default format; `semianalysisai/cc-traces-weka-062126`) or a flat mooncake JSONL. Block i of
  a request is keyed by a chained hash of its conversation and hash ids 0..i, so later turns
  share earlier turns' blocks and conversations share nothing.
- **Load.** `--streams N` requests in flight (a closed loop). With a nested trace,
  `--replay aiperf` (the default) sends what aiperf 0.12 sent in the real run
  (`aiperf --custom-dataset-type weka_trace --no-fixed-schedule --concurrency 391
  --prefill-concurrency N`, reconstructed from its per-request records):
  - conversations in file order, each cut at its first request over 261,632 prompt tokens
    (393 → 391);
  - each split into chains as aiperf's "flattened-agent detection" does: the main line, its
    forks and one-off requests, and per subagent group a chain of its own (5,634 chains);
  - within a chain, turn k is sent `max(0, t_k − t_{k−1} − api_time_{k−1})` after turn k−1
    ends (the recorded idle gap, uncapped); a child chain's first turn as soon as its parent's
    request before it ends; a main turn after a subagent group as soon as the group ends;
  - N slots, taken at the send and given back at the first token: a free slot goes to the
    waiting child turn ready first, then the waiting main turn ready first, then the next
    conversation's first turn (so only 46–94 of the 391 start in an hour). TTFT is from the
    send, as aiperf measured it (the wait for a slot is not in it).
  `--replay simple` (and every flat trace): N clients, each sending one conversation's turns
  in order, `--gap none|think|idle` (`--gap-cap-s`) after the previous turn. `--arrival-rate R`:
  Poisson arrivals (open loop) over `--streams` conversations at a time; `--trace-times`: the
  trace's own timestamps (`--trace-speed`). Every request reaches the scheduler
  `--pre-engine-ms` after it is sent (the API server's tokenizing and templating of a long
  prompt; calibrated below).
- **Reported** (stdout and `--output`; YAML `counts`, CSV `count_*` columns): `requests_per_s`
  (requests completed in the window), `ttft_p50_ms`/`p90`/`p99` (nearest rank)/`mean`; per
  request mean `pre_engine` (send to the scheduler), `queue` (to first scheduled after any
  load: vLLM's queue time), `load` (submit to reaped), `load_reap_lag` (reaped − submit −
  the job's transfer time: rounding to the step boundary), `promote_wait` (reaped to
  scheduled), `prefill` (scheduled to first token: vLLM's prefill time); `ext_hit_pct`,
  `local_hit_pct`, `computed_pct` of prompt tokens; `kv_usage_mean`; `load_gbs`, `store_gbs`;
  `steps`, `busy_steps`, `step_mean_ms` (= `step_gpu_mean_ms` + `step_host_mean_ms`),
  `gpu_busy`, `preemptions`, `store_flushes`. The request row's phases hold the per-request
  samples; the jobs row the connector's per-call timings.
- **Cohorts.** Rates (requests/s, GB/s, KV usage, GPU busy, steps) count what happened inside
  the window (`--serve-warmup-s` (default 0) to `+ --min-duration`, steps clipped at its
  edges; KV usage holds between steps); latencies and token shares follow the requests sent
  in the window to completion. Nothing is sent after the window; the run then drains for at
  most `--drain-timeout-s` (120, aiperf's grace period): what is not complete by then is
  cancelled and not measured (`cancelled`), as aiperf recorded nothing for it. Below 200
  measured requests the mode prints a note (p99 is then about the maximum).
- **The server and GPU.** The tier must be configured like the run being reproduced (the
  CC-weka run: 64 GB DRAM tier, `--memory-tier-size 64G`, and NVMe behind it) and start empty
  (the run measured from a cold start). Blocks are Qwen2.5-7B-1M fp16's: 64 tokens × 57,344
  bytes = 3,670,016 bytes in 28 per-layer pieces (`--block-bytes`, `--pieces-per-block`). The
  whole pool is allocated on the GPU (19.7 GiB at the defaults); if it does not fit,
  `--gpu-kv-alias-blocks M` allocates M blocks and moves pool block b to/from physical block
  b mod M (every byte still moves; the data in a block is then not meaningful). `--verify` is
  not supported here.

Simplifications: the model's blocks are 64 tokens (vLLM's GPU blocks are 16: a request's last
partial block is rounded up); no partial-tail offload, speculative decoding or
`long_prefill_token_threshold`; the prompt is
the trace's `in` (aiperf's server-side prompt was in + ~7 + ~6.5 per turn of chat template);
aiperf's chain split is a reconstruction (99.6 % of the real run's requests match it).

**Calibration** (`serving_calibrate.py`, offline, the run directory as argument):

```bash
R=/path/to/ccweka-lowconc-intervals-20261123_090949
python benchmarks/certus-connector-bench/serving_calibrate.py fit $R          # step model + its error
python benchmarks/certus-connector-bench/serving_calibrate.py reference $R    # the real numbers per arm
python benchmarks/certus-connector-bench/serving_calibrate.py compare out.yaml $R --streams 4
```

`fit` aligns vLLM's 2 s cumulative counters (`kvio.csv`) with aiperf's per-request end
times; a window in which exactly one request ended gives that request's prompt P, computed
tokens C and prefill time T, and T = a⌈C/8192⌉ + bC + c(P² − (P−C)²)/2 is fitted
(non-negative least squares, samples sharing a step with another request trimmed as
one-sided outliers). On the CC-weka run (all 10 arms pooled, 786 samples):
**a = 83.08 ms, b = 57.625 µs, c = 2.7345 ns**; per-request prefill time |error| p50 2 %,
p90 8 % (on every isolated sample, 1,137: p50 3 %, p90 50 %, the long tail from requests
that shared steps); per Certus arm p50 2 %. a includes the real engine's host time per step,
which the benchmark adds again from its own connector calls (`step_host_mean_ms`). The
default `--pre-engine-ms` (440) is the real run's arrival-to-queue time at 4 streams (vLLM's
e2e − queue − prefill, 1.00 s per request) less the wait for the running step, which the model
adds itself: with 440 ms the model's pre-engine time is 1.00 s at 4 streams (1.12 / 1.14 s at
8 / 16, real 1.22 / 1.17).

The scheduler and the replay alone (the model on a virtual clock with an idealized tier of
12 GB/s shared by the loads in flight, no Certus) reproduce the real Certus arms: TTFT p50 /
p90 / p99 / mean 3.9 / 12.5 / 33.6 / 5.8 s at 4 streams (real 4.0 / 12.7 / 32.0 / 5.8), 9.0 /
21.2 / 46.5 / 11.3 s at 8 (real 9.1 / 22.6 / 45.0 / 11.7), 19.6 / 39.9 / 67.7 / 23.7 s at 16
(real 21.3 / 42.8 / 72.5 / 25.1); queue 3.1 / 8.3 / 20.6 s (real 3.0 / 8.3 / 21.7). With Certus
real, what the tier adds or removes from that shows in the comparison.

Validation against the real run (needs the GPU and a certus-server configured as above, one
run per concurrency, each from an empty tier):

```bash
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py --mode serving \
    --trace traces.jsonl --streams 4 --min-duration 3600 --output serving-4.yaml
python benchmarks/certus-connector-bench/serving_calibrate.py compare serving-4.yaml $R --streams 4
```

Validated 2026-11-30 (A30 host, certus-server-yaml `CERTUS_PROFILE=full-optimized` from unstable
4e34b72, 64 GiB DRAM tier, eviction 0.9, 32 channels, 4 NVMe drives formatted before each run,
3,600 s per run) against the real CC-weka run (vLLM 0.30 + aiperf on an A100-40GB, Certus arm);
model / real:

| | 4 streams | 8 streams | 16 streams |
|---|---|---|---|
| TTFT p50 (s) | 3.77 / 3.98 | 8.64 / 9.11 | 19.69 / 21.29 |
| TTFT p90 (s) | 11.67 / 12.65 | 20.93 / 22.58 | 39.85 / 42.84 |
| TTFT p99 (s) | 34.49 / 32.01 | 48.53 / 45.03 | 75.15 / 72.50 |
| TTFT mean (s) | 5.63 / 5.82 | 11.16 / 11.66 | 23.29 / 25.12 |
| queue mean (s) | 2.72 / 2.99 | 7.76 / 8.29 | 19.80 / 21.70 |
| prefill mean (s) | 1.76 / 1.76 | 2.07 / 2.07 | 2.19 / 2.17 |
| GPU KV usage | 0.50 / 0.50 | 0.59 / 0.60 | 0.61 / 0.61 |
| load GB/s | 2.82 / 2.82 | 3.04 / 2.84 | 2.96 / 2.74 |
| requests/s | 0.71 / 0.69 | 0.72 / 0.68 | 0.69 / 0.63 |

TTFT is within 3-9 % (slightly low at p50/p90, slightly high at p99); prefill and KV usage match.
Known differences: local (GPU) prefix hits run high (14.1 % vs 9.0 % at 4 streams; the modelled
prefix cache keeps blocks a little longer than vLLM's), external hits 1-5 points low, requests/s
3-8 % high; the step's host time may be counted twice (above; `step_host_mean_ms` 27-41 ms).

Tests (no server or GPU): `python -m pytest benchmarks/certus-connector-bench/tests -q` with
the `PYTHONPATH` above.

#### Pattern mode (`--pattern`)

Runs a certus-fio YAML workload pattern through the connector lifecycle.

```bash
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --pattern cold_prefill_store

python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --pattern warm_prefill_load_and_suffix_store
```

#### Run all modes

```bash
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py --mode all --min-duration 5
```

Runs default, prefix-miss, contention and scheduler-step in turn, each with its own
defaults (a tier-derived `--num-blocks` for default and contention, 128 blocks for the
others, unless given; 32 pieces per block in every mode). Every mode's arguments are checked before
connecting.

`--mode pipelined`, `--pipeline-depth` and `--direction` are gone: the default mode's
store and warm passes keep `--inflight` jobs outstanding, which is what pipelined measured.

#### Common options

```
--shm-path PATH        certus-server shmq mailbox path (default: /dev/shm/certus-shmq)
--bs N                 Batch size in blocks (default: 16): prefix-miss, scheduler-step,
                       pattern and mixed eviction; the in-flight passes use --job-blocks
--num-blocks N         Working set in blocks (default: from the tier, at most 4000, for default and
                       contention; 128 for the others)
--block-bytes N        Per-block size in bytes (default: 2097152 = 2 MiB)
--pieces-per-block N   KV regions per block (default 32 in every mode);
                       --layers N is the same flag (the sibling benches' name for it)
--gpu N                CUDA device index (default: 0)
--tp N                 Tensor-parallel world size: one worker per GPU (default: 1, see below)
--gpus LIST            Devices for the TP ranks, e.g. 2,3 (default: --gpu..--gpu+tp-1)
--min-duration SECS    Minimum seconds per phase (default: 5.0)
--workers N            ThreadPoolExecutor worker count (default: 4)
--working-set N        Blocks per generation of mixed eviction (default: 512); contention ignores it
--csv PATH             Append results to CSV file
--tag TEXT             Tag column for CSV (e.g. branch name)
--lookup-order ORDER   lookup-first (default, vLLM >= 0.21) or touch-first (vLLM <= 0.20)
--pieces-per-block N   GPU tensors per block (default 32 in every mode, Llama-3-8B under LBHNC), see below
--cold-tier-state S    empty (default) or full, with --tier-fill-blocks N; see "Cold-load shape"
--tier-gib G            the server's --memory-tier-size in GiB (default 8); see "Memory tier size"
--eviction-threshold T  the server's --memory-tier-eviction-threshold (default 0.8)
--store-order O        batch (default) or interleaved
--load-unit U          batch (default) or request
--requests R           requests for interleaved/request (default: 16)
--seed N               job order of the in-flight passes (default: 0)
--preset NAME          named cold-load shape: longdocqa
```

#### Tensor parallelism (`--tp`)

`--tp 2` runs the vLLM `--tensor-parallel-size 2` pattern: one scheduler-side
manager and one `CertusShmqWorker` per GPU (rank 0 in the benchmark process on
device `--gpu`, rank i in a spawned process on device `--gpu + i`; `--gpus`
picks other devices). Every rank receives the same transfer spec, moves its own
shard, and a job counts as finished only once all ranks report it.
`--block-bytes` is each rank's shard size, so to model a fixed model under TP
pass the single-GPU block size divided by the TP size. Throughput counts all
shards (`block_bytes × tp` per logical block).

Each process claims shmq channels from its own slice, as the production
connector does, so the server needs `--channels` of at least
`tp × (1 + workers)`. The benchmark checks this up front and names the value to use.
`--verify` is TP=1 only.

Results recorded with `--tp > 1` before this change came from a single-GPU
simulation in which only rank 0 moved data while the other ranks' shards were
reserved, committed and written through without ever being copied. They are
not comparable with real-TP results.

```bash
sudo target/release/certus-server --drive-count 4 --channels 32 \
    --memory-tier-size 4G --memory-tier-eviction-threshold 0.8 --format
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --tp 2 --mode scheduler-step --block-bytes 1048576
```

#### KV layout (`--pieces-per-block`)

`--pieces-per-block N` splits each block into N GPU tensors of `--block-bytes / N`
bytes, and the connector sends N regions per block. This is how vLLM ≥ 0.29 hands
KV to an offloading connector under its default layer-outermost layout (`LBHNC`):
one tensor per layer, so for Llama-3-8B a 2 MiB block arrives as 32 pieces of 64 KiB
in 32 different allocations, and certus-server copies each piece separately.
(vLLM 0.23–0.28 did the same for connectors that did not opt into its cross-layer
layout, which the Certus connector did not; see
`knowledge/inference_workload_mapping.md`, "Layout history".) The default is 32 for
the default and contention modes; 1 elsewhere. 1 is one contiguous region per block, as under vLLM 0.20/0.22 and under
the block-outermost `BLHNC` layout (`CertusConnector` with `CERTUS_KV_CACHE_LAYOUT=BLHNC`). It is a count
of pieces, not of model layers: the same 32-layer model gives 32 pieces under
`LBHNC` and 1 under `BLHNC`. `--block-bytes` must be divisible by N.

```bash
# Llama-3-8B under vLLM's default layout
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --block-bytes 2097152 --pieces-per-block 32
```

#### Cold-load shape (default mode)

By default the cold pass empties the memory tier, then loads the keys back as
`--job-blocks` jobs in the order they were stored, `--inflight` outstanding. vLLM
serving differs in three more ways; each flag below changes one of them. The pass is
reported as `Cold Load Lifecycle (lookup → touch → …)` (the plain pass) or
`Cold Load Lifecycle (shaped: tier=… store=… load=… inflight=…)`; the label contains
`Cold Load Lifecycle`, so tools that parse that label find it, and a non-default shape is
written to the YAML `params`. The store and warm passes are unchanged by these flags.

With the tier empty (the default) and jobs in flight, the cold pass reads about 24 GB/s
(64 x 4, 2026-11-05), slightly above `spdk_nvme_perf`'s 23.1 GB/s for these 4 drives.
With `--cold-tier-state full` (reads evict as they land) 23.8 GB/s; under
`--preset longdocqa` (tier full, interleaved stores, one job per request) about 20.4–21 GB/s.
Every cold pass (plain and shaped) prints `Cold pass SSD reads: X MB for Y MB loaded` and
records `disk_read_bytes`; the counters need a certus-server built with
`--features rw-telemetry` (otherwise X is 0). On such a server (2026-11-06, latest
unstable) every byte loaded was read from the drives: default 24.35 GB/s, 125,829 MB read
for 125,829 MB loaded; `--inflight 1` 14.58 GB/s; `--preset longdocqa` 20.85 GB/s, both
also equal. So the 24 GB/s is drive reads, and the 23.1 GB/s `spdk_nvme_perf` figure is
below what these drives deliver at this queue depth, not a ceiling.

- **`--cold-tier-state full` with `--tier-fill-blocks N`: a full memory tier.** In
  production a cold load happens because the tier is full, so serving it means
  evicting other data. Before every cold pass the benchmark empties the tier, then
  stores N other blocks to bring it back to its eviction threshold, outside the
  timed region (`tier_fill`); the cold reads then evict as they land. N defaults to
  `--tier-gib` × `--eviction-threshold` ÷ block bytes (8 GiB × 0.8 ÷ 2 MiB = 3276);
  the benchmark cannot read the tier size, so pass `--tier-gib` if the server's
  differs. Default `empty`: the tier is cleared and not refilled.
- **`--store-order interleaved`: stores from concurrent requests.** vLLM stores per
  request per scheduler step, so blocks from several requests are committed in
  turn. The keys are split into `--requests` requests, and request r's i-th block
  is stored at step i, one block per store call. Default `batch`: `--job-blocks`
  keys per store job, in key order.
- **`--load-unit request`: one load job per request.** vLLM loads a request's whole
  cached prefix as one job (`prepare_load` of its hit blocks), not in the batches it
  was stored in. Each job is one request's prefix (`--num-blocks / --requests`
  blocks); requests are loaded in random order (`--seed`), and a prefix lookup stops
  at its first miss, as vLLM's does. Default `batch`: `--job-blocks`-key jobs in key
  order.

Cold jobs in flight are `--inflight`, and batch jobs `--job-blocks`, as for the store and
warm passes (the separate `--cold-inflight` flag is gone, and `--bs` no longer sizes them).

`--requests R` (default 16) is the request count for `interleaved` and `request`;
`--num-blocks` must divide evenly by it.

`--preset longdocqa` sets the shape LongDocQA's query round showed on vLLM 0.30 with
Llama-3-8B under the default `LBHNC` layout (`knowledge/serving/observations.yaml`,
`ldq-llama-3-8b-lbhnc-2026-10-26`): 2 MiB blocks in 32 pieces, 4 requests × 625
blocks (one 10,000-token document each), interleaved stores, one load job per
request, 4 in flight (`inflight: 4`, which sets `--inflight` for all three passes), full
tier. Flags given explicitly override the preset's values (e.g. `--inflight 2`, or
`--pieces-per-block 1` for the `BLHNC` layout). `knowledge/serving/check.py` fails if
the preset's block size, pieces per block or blocks per load job drift from that
observation.

```bash
# vLLM-like cold load on a 4 GiB tier (eviction threshold 0.8)
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py --tier-gib 4 \
    --store-order interleaved --load-unit request --requests 8 --cold-tier-state full

# LongDocQA's shape, as measured (12 GiB tier): start certus-server with --memory-tier-size 12G
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --preset longdocqa --working-set 2500 --tier-gib 12
```

#### In-flight passes (vLLM 0.30's step loop)

vLLM 0.30's offloading worker (`offloading/worker.py`) submits each step's new loads and
the stores deferred from the previous step without waiting, and reaps whatever finished
with one non-blocking `get_finished()` per step, so several requests' jobs are
outstanding at once. The default mode's store and warm passes and the contention
mode drive the connector that way: up to `--inflight` jobs of `--job-blocks` keys
outstanding, each tick submitting into free slots, reaping once and idling to the next
`--step-us` boundary. Stores are prepared (`prepare_store`, then `touch`, as vLLM's
`_build_store_jobs`) in one tick and submitted in the next (`prepare_store_kv` defers
them). The modes `warm-inflight`, `store-inflight` and `mixed-inflight` that ran these
passes separately are gone: they are now the default mode's passes and `--mode contention`.

Job size and jobs in flight are independent knobs because both vary by workload: a
vLLM load job is one request's prefix hit, a store job one request's chunk per step.

**Defaults.** With no shape flags the default and contention modes use the values below;
an explicit flag (and a `--preset` value) always wins, and the other modes keep their own
defaults. They come from the
2026-11-05 sweeps on latest unstable (Llama-3-8B, 2 MiB blocks, 12 GiB tier, 4 NVMe
drives).

| flag | default | why |
|---|---|---|
| `--job-blocks` | 64 | from 16 to 128 blocks the plateau at 2+ jobs in flight is the same (warm 22.7 GB/s, 93% of the 24.4 GB/s host-to-device ceiling); 64 keeps the per-job host cost small |
| `--inflight` | 4 | store and cold load reach their plateau only at 4 (store 14.6 vs 13.1 GB/s at 2); LongDocQA's client runs 4 requests (about 2 measured) |
| `--pieces-per-block` | 32 | what vLLM 0.30 gives Llama-3-8B (LBHNC); the 3fs, lmcache and cputier benchmarks use 32 layers per block too. At 4 in flight 1 and 32 pieces measure the same; at 1 in flight a 1-piece store is 19% faster |
| `--num-blocks` | 90% of what the tier holds, at most 4000 | 2,948 blocks (5.8 GiB at 2 MiB) on the default 8 GiB tier, 1,474 on 4 GiB, 4,000 on 12 GiB or more (see below) |
| `--store-job-blocks`, `--store-inflight` | contention: 32, 1; default mode's store pass: `--job-blocks`, `--inflight` | loads are the larger stream in serving (multi-turn moved 3.3x more bytes loaded than stored) |
| `--step-us` | 100 | removes the GIL stalls (job p99 6.3 ms vs up to 27 ms) |
| `--workers` | 4 | production's pool size |
| `--tier-gib`, `--eviction-threshold` | 8, 0.8 | the server's tier (pass `--tier-gib` when yours differs; the sweeps above ran on 12) |

LongDocQA's own job is 625 blocks, so pass `--job-blocks 625` to match it.

`--job-blocks 16 --inflight 1` reproduces the sequential passes the default mode ran before
(same-session numbers under "Default mode").

`--step-us N` (default 100) is the in-flight passes' scheduler tick, and how long the other modes wait between polls for finished transfers (they slept 100 µs there before the flag existed). `--step-us 0` is a
tight loop that releases the GIL each tick (`time.sleep(0)`), so the pool threads, which
run the connector's ring I/O in Python, are not starved as they would be by a loop that
keeps the GIL (`os.sched_yield()` does); but it still leaves some jobs waiting several
GIL switch intervals (warm 64 × 1, 10 runs each: job p99 6.4–27.1 ms and 14 % spread at
0, 6.2–6.4 ms and 8 % at 100, same median), so 100 is the default. Each report's phase
`get_finished` is the per-job time from submit to reap (what the sequential passes' `get_finished`
measured, the wait for one job), `reap_call` the one `get_finished()` call per tick; it also
prints the connector's `transfer_time`
(`*_transfer`, what vLLM logs as `kv_offload_load_time` / `kv_offload_store_time`),
the mean number of jobs outstanding, and the measured concurrency (summed
`transfer_time` over wall time, the formula behind LongDocQA's 2.91 in
`knowledge/serving/observations.yaml`). `--verify` stamps every stored block and
compares every loaded block byte for byte (its timings include that work; TP=1 only).
The server needs `min(--workers, jobs in flight) + 1` channels.

`--shape longdocqa` (default and contention modes) sets LongDocQA's job shape (625-block
loads × 4, 105-block stores × 4, 2 MiB blocks in 32 pieces); explicit flags override it. Shapes are for
checking the benchmark against a measured workload, not for a target's primary
metric. `knowledge/serving/check.py` fails if a shape disagrees with the
observation it names.

```bash
# 8 GiB tier (threshold 0.8): the defaults, spelled out (2,948 blocks of 2 MiB)
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py \
    --tier-gib 8 --job-blocks 64 --inflight 4 --num-blocks 2948 \
    --block-bytes 2097152 --pieces-per-block 32 --workers 4
# the old sequential shape
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py --job-blocks 16 --inflight 1
```

```
--job-blocks N         (default, contention) blocks per job (default: 64)
--inflight N           (default, contention) jobs outstanding: store, warm, cold (shaped pass when > 1), contention loads (default: 4)
--store-job-blocks N   blocks per store job (contention: 32; default mode: --job-blocks)
--store-inflight N     store jobs outstanding (contention: 1; default mode: --inflight)
--step-us US           the in-flight passes' tick and every other mode's poll interval; 0 = tight loop (default: 100)
--shape NAME           (default, contention) validation shape: longdocqa
--verify               (default, contention) byte-compare every loaded block
```

#### Per-mode options

```
--hit-ratio F          (prefix-miss) Fraction of keys pre-stored, 0.0-1.0 (default: 0.75)
--requests-per-step N  (scheduler-step) Requests per scheduler step (default: 8)
--num-sessions N       (scheduler-step) Distinct conversations sharing the prefix pool (default: 32)
--prefix-sharing MODE  (scheduler-step) shared (default), or private: no prefix block shared between sessions
```

### bench_connector_path.py

Measures the connector's 3-phase store and check→pin→lookup load paths at the `Ring` level with connector overhead (reserve → copy_to_store → commit_store for stores; check → pin → lookup for loads).

```bash
python benchmarks/certus-connector-bench/bench_connector_path.py \
    --shm-path /dev/shm/certus-shmq --bs 16 --num-blocks 128
```

## Results

Output goes to `bench-results/` in the repo root. The lifecycle benchmark writes `connector_lifecycle.csv` with per-phase throughput, IOPS, and latency percentiles (p50/p99/mean) for every sub-operation. The `mode` column identifies which benchmark mode produced each row.

### Memory tier size

The numbers depend on the server's memory tier. A warm load is only warm while its keys stay in
the tier; a working set larger than `tier x eviction threshold` is evicted to the drives and
promoted back, and nothing in the pass's own output shows it: with 4,000 blocks (7.8 GiB) on a
4 GiB tier, the warm in-flight pass ran, reported 24.45 GB/s and "0 blocks not loaded" (2026-11-05).

The benchmark cannot read the tier size from the server, so you state it: `--tier-gib` and
`--eviction-threshold` default to 8 and 0.8. Pass `--tier-gib` whenever the server's
`--memory-tier-size` differs. Then:

- The default and contention modes refuse a `--num-blocks` that does not fit (the warm pass
  and contention's loads need it resident), and one that makes fewer jobs than `--inflight`,
  at argument validation, before connecting, naming the largest (smallest) that works.
- A small tier with a large `--num-blocks` is still possible, two ways. `--no-warm` skips the
  warm pass: store and cold do not need the set resident, so they run at any size.
  `--allow-warm-overflow` runs the warm pass (and contention's loads) anyway; its loads then
  come partly from the drives, so the result is marked, not hidden: its label ends
  `OVERFLOW: set exceeds tier, not warm`, its CSV row has `warm_overflow=1` and its SSD reads
  (`disk_read_bytes`, with an rw-telemetry server), it does not fail on lookup misses (it
  counts them), and `connector-sweep/make_report.py` flags the row. The same two flags exist in
  the cputier, LMCache and 3FS benches (3FS has no tier, so it never overflows).
- Without `--num-blocks` they use 90% of `tier x threshold / block bytes`, at most 4,000.
- The cold pass takes `--tier-fill-blocks` from the same numbers unless you give it.
- Every default and contention run prints `Tier assumed: ...` first, so a wrong `--tier-gib`
  is visible in the results; it is not detected.

| server tier | usable (x 0.8) | default `--num-blocks` (2 MiB) | cold tier fill | measured (warm / store / contention load+store / cold) |
|---|---|---|---|---|
| 4 GiB | 3.2 GiB, 1,638 blocks | 1,474 (2.9 GiB) | 1,638 blocks | 23.3 / 14.3 / 16.4+5.9 / 21.4 GB/s |
| 8 GiB | 6.4 GiB, 3,276 blocks | 2,948 (5.8 GiB) | 3,276 blocks | not measured |
| 12 GiB | 9.6 GiB, 4,915 blocks | 4,000 (7.8 GiB) | 4,915 blocks | 23.3 / 14.6 / 14.5+6.0 / 21.0 GB/s |
| 32 GiB | 25.6 GiB, 13,107 blocks | 4,000 (7.8 GiB) | 13,107 blocks | 23.3 / 14.6 / 13.2+6.5 / 22.6 GB/s |

**Running with another tier size.** Change only the tier size; give it once to each side.
Do not pass `--num-blocks`: the working set, the cold tier fill and the mixed-eviction fill
are derived from the size, so they follow it. For example, 12 GiB:

```bash
# certus: the server's tier, and the same number to the benchmark
sudo target/release/certus-server --drive-count 4 --channels 32 \
    --memory-tier-size 12G --memory-tier-eviction-threshold 0.8 --format
python benchmarks/certus-connector-bench/bench_connector_lifecycle.py --tier-gib 12
# the siblings: their tier is their own setting
CPU_BYTES=12G benchmarks/cputier-connector-bench/run-in-container.sh --cpu-bytes 12G
L1_GB=12 benchmarks/lmcache-connector-bench/run-in-container.sh
# 3fs has no memory tier: give it the same working set as the others
benchmarks/3fs-connector-bench/run-in-container.sh --num-blocks 4000
# all four at once: run_compare.sh sets every one of the above from --dram
benchmarks/connector-sweep/run_compare.sh --out bench-results/compare-12g.html --dram 12G
```

| tier (`--tier-gib`, `--cpu-bytes`, `L1_GB`, `--dram`) | derived `--num-blocks` (default, contention) | cold and mixed-eviction fill |
|---|---|---|
| 4 GiB | 1,474 | 1,638 |
| 8 GiB (default) | 2,948 | 3,276 |
| 12 GiB | 4,000 | 4,915 |
| 32 GiB | 4,000 (the cap) | 13,107 |

The other modes (prefix-miss, scheduler-step, pattern) use 128 blocks at any tier size.
cputier and LMCache derive `--num-blocks` from their own tier by the same rule (cputier from
`--cpu-bytes`, LMCache from the L1 its server reports). 3FS has no tier: with no flags it takes
the 8 GiB figure (2,948), so at another size pass it the number from the table.
`run_compare.sh` computes the number from `--dram` and passes it to every arm, 3FS included,
so its arms always move the same keys. `--num-blocks` is still accepted everywhere to fix a
number by hand (a working set larger than the tier is refused; see `--no-warm` and
`--allow-warm-overflow` above).

The defaults carry over to bigger and smaller tiers. The cost of a bigger tier is the cold pass:
each pass with `--cold-tier-state full` empties the tier and refills it (`--tier-fill-blocks`), so cold
at 32 GiB rewrites 25.6 GiB around every pass: one whole cold run (the store and warm passes included)
took 166 s against 84 s at 12 GiB. A 32 GiB tier also needs that much
pinned hugepage memory on the GPU's NUMA node. Larger blocks shrink every block count here in
proportion (8 MiB blocks: a quarter as many). Reading the tier size and the tier's promotion and
eviction counters from the server would make the check exact; there is no such call yet.
