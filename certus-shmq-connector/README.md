# certus-shmq-connector

vLLM KV-cache offload to certus-server over a shared-memory ring. Two classes plug into vLLM:

- `CertusShmqOffloadingSpec` (`certus_shmq_connector.spec`): the offloading spec. It stores and
  loads KV blocks in Certus.
- `CertusConnector` (`certus_shmq_connector.connector`): vLLM's
  `OffloadingConnector` with one change, the KV cache layout it asks for (below).

## Use

certus-server must be running and own the shared-memory path. Then:

```bash
vllm serve <model> --kv-transfer-config '{
    "kv_connector": "CertusConnector",
    "kv_connector_module_path": "certus_shmq_connector.connector",
    "kv_role": "kv_both",
    "kv_connector_extra_config": {
        "spec_name": "CertusShmqOffloadingSpec",
        "spec_module_path": "certus_shmq_connector.spec",
        "shm_path": "/dev/shm/certus-shmq",
        "slab_size_bytes": 2097152
    }
}'
```

`slab_size_bytes` must be at least the KV bytes per block (2 MiB for Llama-3-8B at 16 tokens).
Run vLLM with `--ipc=host` in a container, so it sees the host's `/dev/shm`.

## Offloaded block size

By default each Certus key holds one GPU block (16 tokens). `"block_size": 64` (or
`"blocks_per_chunk": 4`) in `kv_connector_extra_config` makes each key hold 64 tokens: vLLM's
4 GPU blocks for it are stored side by side in one slot, and the slot size scales with them.
A request then needs 4x fewer keys, so 4x fewer lookups and slot reservations on vLLM's
scheduler thread. On node4 (Qwen2.5-7B blocks, 477 MB per load, memory tier full), 64-token
keys loaded at 21.6 GB/s against 16.9 GB/s, and cut the scheduler-thread connector time per
load from 21 ms to 4.4 ms.

vLLM can start a load inside a key (its first blocks are already on the GPU). The connector
still reads the whole slot, and sends the blocks vLLM did not ask for to a small scratch GPU
buffer. Needs vLLM 0.26 or newer; on older versions only the default is accepted.

## KV cache layout

By default `CertusConnector` asks vLLM for the same layout as vLLM's own `OffloadingConnector`:
`LBHNC` on vLLM 0.29 and later (and `BLHNC` under hisparse, as the stock connector does). `LBHNC`
splits each block into one piece per layer (32 for Llama-3-8B), and Certus copies a block's pieces
as batched GPU copies, so the split costs little. On vLLM 0.30, Llama-3-8B, FlashAttention,
LongDocQA's query round took 3.17 s with `LBHNC` and 3.40 s with `BLHNC` (one contiguous piece per
block; medians of 3 runs each, within run-to-run noise of each other). `NixlConnector` also asks
for `LBHNC`, so the default works beside it in a `MultiConnector`, which refuses connectors that
ask for different layouts ("KV cache layout mismatch").

### Asking for BLHNC instead

Set `CERTUS_KV_CACHE_LAYOUT=BLHNC` in vLLM's environment, with the `--kv-transfer-config` from
[Use](#use) unchanged. The connector class is loaded inside vLLM, so the variable must reach the
vLLM process, not certus-server:

```bash
CERTUS_KV_CACHE_LAYOUT=BLHNC vllm serve <model> --kv-transfer-config '{ ...as in Use... }'
```

In a container, pass it with the container's environment, e.g.:

```bash
podman run --ipc=host -e CERTUS_KV_CACHE_LAYOUT=BLHNC ... <vllm image> vllm serve <model> ...
```

Check that it took effect in vLLM's log:

```
[certus-shmq] KV cache layout (vLLM 0.30+): BLHNC
[certus-shmq] KV 1 region(s) block_bytes=2097152 ...
INFO ... Using BLHNC KV cache layout.
```

With the default you see `LBHNC` and `KV 32 region(s)` instead (Llama-3-8B).

- **A request, not a setting.** vLLM uses a requested layout only when every attention backend in
  the model supports it. Otherwise it logs a warning and keeps its default, and the model still
  starts. FlashAttention and FlashInfer accept `BLHNC`. CPU, ROCm, FlexAttention, TurboQuant and
  some MLA paths do not. See `vllm/v1/attention/backends/*` `supported_kv_cache_layouts()`.
- **Not beside NIXL.** `MultiConnector[NixlConnector, CertusConnector]` with
  `CERTUS_KV_CACHE_LAYOUT=BLHNC` stops the engine at start, since NIXL needs `LBHNC`.
- **vLLM 0.29 or later** for `BLHNC`: earlier versions used other layout names and had no
  block-outermost layout.
- **Other values.** Any layout name vLLM knows (e.g. `LBNHC`) can be requested the same way.
  `CERTUS_KV_CACHE_LAYOUT=` (empty) is the same as unset: the stock request.
- **`VLLM_KV_CACHE_LAYOUT`** is vLLM's own setting and takes precedence over any connector's
  request. Unlike `CERTUS_KV_CACHE_LAYOUT`, it is strict: if a backend can't use the layout,
  vLLM fails at startup instead of falling back.

## Supported vLLM versions

0.20, 0.22, 0.23, 0.24, 0.26, 0.29, 0.30, 0.34 and 0.35 (`certus_shmq_connector.compat`
`SUPPORTED_VERSIONS`). One package serves all of them, so the image build
(`build_connector_container.sh <version>`) only picks the base image.

The connector branches on named capabilities (`compat.CAPS`), never on version numbers. Each
capability is probed from the installed vLLM: a parameter, method, class or dataclass field, or,
for the scheduler's `touch` calls, its source (`compat.PROBES`). The version table
(`compat.FEATURES`) is used only where nothing can be probed: the unit tests' fake vLLM, and
four flags no vLLM interface marks (`compat.UNPROBED`). When a probe disagrees with the table
on a real install, the probe wins and a warning names the flag. That's how a new release shows
up. `python -m certus_shmq_connector.compat` prints the table and, on a real install, the
probed values. `tests/real_vllm_check.py` checks that every probe agrees with the table on a
release's real source.

What changed for the connector in the newer releases:

- **0.31**: vLLM's scheduler stopped calling `OffloadingManager.touch`. Certus's LRU is refreshed
  by lookups and loads only, and lookups go to the commit-group Check.
- **0.33**: `submit_load` takes `expedited`. The connector accepts and ignores it, since its loads
  already start as soon as vLLM's stream reaches them.
- **0.34**: the worker gets the GPU side of a transfer as `DevicePointers`, not as GPU block ids.
  The connector maps the pointers back to block ids against its KV tensors.
- **0.35**: `prepare_store` / `complete_store` take a keyword `trigger` (`StoreTrigger`); Certus
  stores the same way for each trigger. With `CERTUS_KV_CACHE_LAYOUT=LHBNC`, 0.35 registers one KV
  tensor per layer and attention head, so a block reaches Certus as layers x heads pieces
  (`KV <layers x heads> region(s)` in the log); the default `LBHNC` is unchanged.

0.26, 0.29, 0.30, 0.34 and 0.35 were also checked against vLLM's own source with
`tests/real_vllm_check.py` (below). 0.35 has been built into an image and run end to end on a
GPU (an A30 with Certus on NVMe; see the performance regression test below). 0.34 has not yet
been built into an image and run on a GPU.

## Tests

```bash
PYTHONPATH=certus-shmq-connector:apps/python python3 -m pytest certus-shmq-connector/tests -q
```

The tests with several GPU blocks per key allocate GPU scratch, so they need `libcudart.so`.

`tests/real_vllm_check.py` runs the manager, worker and spec against a vLLM source checkout
(0.26 or later): vLLM's own base classes, config and dataclasses, and on 0.34+ device pointers
built by vLLM's `resolve_device_pointers`. It needs torch (the CPU build is enough), numpy,
msgspec and pytest, but no GPU and no vLLM install; a sparse checkout of the tag is enough (see
the script's docstring):

```bash
python3 certus-shmq-connector/tests/real_vllm_check.py <vllm-checkout> 0.35.0
```

## Performance regression test

`perf-regression.sh` is an A/B test on one GPU node. It runs the same multi-turn ShareGPT replay
(`run-bench.sh`) for a reference image and a candidate image, `RUNS` times each (default 3),
interleaved so that drift on the node affects both sides equally. Each run gets a freshly
started and formatted `certus-server-yaml`. `perf_regression.py` then compares the medians and
exits 0 (pass), 1 (regression) or 2 (a run failed, so there is no verdict).

Gated metrics and default tolerances:

| Metric | Fails when the candidate is |
|---|---|
| Output throughput (tok/s) | more than 5% lower |
| Time to first token, mean | more than 10% higher |
| Inter-token latency, mean | more than 10% higher |
| Certus prefix-cache hit rate | more than 3 percentage points lower |

Per-side settings go in `REF_ENV` / `CAND_ENV` (space-separated `KEY=VALUE` for that side's
`run-bench.sh` only). For example, `CAND_ENV="CONNECTOR_SRC=$PWD/certus-shmq-connector/certus_shmq_connector"`
runs the candidate with a local connector checkout mounted over the image's, with no rebuild.

Reported but not gated: generations/s, TTFT p90 (interpolated from vLLM's coarse histogram
buckets), request latency, Certus load and store bytes per generation, preemptions. Override a
gate with `TOLERANCES="output_tok_per_s=0.08 ttft_p90_s=0.2"` (`none` turns one off). The summary
shows each side's run-to-run spread and warns when it exceeds a gate's tolerance, because the
verdict for that metric is then unreliable.

The default workload is Llama-3-8B-Instruct, 100 conversations x 6 rounds, with the GPU KV cache
capped at 2 GB (`GPU_KV_GB`) so most KV goes through Certus. One run takes about 2 minutes after
model load. `WORKLOAD_NAME=long-doc-qa` (with `NUM_CONVS`, `MAX_ROUNDS`, `LONGDOC_*`) replays long
documents instead, which pushes most loads to Certus's SSD tier.

The replay appends each reply to the next turn's prompt, so sampled replies would make the two
sides replay different conversations. Every replay driver therefore decodes greedily with a fixed
seed by default: `TEMPERATURE=0` and `SEED=1234`, applied to vLLM's engine and to every request
(`run_multiturn_common.make_sampling_params`; `SEED=none` leaves vLLM's own default). The
long-doc-qa corpus has its own fixed seed, `LONGDOC_SEED=1234`. Each client log records the settings
(`[run] sampling: ...`), and `perf_regression.py` refuses to compare runs whose settings differ.
Its "Prompt tokens" row is a further check that both sides replayed the same tokens.

vLLM 0.35 changed its default KV cache block size from 16 to 64 tokens, and with the connector's
default of one GPU block per key that is also the Certus entry size. Set `BLOCK_SIZE` to compare
versions at the same block size.

```bash
# vLLM upgrade: same tree, two vLLM bases
./certus-shmq-connector/build_connector_container.sh 0.30.0
./certus-shmq-connector/build_connector_container.sh 0.35.0
REF_IMAGE=localhost/certus-shmq-connector:vllm0.30.0 \
CAND_IMAGE=localhost/certus-shmq-connector:vllm0.35.0 \
DEVICE_PCI=0000:61:00.0 HF_CACHE=/data/hf-cache \
  ./certus-shmq-connector/perf-regression.sh
```

For a connector change, build the reference image from `unstable` and the candidate from the
branch, on the same vLLM version (`TAG=` or `IMAGE=` keeps their tags apart).

Requirements:

- **The NVMe device is formatted on every run.** `DEVICE_PCI` must already be bound to `vfio-pci`
  (`scripts/spdk-scripts/bind_vfio.sh bind <bdf>`). Use one on the GPU's NUMA node.
- A `CERTUS_PROFILE=full` release build of `certus-server-yaml`. The server runs as root, because
  DPDK needs physical addresses, so the script uses `sudo`. Set `SERVER_LD_LIBRARY_PATH` if
  `libgdrapi` is not on the default library path.
- No other certus-server running and no existing mailbox file. The script refuses to start
  rather than stop someone else's server.
- The model in `HF_CACHE`; runs are offline. Pass `PODMAN_STORE`/`PODMAN_RUNROOT` if the images
  are not in `run-bench.sh`'s default store.

Logs, `meta.txt` (host, GPU, images, workload), `summary.md` and `summary.json` go to `OUT_DIR`
(default `perf-regression-<timestamp>`). `perf_regression.py` also runs on its own against saved
client logs:

```bash
python3 certus-shmq-connector/perf_regression.py --ref ref-*.log --cand cand-*.log --out-dir out/
```
