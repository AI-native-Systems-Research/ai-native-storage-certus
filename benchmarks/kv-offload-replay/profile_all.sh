#!/usr/bin/env bash
# profile_all.sh — run the KV-offload benchmark variants against the same
# 12-turn ShareGPT replay workload and emit a side-by-side throughput table.
#
# Variants (run in this order):
#   NoOffload      GPU-only baseline                 (image certus-offload, OFFLOAD_MODE=none)
#   Certus-SPDK    shmq client + certus-server-yaml  (image certus-shmq-connector + host server)
#   Certus-iouring same client; full-kernel-block server build (io_uring on the raw
#                  kernel-nvme drives). Opt-in: runs only when named in --only.
#   CPUOffload     vLLM OffloadingConnector -> host RAM (image certus-offload, default mode)
#   SharedStorage  llmd_fs_backend on RAID0/XFS      (image certus-sharedstorage)
#                  vLLM <= 0.23 path (native tiering not yet available)
#   Tiered-CPU-FS  vLLM TieringOffloadingManager: CPU primary + FS secondary
#                  vLLM >= 0.23 path (same certus-offload + SECONDARY_TIER=fs; FS tier on RAID0/XFS)
#
# Certus-SPDK runs first (of the storage backends) on purpose: it consumes the
# boot-reserved 1G hugepage pool while it is still intact (no runtime realloc, no
# reboot). Once it has run, the pool is released back to normal RAM (see
# free_1g_hugepages) so the host-RAM backends (CPUOffload) and the RAID0/XFS
# page cache (SharedStorage, Tiered-CPU-FS) get that ~16 GiB back under mem=32G.
#
# Each variant is preflighted independently: ready ones run, the rest are marked
# SKIPPED with a reason. An existing bench image is reused as-is; a missing one
# is SKIPPED unless --rebuild is passed, which forces a fresh build (even when the
# image already exists — use it to bake in updated drivers). The shared NVMe
# group (--device-pci) is reconfigured in-run between the
# FS backends (kernel nvme + RAID0/XFS) and Certus-SPDK (vfio-pci + 1G hugepages)
# phases via tools/configure-bench.sh — so all storage backends use the SAME drives.
# This is runtime-only (no reboot); a reboot is requested only if the 1G-hugepage
# allocation falls short. Needs sudo (cached once, up front).
#
# Outputs: <logdir>/<variant>.log per run, <logdir>/result-<variant>.json flushed as
# each backend finishes (survives a crash or a --only subset), <logdir>/results.json
# aggregate at the end, and a table on stdout. Never exits non-zero for a per-variant
# failure — those are reported in the table.
#
# Usage:
#   profile_all.sh --help
#   profile_all.sh --only nooffload,cpuoffload
#   profile_all.sh --device-pci 0000:61:00.0 --device-pci 0000:62:00.0 \
#                  --model-fs /mnt/fs-backend-bench --rebuild

set -uo pipefail   # NOT -e: per-variant failures are handled, not fatal.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

# ── Defaults ──────────────────────────────────────────────────────────────────
MODEL="NousResearch/Meta-Llama-3-8B"
MODEL_FS="/mnt/certus1"
declare -a DEVICE_PCI=()
NUM_CONVS=""           # empty = default by turn config (450 only for 12/12, whole corpus otherwise); --num-convs overrides
MAX_ROUNDS=0           # 0 = replay all turns; N caps every backend at N rounds/turns
OUTPUT_TOKENS=150
MAX_MODEL_LEN=8192
MAX_NUM_SEQS=64
GPU_MEM_UTIL=0.90
GPU_KV_GB=""            # --gpu-kv-gb: absolute GPU KV cache size (GiB); empty = off
GPU="all"
SHM_PATH="${SHM_PATH:-/dev/shm/certus-shmq}"   # Certus-SPDK shmq mailbox (host <-> client)
CHANNELS="${CHANNELS:-32}"                      # server worker threads / max in-flight requests
# certus-server /metrics port. vLLM's external_prefix_cache_hits lumps DRAM and SSD
# together; the per-tier split (certus_lookup_hits_{dram,ssd}_total) is only on the
# server's own endpoint, scraped into the logdir just before teardown. 0 = off.
CERTUS_METRICS_PORT="${CERTUS_METRICS_PORT:-9464}"
# The DRAM tier is a single contiguous spdk_zmalloc from the reserved 1G hugepage
# pool (CERTUS_HUGEPAGES, default 16 — configure-bench.sh sizes the pool to leave
# node-0 RAM for vLLM). It cannot exceed the pool: DPDK's heap plus SPDK's
# per-controller DMA buffers reserve a few of the 1G pages (measured with 4
# controllers: 15G fails, 14G works). Default to pool minus DPDK's overhead, using
# the same margin configure-bench.sh declares (DPDK_HUGEPAGE_OVERHEAD_GIB=3) so the
# two scripts agree: pool 16 -> 13G tier.
MEM_TIER_SIZE="${MEM_TIER_SIZE:-$(( ${CERTUS_HUGEPAGES:-16} - 3 ))G}"
MEM_TIER_EXPLICIT=0     # set when --memory-tier-size is passed (wins over --total-mem)
# --total-mem derives MEM_TIER_SIZE = total − vLLM floor − DPDK/SPDK overhead.
# Values mirror configure-bench.sh so the two scripts agree.
TOTAL_MEM_GIB=""        # set by --total-mem <GiB>; empty = derivation off
VLLM_MIN_RAM_GIB="${VLLM_MIN_RAM_GIB:-16}"           # RAM floor reserved for vLLM
DPDK_HUGEPAGE_OVERHEAD_GIB="${DPDK_HUGEPAGE_OVERHEAD_GIB:-3}"  # DPDK heap + SPDK DMA
DPDK_MEMSEG_LIST_GIB="${DPDK_MEMSEG_LIST_GIB:-64}"   # DPDK single-alloc ceiling (pool cap)
EVICT_THRESH="0.6"
CPU_BYTES=$((16 * (1 << 30)))
DRAM=$((32 * (1 << 30)))
SLAB_SIZE_BYTES=2097152
TENSOR_PARALLEL_SIZE=1
# enforce_eager: run vLLM in eager mode (no CUDA-graph capture, no torch.compile)
# on EVERY backend. Default 0 (graphs on) so all variants match vLLM's own
# default and stay apples-to-apples; --enforce-eager flips it to 1 for the whole
# run. Plumbed to each driver as the ENFORCE_EAGER env var.
ENFORCE_EAGER=0
# Workload execution model, forwarded to every driver as the WORKLOAD_MODE env
# var. "batched" (default) is the synchronous per-round generate loop; "async"
# runs one vLLM coroutine per conversation (V1 AsyncLLM). --async flips it for
# the whole run; --workload-mode <mode> sets it explicitly.
WORKLOAD_MODE=batched
# --trace-offload wraps the KV connector in the generic TracingConnector on the
# Certus-SPDK/shmq path, capturing per-request offloaded/loaded block counts as
# offloading_trace_<pid>.jsonl. When set, run-bench.sh bind-mounts TRACE_OUT
# (pointed at this run's LOGDIR below) into the --rm container so the JSONL
# survives. Off by default (adds a connector wrapper + trace-file writes).
TRACE_OFFLOAD=0
# --trace-offload also captures the worker-side per-transfer submit_load/
# submit_store block counts (submit_trace_<pid>.jsonl) so the run can VERIFY the
# scheduler prepare_load counts against the worker's. On by default whenever
# --trace-offload is set; --no-trace-submit disables just this half.
TRACE_SUBMIT=1
# Metrics are captured on every run: all five drivers default stats ON, so the
# vllm: prometheus counters (+ the KV-offload connector stats) and, on the
# Certus-SPDK/shmq path, the per-round SSD device I/O are always recorded. No
# flag or env is needed to turn them on, and the orchestrator no longer forwards
# anything to force them off.
# Named dataset workload, forwarded to every driver as WORKLOAD_NAME (see
# run_multiturn_common.resolve_workload). Empty = each driver's baked default
# (the 450x12 dataset). "sharegpt" selects the ShareGPT multi-turn workload by
# human-turn count via SHAREGPT_MIN_TURNS/SHAREGPT_MAX_TURNS. Exactly two configs
# are accepted: 12/12 (default) = the 450-conv, 12-turn set every image bakes as
# its DATASET_PATH (so at 12/12 the container variants are a no-op); 2/2 = the
# FULL 94,145-conv corpus (data/sharegpt/*.json), which is mounted in and capped
# by --num-convs. (2 is the loader's own >=2-turn floor; 1 is accepted as a
# legacy alias for 2.) Any other pair errors; use an explicit DATASET_PATH
# instead. Passing --min-turns/--max-turns implies --workload sharegpt (see below).
WORKLOAD_NAME=""
SHAREGPT_MIN_TURNS=""  # min human turns; 2 = full corpus (1 = alias), 12 = 450x12 subset. empty = default (12)
SHAREGPT_MAX_TURNS=""  # max human turns; empty = mirrors --min-turns (so --min-turns alone works)
# long-doc-qa (--workload long-doc-qa) shape knobs. Empty = the workload's baked
# defaults (5000 tok / 8 turns / 1000 docs); set via the environment to tune. All
# forwarded to every backend; only read when WORKLOAD_NAME=long-doc-qa. Declared
# here (with :- fallbacks) so `set -u` doesn't trip on an unset knob.
LONGDOC_DOC_TOKENS="${LONGDOC_DOC_TOKENS:-}"
LONGDOC_QUESTIONS="${LONGDOC_QUESTIONS:-}"
LONGDOC_NUM_DOCS="${LONGDOC_NUM_DOCS:-}"
LONGDOC_SEED="${LONGDOC_SEED:-}"
SERVER_WAIT=180        # seconds to wait for the Certus-SPDK server mailbox
DO_REBUILD=0           # --rebuild: force a fresh build of each bench image even if it exists
VLLM_VERSION="0.26.0"  # pin the vLLM base-image version for ALL backends (override with --vllm-version)
ONLY=""
REPORT_ONLY=0           # --report-only: rebuild dram-sweep-report.html from <logdir>/sweep-*/, run nothing
SKIP=""
LOGDIR=""

# Image tags. Env-overridable (a caller can point this at externally-built
# images). With --vllm-version set, an untagged name here gets a :vllm<ver> tag
# appended below so multiple versions coexist.
# NoOffload, CPUOffload and Tiered-CPU-FS now share ONE image built from
# Dockerfile.offload (run_multiturn_offloading.py drives all three; the backend is
# picked per-run by OFFLOAD_MODE / SECONDARY_TIER). IMG_NOOFFLOAD / IMG_CPU are
# kept as override knobs but default to the same unified image.
IMG_OFFLOAD="${IMG_OFFLOAD:-certus-offload}"
IMG_NOOFFLOAD="${IMG_NOOFFLOAD:-$IMG_OFFLOAD}"
IMG_CPU="${IMG_CPU:-$IMG_OFFLOAD}"
IMG_SHARED="${IMG_SHARED:-certus-sharedstorage}"
IMG_SHMQ="${IMG_SHMQ:-localhost/certus-shmq-connector}"

# Host copy of the replay dataset, used only for the preflight existence warn
# (container runs bake their own copy). It lives in data/ but older layouts kept
# it beside this script — accept either.
DATASET_HOST="${SCRIPT_DIR}/../../data/sharegpt_12turn_450.json"
[[ -f "$DATASET_HOST" ]] || DATASET_HOST="${SCRIPT_DIR}/sharegpt_12turn_450.json"
# --dataset <path>: replay an arbitrary ShareGPT-format JSON (a list of
# {"id","conversations":[{"from","value"},...]}) instead of the baked set. When
# set (below, after arg parse) it replaces DATASET_HOST and is forwarded to
# run-bench.sh, which bind-mounts it read-only and points DATASET_PATH at it
# (winning over the baked default). Empty = the baked/named dataset.
DATASET_OVERRIDE=""
SERVER_BIN="${REPO_ROOT}/target/release/certus-server-yaml"
# Certus-iouring needs the full-kernel-block build (scripts/build-certus-kernel-block.sh).
# It shares the default output path with the SPDK build, so one checkout holds only
# one of them at a time: point --iouring-server-bin at a second build to run both
# certus variants in one pass. Each variant refuses the other's build.
IOURING_SERVER_BIN="${IOURING_SERVER_BIN:-$SERVER_BIN}"
# llmd_fs_backend repo (for --rebuild of the SharedStorage image). Empty = auto:
# resolved after --model-fs is parsed, preferring <model-fs>/llm-d-kv-cache/...
# (where it lives on this host) with a $HOME fallback. Override via env.
FS_BACKEND_DIR="${FS_BACKEND_DIR:-}"

usage() {
    cat <<'EOF'
profile_all.sh — run the KV-offload benchmark variants and print one table.

Flags (all optional; defaults shown):
  --device-pci <DDDD:BB:DD.F>   NVMe PCIe addr of the SHARED drive group (repeatable).
                                Used for BOTH the RAID0/XFS FS backends (SharedStorage,
                                Tiered-CPU-FS) and Certus-SPDK (vfio/SPDK): the host is reconfigured onto this
                                group between the two phases via tools/configure-bench.sh, so
                                the storage backends compare on identical devices.
                                [default 0000:61:00.0 0000:62:00.0 0000:63:00.0 0000:64:00.0]
  --model-fs <dir>              Filesystem for HF cache + shmq podman store. [/mnt/certus1]
  --model <hf-id>               Model applied to all four variants.
                                [NousResearch/Meta-Llama-3-8B]
  --num-convs <n>               Conversations to replay. [450]
  --dataset <path>              Replay an arbitrary ShareGPT-format JSON on the
                               host (a list of {"id","conversations":[{"from",
                               "value"},...]}) instead of the baked/named set.
                               Mounted read-only into the client; DATASET_PATH
                               points at it, winning over the baked default. Pair
                               with --num-convs to set how many of its convs run
                               (else the sharegpt default, 450 at 12/12, caps it).
  --max-rounds <n>              Cap every backend at N rounds/turns (MAX_ROUNDS env).
                                0 = replay all 12 turns. [0]
  --output-tokens <n>          Generated tokens per turn (for uniform tok/s). [150]
  --max-model-len <n>          vLLM max model length. [8192]
  --max-num-seqs <n>           vLLM max concurrent sequences. [64]
  --gpu-mem-util <f>           vLLM GPU memory utilization. [0.90]
  --gpu-kv-gb <N>              Pin GPU KV cache to N GiB (absolute; vLLM
                               kv_cache_memory_bytes). Overrides the KV slice
                               of --gpu-mem-util; forces overflow to Certus tiers.
  --gpu <sel>                  CDI GPU selector (all | 0 | 0,1 | <uuid>). [all]
  --memory-tier-size <sz>      Certus-SPDK server DRAM pool (e.g. 32G). Wins over
                               --total-mem if both are given. [CERTUS_HUGEPAGES-3 G]
                               A space-separated list (e.g. "32G 64G 128G 512G")
                               triggers a DRAM-capacity sweep: each selected variant
                               runs at every size (outer=variant, inner=size) and an
                               HTML report with req/s + TTFT charts is generated.
                               Results land in <logdir>/sweep-<sz>/.
  --total-mem <GiB>            Derive the Certus-SPDK DRAM tier from total system
                               memory: tier = GiB − vLLM floor (${VLLM_MIN_RAM_GIB}G) − DPDK/SPDK
                               overhead (${DPDK_HUGEPAGE_OVERHEAD_GIB}G), clamped to the reserved 1G pool
                               (CERTUS_HUGEPAGES − ${DPDK_HUGEPAGE_OVERHEAD_GIB}G). Ignored if --memory-tier-size set.
  --evict-threshold <f>        Certus-SPDK DRAM->SSD demotion threshold. [0.6]
  --enforce-eager              Run vLLM in eager mode on ALL backends (no CUDA-graph
                               capture / torch.compile). Default off (graphs on),
                               matching vLLM's default; set this to keep the
                               variants comparable when profiling per-op transfers.
  --async                      Run every backend in async mode (one vLLM coroutine
                               per conversation, V1 AsyncLLM) instead of the default
                               synchronous batched-round loop. Shorthand for
                               --workload-mode async.
  --workload-mode <mode>       Execution model for all backends: batched (default)
                               or async. Forwarded as the WORKLOAD_MODE env var.
  --trace-offload              Wrap the connector in the generic TracingConnector
                               on the Certus-SPDK/shmq path; per-request block
                               counts land in offloading_trace_<pid>.jsonl under
                               <logdir>. Also emits worker submit_trace_<pid>.jsonl
                               (per-transfer submit counts) to verify them. [off]
  --no-trace-submit            With --trace-offload, skip the worker submit_trace
                               (keep only the scheduler offloading_trace). [on]
  --workload <name>            Named dataset workload for all backends, forwarded as
                               WORKLOAD_NAME. Empty (default) = the baked 450x12
                               dataset. "sharegpt" = the ShareGPT multi-turn workload
                               selected by human-turn count (--min-turns/--max-turns).
                               12/12 (default) = that baked 450x12 set; --min-turns 2
                               = the FULL 94,145-conv corpus (data/sharegpt/*.json,
                               mounted in, capped by --num-convs). Any other pair errors;
                               use an explicit DATASET_PATH instead.
                               "long-doc-qa" = synthetic long-document QA (a large
                               per-doc-unique prefix + follow-ups; KV-cache stress).
                               Shape via env LONGDOC_DOC_TOKENS / LONGDOC_QUESTIONS /
                               LONGDOC_NUM_DOCS / LONGDOC_SEED (defaults 4000/8/1000);
                               NUM_CONVS defaults to LONGDOC_NUM_DOCS. Big docs need a
                               matching --max-model-len.
                               "synth-multiturn" = the Claude-authored synthetic
                               multi-turn ShareGPT corpus baked into the image
                               (data/synth_multiturn.json.gz; ~1000 convs, mean-50
                               human turns — a heavy multi-turn KV working set for
                               offload stress). Self-contained (no mount/DATASET_HOST);
                               NUM_CONVS defaults to 1000.
                               "synthetic-agentic" = the inference-perf agentic
                               ReplayGraph DAG (tool loops, sub-agent fan-out, context
                               compaction). It is HTTP-only, so each backend is run in
                               SERVER mode: one vLLM serve (connector =
                               --kv-transfer-config arm, via ../synthetic-agentic/
                               serve_vllm.sh) driven by the inference-perf client
                               container. Backends map NoOffload/CPUOffload/
                               Tiered-CPU-FS/Certus-SPDK; SharedStorage is unsupported
                               (no serve_vllm arm) and SKIPs. The workload is defined by
                               ../synthetic-agentic/configs/synthetic_agentic.yaml (its
                               fixed seed = the fairness guarantee; num_sessions there,
                               NOT --num-convs). Needs the client image (--rebuild builds
                               it) and MAX_MODEL_LEN>8192 (defaults to 32768 here).
  --min-turns <n>              sharegpt: min human turns; 2 selects the full corpus (the
                               loader's >=2-turn floor; 1 = legacy alias), 12 the 450x12
                               subset; implies --workload sharegpt. synthetic-agentic:
                               min of the per-session turn range (turns_per_session),
                               any value. Forwarded as SHAREGPT_MIN_TURNS. [sharegpt 12; SA yaml 3]
  --max-turns <n>              sharegpt: max human turns, must match --min-turns (2 or 12);
                               implies --workload sharegpt. synthetic-agentic: max of the
                               per-session turn range (may differ from --min-turns). Empty
                               mirrors --min-turns. Forwarded as SHAREGPT_MAX_TURNS. [= --min-turns; SA yaml 8]
  --cpu-bytes <n>              CPU tier size in bytes — CPUOffload tier, and the
                               Tiered-CPU-FS PRIMARY tier (overflow spills to the FS tier). [16Gi]
  --dram <n>                   SharedStorage DRAM budget (DRAM env). [32Gi]
  --rebuild                    Force a fresh build of each bench image before its
                               run, EVEN IF the image already exists (this is how
                               you bake in updated drivers — a stale image is
                               otherwise reused as-is). Without it, a missing image
                               is SKIPPED. All images build via their Dockerfiles;
                               Tiered-CPU-FS reuses the CPUOffload image;
                               SharedStorage builds certus-sharedstorage
                               (needs FS_BACKEND_DIR).
  --vllm-version <x.y.z>       Pin the vLLM base-image version for ALL backends
                               (--build-arg VLLM_VERSION). Images are tagged
                               :vllm<x.y.z> so versions coexist. Implies the images
                               must be built at that version — pass --rebuild too (or
                               pre-build them). Tiered-CPU-FS needs the native
                               TieringOffloadingSpec (vLLM >= 0.23); use SharedStorage
                               on older. [default 0.26.0]
  --iouring-server-bin <path>  certus-server-yaml built with the full-kernel-block
                               profile, for certus-iouring. [target/release/certus-server-yaml]
  --only a,b                   Run only these variants.
  --skip a,b                   Skip these variants.
                               Names: nooffload, cpuoffload, certus-spdk, certus-iouring,
                               sharedstorage, tiered-cpu-fs. certus-iouring is opt-in: it
                               runs only when named in --only (needs io_uring enabled,
                               kernel.io_uring_disabled != 2).
  --logdir <dir>               Output dir. [<model-fs>/kvprofile-<runid>]
  --report-only                Run nothing; rebuild <logdir>/dram-sweep-report.html from the
                               sweep-<size>/ dirs already in --logdir (sizes and variants
                               are found automatically). e.g.
                                 profile_all.sh --report-only --logdir /path/to/sweep
  -h, --help                   This help.
EOF
}

# ── Arg parsing ─────────────────────────────────────────────────────────────
ORIG_ARGS=("$@")
while [[ $# -gt 0 ]]; do
    case "$1" in
        --device-pci)       DEVICE_PCI+=("$2"); shift 2;;
        --model-fs)         MODEL_FS="$2"; shift 2;;
        --model)            MODEL="$2"; shift 2;;
        --num-convs)        NUM_CONVS="$2"; shift 2;;
        --dataset)          DATASET_OVERRIDE="$2"; shift 2;;
        --max-rounds)       MAX_ROUNDS="$2"; shift 2;;
        --output-tokens)    OUTPUT_TOKENS="$2"; shift 2;;
        --max-model-len)    MAX_MODEL_LEN="$2"; shift 2;;
        --max-num-seqs)     MAX_NUM_SEQS="$2"; shift 2;;
        --gpu-mem-util)     GPU_MEM_UTIL="$2"; shift 2;;
        --gpu-kv-gb)        GPU_KV_GB="$2"; shift 2;;
        --gpu)              GPU="$2"; shift 2;;
        --memory-tier-size) MEM_TIER_SIZE="$2"; MEM_TIER_EXPLICIT=1; shift 2;;
        --total-mem)        TOTAL_MEM_GIB="$2"; shift 2;;
        --evict-threshold)  EVICT_THRESH="$2"; shift 2;;
        --cpu-bytes)        CPU_BYTES="$2"; shift 2;;
        --dram)             DRAM="$2"; shift 2;;
        --rebuild)          DO_REBUILD=1; shift;;
        --vllm-version)     VLLM_VERSION="$2"; shift 2;;
        --enforce-eager)    ENFORCE_EAGER=1; shift;;
        --async)            WORKLOAD_MODE=async; shift;;
        --workload-mode)    WORKLOAD_MODE="$2"; shift 2;;
        --trace-offload)    TRACE_OFFLOAD=1; shift;;
        --no-trace-submit)  TRACE_SUBMIT=0; shift;;
        --workload)         WORKLOAD_NAME="$2"; shift 2;;
        --min-turns)        SHAREGPT_MIN_TURNS="$2"; shift 2;;
        --max-turns)        SHAREGPT_MAX_TURNS="$2"; shift 2;;
        --iouring-server-bin) IOURING_SERVER_BIN="$2"; shift 2;;
        --only)             ONLY="$2"; shift 2;;
        --skip)             SKIP="$2"; shift 2;;
        --logdir)           LOGDIR="$2"; shift 2;;
        --report-only)      REPORT_ONLY=1; shift;;
        -h|--help)          usage; exit 0;;
        *) echo "error: unknown argument '$1'" >&2; usage >&2; exit 2;;
    esac
done

# --dataset override wins over the baked/named dataset: repoint DATASET_HOST at
# it (used by the preflight check and forwarded to run-bench.sh, which mounts it
# and sets DATASET_PATH). Fail fast if the file is missing rather than silently
# falling back to the baked set. warn() isn't defined yet here, so echo to stderr.
if [[ -n "$DATASET_OVERRIDE" ]]; then
    [[ -f "$DATASET_OVERRIDE" ]] || { echo "error: --dataset file not found: $DATASET_OVERRIDE" >&2; exit 2; }
    DATASET_HOST="$DATASET_OVERRIDE"
    [[ -z "$NUM_CONVS" ]] && echo "[profile] note: --dataset set without --num-convs; the sharegpt default conv count applies (450 at 12/12) and may cap your file" >&2
fi

# --min-turns/--max-turns only mean anything for the sharegpt workload, so
# supplying either without --workload implies it. Without this, turn flags alone
# leave WORKLOAD_NAME empty, workload_container_args() adds nothing, and every
# container falls back to its baked 450x12 DATASET_PATH — the "I asked for the
# full corpus and still got 450 convs" trap.
if [[ -z "$WORKLOAD_NAME" && ( -n "$SHAREGPT_MIN_TURNS" || -n "$SHAREGPT_MAX_TURNS" ) ]]; then
    WORKLOAD_NAME="sharegpt"
fi

# Only two sharegpt turn configs are prepared: 12/12 (450x12 subset) and 2/2
# (full corpus; the loader's own >=2-turn floor, so 1 is accepted as a legacy
# alias for 2). Reject anything else here, so the corpus bind-mount below (keyed
# on min-turns 1|2) can't pair with a bogus max and force an unvalidated
# DATASET_PATH. max-turns mirrors min-turns when unset, so --min-turns 2|12 alone
# is valid.
if [[ "$WORKLOAD_NAME" == "sharegpt" ]]; then
    _mn="${SHAREGPT_MIN_TURNS:-12}"; _mx="${SHAREGPT_MAX_TURNS:-$_mn}"
    if ! { [[ "$_mn" == "12" && "$_mx" == "12" ]] || \
           { [[ "$_mn" == "1" || "$_mn" == "2" ]] && [[ "$_mx" == "$_mn" ]]; }; }; then
        echo "error: --workload sharegpt accepts only 12/12 (the 450-conv subset)" >&2
        echo "       or 2/2 (the full 94,145-conv corpus; 1 also accepted); got min=${_mn} max=${_mx}." >&2
        echo "       Use an explicit DATASET_PATH for other turn counts." >&2
        exit 2
    fi
fi

# Default the conversation count from the turn config (mirrors
# run_multiturn_common._sharegpt_num_convs): 450 ONLY for the exactly-12/12
# subset, the whole corpus for every other turn config. Without this the
# hardcoded 450 default was forwarded as NUM_CONVS and — being the final override
# in resolve_workload — masked the corpus default, so --min-turns 2 still ran 450
# convs. An explicit --num-convs (NUM_CONVS non-empty) always wins.
if [[ -z "$NUM_CONVS" ]]; then
    if [[ "$WORKLOAD_NAME" == "synthetic-agentic" ]]; then
        # synthetic-agentic is driven by inference-perf in SERVER mode; its session
        # count lives in the workload YAML (data.synthetic_agentic.num_sessions) and
        # is set via SA_NUM_SESSIONS / NUM_SESSIONS, NOT the ShareGPT 450 default. An
        # explicit --num-convs N is honoured (mapped to SA_NUM_SESSIONS below); when
        # it is NOT passed, pin a neutral 0 here so nothing inherits the 450.
        NUM_CONVS=0
    elif [[ "$WORKLOAD_NAME" == "long-doc-qa" ]]; then
        # Draw the whole generated corpus; the workload's own default is
        # LONGDOC_NUM_DOCS (also 1000), and load_convs caps at NUM_CONVS. Kept as
        # a literal here (not read from the workload) so the sharegpt-shaped
        # defaulting below stays untouched for that workload.
        NUM_CONVS="${LONGDOC_NUM_DOCS:-1000}"
    elif [[ "$WORKLOAD_NAME" == "synth-multiturn" ]]; then
        # The synthetic multi-turn corpus is exactly 1000 convs; draw them all.
        # Pinned here (not left empty) so the 12/12 branch below can't cap it at
        # 450, and so an empty NUM_CONVS never reaches resolve_workload's int().
        NUM_CONVS=1000
    elif [[ "${SHAREGPT_MIN_TURNS:-12}" == "12" && "${SHAREGPT_MAX_TURNS:-${SHAREGPT_MIN_TURNS:-12}}" == "12" ]]; then
        NUM_CONVS=450     # exactly-12/12 subset
    else
        NUM_CONVS=94145   # everything else -> whole corpus (= _SHAREGPT_CORPUS_CONVS; load_convs caps here)
    fi
fi

# Reject unknown --only/--skip tokens up front. want() does substring-on-comma
# matching, so a typo (e.g. --only cpu, --only certus) silently selects nothing and
# that variant just never runs — fail loudly instead.
VALID_VARIANTS="nooffload cpuoffload certus-spdk certus-iouring sharedstorage tiered-cpu-fs"
for _list in "$ONLY" "$SKIP"; do
    [[ -z "$_list" ]] && continue
    IFS=',' read -ra _toks <<<"$_list"
    for _t in "${_toks[@]}"; do
        [[ -z "$_t" ]] && continue
        [[ " $VALID_VARIANTS " == *" $_t "* ]] || {
            echo "error: unknown variant '${_t}' in --only/--skip" >&2
            echo "       valid variants: ${VALID_VARIANTS// /, }" >&2
            exit 2
        }
    done
done

# ── Derived paths ─────────────────────────────────────────────────────────────
# HF cache defaults under the model-fs but is env-overridable (this host keeps
# the populated cache at ~/.cache/huggingface, not on the model-fs).
HF_CACHE="${HF_CACHE:-${MODEL_FS}/hf-cache}"
PODMAN_STORE="${MODEL_FS}/podman/storage"
PODMAN_RUNROOT="${MODEL_FS}/podman/run"
RUNID="$(date +%H%M%S 2>/dev/null || echo run)_$$"

# ── vLLM version pinning ──────────────────────────────────────────────────────
# When --vllm-version is set, all builds get --build-arg VLLM_VERSION and each
# untagged image name gets a :vllm<ver> tag so versions don't collide.
declare -a BUILD_ARGS=()
VER_LABEL=""
if [[ -n "$VLLM_VERSION" ]]; then
    BUILD_ARGS=(--build-arg "VLLM_VERSION=${VLLM_VERSION}")
    VER_LABEL="vllm${VLLM_VERSION}-"
    _tag=":vllm${VLLM_VERSION}"
    [[ "$IMG_NOOFFLOAD" != *:* ]] && IMG_NOOFFLOAD+="$_tag"
    [[ "$IMG_CPU"       != *:* ]] && IMG_CPU+="$_tag"
    [[ "$IMG_SHARED"    != *:* ]] && IMG_SHARED+="$_tag"
    [[ "$IMG_SHMQ"      != *:* ]] && IMG_SHMQ+="$_tag"
fi

[[ -z "$LOGDIR" ]] && LOGDIR="${MODEL_FS}/kvprofile-${VER_LABEL}${RUNID}"

# ── DRAM capacity sweep ──────────────────────────────────────────────────────
# When --memory-tier-size is a space-separated list, re-invoke ourselves once per
# (variant, size) pair — outer=variant (avoids host reconfiguration churn),
# inner=size — then generate an HTML report and exit.
if [[ $REPORT_ONLY -eq 1 ]]; then
    # Find the sweep sizes (sweep-<N>G dirs, numeric order) and the variants that
    # have results, so the report needs nothing but --logdir.
    [[ -d "$LOGDIR" ]] || { echo "error: --report-only needs an existing --logdir" >&2; exit 2; }
    MEM_TIER_SIZE="$(cd "$LOGDIR" && ls -d sweep-* 2>/dev/null | sed -n 's/^sweep-\([0-9][0-9]*[GgMmTt]\{0,1\}\)$/\1/p' | sort -n | tr '\n' ' ')"
    MEM_TIER_SIZE="${MEM_TIER_SIZE% }"
    [[ -n "$MEM_TIER_SIZE" ]] || { echo "error: no sweep-<size>/ dirs in ${LOGDIR}" >&2; exit 2; }
    if [[ -z "$ONLY" ]]; then
        ONLY="$(cd "$LOGDIR" && ls sweep-*/result-*.json 2>/dev/null | sed 's#.*/result-##; s#\.json$##' | sort -u | paste -sd, -)"
        ONLY="${ONLY:-certus-spdk}"
    fi
    # Header details come from the runs themselves, not this script's defaults.
    _first="$(cd "$LOGDIR" && ls sweep-*/results.json 2>/dev/null | head -1)"
    if [[ -n "$_first" ]]; then
        MODEL="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("model",""))' "$LOGDIR/$_first" 2>/dev/null)"
        NUM_CONVS="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1])).get("num_convs",""))' "$LOGDIR/$_first" 2>/dev/null)"
    fi
fi

read -ra _MTS_PARTS <<< "$MEM_TIER_SIZE"
if [[ ${#_MTS_PARTS[@]} -gt 1 || $REPORT_ONLY -eq 1 ]]; then
    mkdir -p "$LOGDIR"
    echo "[sweep] DRAM capacity sweep: sizes=${MEM_TIER_SIZE}"
    echo "[sweep] variants: ${ONLY:-all}"
    echo "[sweep] logdir:   ${LOGDIR}"
    echo ""

    # Determine variant list: honour --only, else default to certus-spdk
    if [[ -n "$ONLY" ]]; then
        IFS=',' read -ra _SWEEP_VARIANTS <<< "$ONLY"
    else
        _SWEEP_VARIANTS=(certus-spdk)
    fi

    # Build passthrough args: strip --memory-tier-size, --logdir, --only from ORIG_ARGS
    _PASS=()
    _skip_next=0
    for _a in "${ORIG_ARGS[@]}"; do
        if [[ $_skip_next -eq 1 ]]; then _skip_next=0; continue; fi
        case "$_a" in
            --memory-tier-size|--logdir|--only) _skip_next=1; continue ;;
        esac
        _PASS+=("$_a")
    done

    _SWEEP_FAILED=0
    [[ $REPORT_ONLY -eq 1 ]] && _SWEEP_VARIANTS_RUN=() || _SWEEP_VARIANTS_RUN=("${_SWEEP_VARIANTS[@]}")
    for _sv in "${_SWEEP_VARIANTS_RUN[@]}"; do
        echo "[sweep] ━━ variant: ${_sv} ━━"
        for _sz in "${_MTS_PARTS[@]}"; do
            _run_dir="${LOGDIR}/sweep-${_sz}"
            echo "[sweep] ── ${_sv} @ ${_sz} ──"
            "$0" --only "$_sv" --memory-tier-size "$_sz" --logdir "$_run_dir" \
                "${_PASS[@]}" || {
                    echo "[sweep] WARN: ${_sv} @ ${_sz} exited $? — continuing"
                    _SWEEP_FAILED=$((_SWEEP_FAILED + 1))
                }
            echo "[sweep]   → ${_run_dir}/"
            echo ""
        done
    done

    # Generate HTML report
    _REPORT="${LOGDIR}/dram-sweep-report.html"
    echo "[sweep] generating report → ${_REPORT}"
    _SIZES_STR="${_MTS_PARTS[*]}"
    _VARIANTS_STR="$(IFS=,; echo "${_SWEEP_VARIANTS[*]}")"
    python3 - "$LOGDIR" "$_SIZES_STR" "$_VARIANTS_STR" "$_REPORT" \
        "${WORKLOAD_NAME:-}" "${NUM_CONVS:-}" "${MAX_MODEL_LEN:-}" \
        "${LONGDOC_DOC_TOKENS:-}" "${LONGDOC_QUESTIONS:-}" \
        "${LONGDOC_NUM_DOCS:-}" "${LONGDOC_SEED:-}" \
        "${GPU:-}" "${TENSOR_PARALLEL_SIZE:-}" \
        "${MODEL:-}" << 'PYEOF'
import json, os, sys, math, re

sweep_dir = sys.argv[1]
raw_sizes = sys.argv[2].split()
variants_str = sys.argv[3]
report_path = sys.argv[4]
variants = [v.strip() for v in variants_str.split(",")]

workload_name  = sys.argv[5] or "default"
num_convs      = sys.argv[6] or "—"
max_model_len  = sys.argv[7] or "—"
doc_tokens     = sys.argv[8] or "—"
questions      = sys.argv[9] or "—"
num_docs       = sys.argv[10] or "—"
seed           = sys.argv[11] or "—"
gpu            = sys.argv[12] or "—"
tp             = sys.argv[13] or "—"
model          = sys.argv[14] or "—"
gpu_kv_gb      = "—"
output_tokens  = "—"

# ── Workload definition: from the runs themselves, not this script's flags ───
# The arguments above are this invocation's settings, which under --report-only
# are just script defaults. Prefer what the runs recorded: run-params.json
# (written by every run since it was added), else what the run logs show.
def _run_meta():
    for raw_sz in raw_sizes:
        rp = os.path.join(sweep_dir, f"sweep-{raw_sz}", "run-params.json")
        if os.path.isfile(rp):
            try:
                return json.load(open(rp)), "run-params.json"
            except (json.JSONDecodeError, OSError):
                pass
    meta = {}
    for raw_sz in raw_sizes:
        rd = os.path.join(sweep_dir, f"sweep-{raw_sz}")
        if not os.path.isdir(rd):
            continue
        convs, turns, first_prompt = set(), {}, None
        for lf in sorted(os.listdir(rd)):
            if not lf.endswith(".log"):
                continue
            try:
                lines = open(os.path.join(rd, lf), errors="replace").readlines()
            except OSError:
                continue
            for ln in lines:
                m = re.search(r"^\[run-bench\] workload=(\S+)", ln)
                if m: meta.setdefault("workload", m.group(1))
                m = re.search(r"^\[run-bench\] image=\S+ gpu=(\S+)", ln)
                if m: meta.setdefault("gpu", m.group(1))
                m = re.search(r"tensor_parallel_size=(\d+)", ln)
                if m: meta.setdefault("tp", m.group(1))
                m = re.search(r"^\[run\] num_convs=(\d+) max_model_len=(\d+) output_tokens=(\d+)", ln)
                if m:
                    meta.setdefault("num_convs", m.group(1))
                    meta.setdefault("max_model_len", m.group(2))
                    meta.setdefault("output_tokens", m.group(3))
                m = re.search(r"^\[run\] model=(\S+)", ln)
                if m: meta.setdefault("model", m.group(1))
                m = re.search(r"^\[run\] GPU_KV_GB=(\d+)", ln)
                if m: meta.setdefault("gpu_kv_gb", m.group(1))
                m = re.search(r"^\[turn\] conv=(\d+) turn=(\d+) prompt_toks=(\d+)", ln)
                if m:
                    c, t = int(m.group(1)), int(m.group(2))
                    convs.add(c)
                    turns[c] = max(turns.get(c, 0), t + 1)
                    if c == 0 and t == 0:
                        first_prompt = int(m.group(3))
        if meta:
            if meta.get("workload") == "long-doc-qa" and turns:
                # One conversation per document; questions = turns per conversation.
                meta.setdefault("longdoc_num_docs", str(len(convs)))
                meta.setdefault("longdoc_questions", str(max(turns.values())))
                if first_prompt:
                    meta.setdefault("longdoc_doc_tokens", f"~{first_prompt:,} (turn-1 prompt)")
            return meta, "run logs"
    return {}, None

_meta, _meta_src = _run_meta()
if _meta:
    def _pick(key, cur):
        v = _meta.get(key)
        return str(v) if v not in (None, "") else cur
    workload_name = _pick("workload", workload_name)
    model         = _pick("model", model)
    num_convs     = _pick("num_convs", num_convs)
    max_model_len = _pick("max_model_len", max_model_len)
    gpu           = _pick("gpu", gpu)
    tp            = _pick("tp", tp)
    gpu_kv_gb     = _pick("gpu_kv_gb", gpu_kv_gb)
    output_tokens = _pick("output_tokens", output_tokens)
    doc_tokens    = _pick("longdoc_doc_tokens", doc_tokens)
    questions     = _pick("longdoc_questions", questions)
    num_docs      = _pick("longdoc_num_docs", num_docs)
    seed          = _pick("longdoc_seed", seed)
gpu_model = _meta.get("gpu_model") or ""
gpu_model_src = ""
if not gpu_model:
    # Older runs did not record it. Ask this host, which is where --report-only
    # normally runs, and say so in the header.
    try:
        import subprocess
        sel = gpu.split(",")[0]
        sel = sel if sel.isdigit() else "0"
        out = subprocess.run(["nvidia-smi", "--query-gpu=index,name", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=15).stdout
        for ln in out.splitlines():
            idx, _, name = ln.partition(",")
            if idx.strip() == sel:
                gpu_model, gpu_model_src = name.strip(), " (queried when this report was built)"
                break
    except (OSError, subprocess.SubprocessError):
        pass
gpu_desc = f"{gpu} &middot; GPU model={gpu_model or '—'}{gpu_model_src}"
if workload_name == "default":
    workload_name = "sharegpt (default)"
longdoc_line = (f'<p class="sub">doc_tokens={doc_tokens} &middot; questions/doc={questions} '
                f'&middot; num_docs={num_docs} &middot; seed={seed}</p>'
                if workload_name == "long-doc-qa" else "")
meta_note = (f'<p class="sub">workload details from {_meta_src}</p>' if _meta_src
             else '<p class="sub">workload details from this invocation\'s flags</p>')

# Parse sizes: accept "32G", "32g", or bare "32" → always GiB int
dram_sizes = []
for s in raw_sizes:
    m = re.match(r'^(\d+)[Gg]?$', s)
    dram_sizes.append(int(m.group(1)) if m else int(s))

# ── Collect data ──────────────────────────────────────────────────────────────
rows = {}
for variant in variants:
    rows[variant] = []
    for raw_sz, gib in zip(raw_sizes, dram_sizes):
        run_dir = os.path.join(sweep_dir, f"sweep-{raw_sz}")
        point = {"dram_gib": gib, "req_per_s": None, "tok_per_s": None,
                 "wall_s": None, "gens": None, "rounds": None,
                 "ttft_p50_ms": None, "ttft_p95_ms": None, "ttft_p99_ms": None,
                 "ttft_p97_ms": None, "ttft_max_ms": None}

        slug = variant.lower()
        rfile = os.path.join(run_dir, f"result-{slug}.json")
        if os.path.isfile(rfile):
            try:
                d = json.load(open(rfile))
                wall = d.get("wall_s")
                gens = d.get("generations")
                tps = d.get("tokens_per_sec")
                if wall and gens and wall > 0:
                    point["req_per_s"] = gens / wall
                    point["wall_s"] = wall
                    point["gens"] = gens
                    point["rounds"] = d.get("rounds")
                if tps:
                    point["tok_per_s"] = tps
            except (json.JSONDecodeError, KeyError):
                pass

        hfile = os.path.join(run_dir, f"{slug}.histograms.json")
        if not os.path.isfile(hfile):
            for f in (os.listdir(run_dir) if os.path.isdir(run_dir) else []):
                if f.endswith(".histograms.json"):
                    hfile = os.path.join(run_dir, f)
                    break
        if os.path.isfile(hfile):
            try:
                hists = json.load(open(hfile))
                ttft = hists.get("vllm:time_to_first_token_seconds")
                if ttft:
                    buckets = ttft.get("buckets", {})
                    count = ttft.get("count", 0)
                    if count > 0:
                        def hist_pct(bkts, cnt, p):
                            target = p * cnt
                            def _le(k):
                                return float("inf") if k in ("+Inf","inf","Inf") else float(k)
                            for le in sorted(bkts, key=_le):
                                if bkts[le] >= target:
                                    return _le(le) if _le(le) != float("inf") else None
                            return None
                        p50 = hist_pct(buckets, count, 0.50)
                        p95 = hist_pct(buckets, count, 0.95)
                        if p50 is not None:
                            point["ttft_p50_ms"] = p50 * 1000
                        if p95 is not None:
                            point["ttft_p95_ms"] = p95 * 1000
            except (json.JSONDecodeError, KeyError):
                pass
        point["ttft_src"] = "histogram" if point["ttft_p50_ms"] is not None else "—"

        # Exact TTFT from the client log, preferred over the histogram, whose
        # buckets (…10, 20, 40 … 640, 2560 s) are far too coarse for runs with
        # a handful of requests. Newer clients print one "[turn] … ttft_s= …"
        # line per turn; older ones only the "[run] async turn latency:" summary,
        # which has an exact ttft_p50 but no TTFT tail, so p95 is left blank.
        ttfts, summ, turns = [], None, []
        for lf in sorted(os.listdir(run_dir)) if os.path.isdir(run_dir) else []:
            if not lf.endswith(".log"):
                continue
            try:
                for ln in open(os.path.join(run_dir, lf), errors="replace"):
                    if ln.startswith("[turn] "):
                        kv = dict(re.findall(r"(\w+)=(\S+)", ln))
                        try:
                            tt = float(kv["ttft_s"])
                        except (KeyError, ValueError):
                            continue
                        ttfts.append(tt)
                        try:
                            turns.append({"conv": int(kv["conv"]), "turn": int(kv["turn"]),
                                          "ttft": tt, "latency": float(kv.get("latency_s", tt)),
                                          "start": float(kv["start_s"]) if "start_s" in kv else None})
                        except (KeyError, ValueError):
                            pass
                    elif "[run] async turn latency:" in ln:
                        m = re.search(r"ttft_p50=([0-9.eE+-]+)", ln)
                        if m:
                            summ = float(m.group(1))
            except OSError:
                pass
        if ttfts:
            ttfts.sort()
            def _pct(vals, p):
                return vals[min(len(vals) - 1, int(p * len(vals)))]
            point["ttft_p50_ms"] = _pct(ttfts, 0.50) * 1000
            # Same nearest-rank rule as the client's summary line.
            point["ttft_p97_ms"] = _pct(ttfts, 0.97) * 1000
            point["ttft_p99_ms"] = _pct(ttfts, 0.99) * 1000
            point["ttft_max_ms"] = ttfts[-1] * 1000
            point["ttft_all_s"] = ttfts
            point["ttft_src"] = f"per-turn (n={len(ttfts)})"
        elif summ is not None:
            point["ttft_p50_ms"] = summ * 1000
            point["ttft_p95_ms"] = None
            point["ttft_src"] = "client summary (p50 only)"
        # Turn start times for the TTFT-over-time chart. Older clients did not
        # log start_s; turns within a conversation run back to back from t=0, so
        # a turn starts when the previous one ended (sum of earlier latencies).
        point["turns"] = []
        point["turn_start_src"] = "logged"
        by_conv = {}
        for t in turns:
            by_conv.setdefault(t["conv"], []).append(t)
        for c, ts in by_conv.items():
            ts.sort(key=lambda t: t["turn"])
            clock = 0.0
            for t in ts:
                if t["start"] is None:
                    t["start"] = clock
                    point["turn_start_src"] = "reconstructed from turn latencies"
                clock = t["start"] + t["latency"]
            point["turns"].extend(ts)

        # Hit / miss by tier, as a share of vLLM prefix-cache lookups (tokens).
        # vLLM splits lookups into GPU HBM hits (prefix_cache_hits) and external
        # = Certus hits (external_prefix_cache_hits); the rest miss and are
        # recomputed. Certus's own counters (certus-tier-hits.json, in blocks)
        # say which Certus tier served each hit, so the external share is split
        # in those proportions.
        point["tiers"] = None
        vtot = {}
        for lf in sorted(os.listdir(run_dir)) if os.path.isdir(run_dir) else []:
            if not lf.endswith(".log"):
                continue
            try:
                for ln in open(os.path.join(run_dir, lf), errors="replace"):
                    for k, v in re.findall(r"\b((?:external_)?prefix_cache_(?:hits|queries)_total)=([0-9]+)", ln):
                        vtot[k] = int(v)            # last value wins (cumulative)
            except OSError:
                pass
        q = vtot.get("prefix_cache_queries_total")
        if q:
            hbm = vtot.get("prefix_cache_hits_total", 0)
            ext = vtot.get("external_prefix_cache_hits_total", 0)
            t = {"lookups": q, "hbm": hbm, "ext": ext, "miss": max(q - hbm - ext, 0),
                 "dram": None, "ssd": None, "remote": None}
            tf = os.path.join(run_dir, "certus-tier-hits.json")
            if os.path.isfile(tf):
                try:
                    th = json.load(open(tf))
                    served = th.get("served") or 0
                    if served > 0:
                        for key in ("dram", "ssd", "remote"):
                            t[key] = ext * th.get(f"{key}_hits", 0) / served
                except (json.JSONDecodeError, OSError):
                    pass
            point["tiers"] = t

        rows[variant].append(point)

# ── SVG chart helpers ─────────────────────────────────────────────────────────
W, H = 680, 300
PAD_L, PAD_R, PAD_T, PAD_B = 64, 130, 20, 48

def fmt_num(v):
    if v is None: return "—"
    if v >= 1000: return f"{v:,.0f}"
    if v >= 10: return f"{v:.1f}"
    return f"{v:.2f}"

COLORS = ["var(--s1)", "var(--s2)", "var(--s3)", "var(--s4)"]

def line_chart(x_labels, series, x_title, y_title):
    pw = W - PAD_L - PAD_R
    ph = H - PAD_T - PAD_B
    all_vals = [v for _, _, vals, _ in series for v in vals if v is not None]
    if not all_vals:
        return '<p style="color:var(--muted)">No data</p>'
    y_max = max(all_vals) * 1.15
    y_min = 0
    def sx(i): return PAD_L + i * pw / max(len(x_labels) - 1, 1)
    def sy(v): return PAD_T + ph - (v - y_min) / max(y_max - y_min, 1e-9) * ph

    lines = [f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" '
             f'style="width:100%;max-width:{W}px;font:12px system-ui">']
    n_grid = 5
    for i in range(n_grid + 1):
        y = PAD_T + ph * i / n_grid
        v = y_max - (y_max - y_min) * i / n_grid
        lines.append(f'<line x1="{PAD_L}" y1="{y:.1f}" x2="{PAD_L+pw}" y2="{y:.1f}" '
                     f'stroke="var(--grid)" stroke-width="1"/>')
        lines.append(f'<text x="{PAD_L-8}" y="{y:.1f}" text-anchor="end" '
                     f'dominant-baseline="middle" fill="var(--muted)" font-size="11">'
                     f'{fmt_num(v)}</text>')
    for i, lbl in enumerate(x_labels):
        x = sx(i)
        lines.append(f'<text x="{x:.1f}" y="{H-6}" text-anchor="middle" '
                     f'fill="var(--muted)" font-size="11">{lbl}</text>')
        lines.append(f'<line x1="{x:.1f}" y1="{PAD_T}" x2="{x:.1f}" y2="{PAD_T+ph}" '
                     f'stroke="var(--grid)" stroke-width="0.5" stroke-dasharray="3,3"/>')
    lines.append(f'<text x="{PAD_L + pw/2}" y="{H+2}" text-anchor="middle" '
                 f'fill="var(--muted)" font-size="12">{x_title}</text>')
    end_labels = []
    for si, (name, color, vals, dash) in enumerate(series):
        pts = [(i, v) for i, v in enumerate(vals) if v is not None]
        if not pts: continue
        d = " ".join(f"{'M' if j==0 else 'L'}{sx(i):.1f},{sy(v):.1f}" for j,(i,v) in enumerate(pts))
        sd = f' stroke-dasharray="{dash}"' if dash else ""
        lines.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="2.5"{sd}/>')
        for i, v in pts:
            lines.append(f'<circle cx="{sx(i):.1f}" cy="{sy(v):.1f}" r="3.5" '
                         f'fill="{color}" stroke="var(--bg)" stroke-width="1.5"/>')
            tip = f"{name}: {fmt_num(v)}"
            lines.append(f'<circle cx="{sx(i):.1f}" cy="{sy(v):.1f}" r="12" '
                         f'fill="transparent" data-tip="{tip}"/>')
        last_v = pts[-1][1]
        end_labels.append((sy(last_v), name, color))
    end_labels.sort(key=lambda t: t[0])
    for i in range(1, len(end_labels)):
        if end_labels[i][0] - end_labels[i-1][0] < 14:
            end_labels[i] = (end_labels[i-1][0] + 14, end_labels[i][1], end_labels[i][2])
    for y, name, color in end_labels:
        lines.append(f'<text x="{PAD_L+pw+8}" y="{y:.1f}" dominant-baseline="middle" '
                     f'fill="{color}" font-size="11">{name}</text>')
    lines.append('</svg>')
    return "\n".join(lines)

def ttft_time_chart(turns):
    # TTFT of every turn against when it was submitted, one series per
    # conversation (= document for long-doc-qa). Linear y axis from 0.
    pts = [t for t in turns if t["ttft"] and t["ttft"] > 0 and t["start"] is not None]
    if not pts:
        return '<p style="color:var(--muted)">No per-turn data for this run.</p>'
    pw = W - PAD_L - PAD_R
    ph = H - PAD_T - PAD_B
    x_max = max(t["start"] for t in pts) * 1.03 or 1.0
    y_max = max(t["ttft"] for t in pts) * 1.08
    def sx(v): return PAD_L + v / x_max * pw
    def sy(v): return PAD_T + ph - v / y_max * ph

    out = [f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" '
           f'style="width:100%;max-width:{W}px;font:12px system-ui">']
    n_y = 5
    for i in range(n_y + 1):
        v = y_max * i / n_y
        y = sy(v)
        out.append(f'<line x1="{PAD_L}" y1="{y:.1f}" x2="{PAD_L+pw}" y2="{y:.1f}" '
                   f'stroke="var(--grid)" stroke-width="1"/>')
        out.append(f'<text x="{PAD_L-8}" y="{y:.1f}" text-anchor="end" dominant-baseline="middle" '
                   f'fill="var(--muted)" font-size="11">{v:,.0f}</text>')
    n_x = 5
    for i in range(n_x + 1):
        v = x_max * i / n_x
        x = sx(v)
        out.append(f'<text x="{x:.1f}" y="{H-6}" text-anchor="middle" fill="var(--muted)" '
                   f'font-size="11">{v:,.0f}</text>')
        out.append(f'<line x1="{x:.1f}" y1="{PAD_T}" x2="{x:.1f}" y2="{PAD_T+ph}" '
                   f'stroke="var(--grid)" stroke-width="0.5" stroke-dasharray="3,3"/>')
    out.append(f'<text x="{PAD_L + pw/2}" y="{H+2}" text-anchor="middle" fill="var(--muted)" '
               f'font-size="12">turn submitted (s since run start)</text>')
    out.append(f'<text x="14" y="{PAD_T + ph/2}" text-anchor="middle" fill="var(--muted)" '
               f'font-size="12" transform="rotate(-90 14 {PAD_T + ph/2})">TTFT (s)</text>')
    convs = sorted({t["conv"] for t in pts})
    legend = []
    for ci, c in enumerate(convs):
        color = COLORS[ci % len(COLORS)]
        ts = sorted((t for t in pts if t["conv"] == c), key=lambda t: t["start"])
        d = " ".join(f"{'M' if j == 0 else 'L'}{sx(t['start']):.1f},{sy(t['ttft']):.1f}"
                     for j, t in enumerate(ts))
        out.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="1.2" opacity="0.55"/>')
        r = 3.0 if len(ts) <= 60 else 2.0
        for t in ts:
            cx, cy = sx(t["start"]), sy(t["ttft"])
            out.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r}" fill="{color}" '
                       f'stroke="var(--bg)" stroke-width="1"/>')
            tip = f'doc {c}, question {t["turn"] + 1}: TTFT {t["ttft"]:.2f} s at {t["start"]:.0f} s'
            out.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="8" fill="transparent" data-tip="{tip}"/>')
        legend.append(f'<span class="key"><i style="background:{color}"></i>doc {c}</span>')
    out.append('</svg>')
    return "\n".join(out) + f'<div class="legend">{"".join(legend)}</div>'

# ── Build report ──────────────────────────────────────────────────────────────
x_labels = [str(s) for s in dram_sizes]

series1 = []
for vi, variant in enumerate(variants):
    vals = [p["req_per_s"] for p in rows[variant]]
    series1.append((variant, COLORS[vi % len(COLORS)], vals, ""))
chart1 = line_chart(x_labels, series1, "DRAM tier (GiB)", "Requests / sec")

series2 = []
for vi, variant in enumerate(variants):
    p50s = [p["ttft_p50_ms"] for p in rows[variant]]
    p97s = [p["ttft_p97_ms"] for p in rows[variant]]
    p99s = [p["ttft_p99_ms"] for p in rows[variant]]
    maxs = [p["ttft_max_ms"] for p in rows[variant]]
    c = COLORS[vi % len(COLORS)]
    def _s(vals): return [v / 1000 if v is not None else None for v in vals]
    series2.append((f"{variant} p50", c, _s(p50s), ""))
    series2.append((f"{variant} p97", c, _s(p97s), "8,3"))
    series2.append((f"{variant} p99", c, _s(p99s), "2,3"))
    series2.append((f"{variant} max", c, _s(maxs), "6,3,2,3"))
chart2 = line_chart(x_labels, series2, "DRAM tier (GiB)", "TTFT (s)")

def ttft_all_cell(p):
    vals = p.get("ttft_all_s")
    if vals:
        return ", ".join(f"{v:.2f}" for v in vals)
    if p.get("ttft_src", "").startswith("client summary"):
        return "not logged (run predates per-turn output; p50 only)"
    return "—"

table_rows = []
for variant in variants:
    for p in rows[variant]:
        table_rows.append(
            f'<tr><td>{variant}</td><td>{p["dram_gib"]}</td>'
            f'<td>{fmt_num(p["req_per_s"])}</td>'
            f'<td>{fmt_num(p["tok_per_s"])}</td>'
            f'<td>{fmt_num(p["ttft_p50_ms"] / 1000 if p["ttft_p50_ms"] is not None else None)}</td>'
            f'<td>{fmt_num(p["ttft_p97_ms"] / 1000 if p["ttft_p97_ms"] is not None else None)}</td>'
            f'<td>{fmt_num(p["ttft_p99_ms"] / 1000 if p["ttft_p99_ms"] is not None else None)}</td>'
            f'<td>{fmt_num(p["ttft_max_ms"] / 1000 if p["ttft_max_ms"] is not None else None)}</td>'
            f'<td>{ttft_all_cell(p)}</td>'
            f'<td>{fmt_num(p["wall_s"])}</td>'
            f'<td>{fmt_num(p["gens"])}</td></tr>')

TIER_KEYS = [("hbm", "GPU HBM", "var(--s1)"), ("dram", "Certus DRAM", "var(--s3)"),
             ("ssd", "Certus SSD", "var(--s4)"), ("remote", "Remote", "var(--s2)"),
             ("miss", "Miss", "var(--miss)")]

def tier_pct(t, key):
    if t is None:
        return None
    if key in ("dram", "ssd", "remote") and t[key] is None:
        return None
    return 100.0 * t[key] / t["lookups"]

tier_rows = []
for variant in variants:
    for p in rows[variant]:
        t = p.get("tiers")
        if t is None:
            tier_rows.append(f'<tr><td>{variant}</td><td>{p["dram_gib"]}</td>'
                             f'<td colspan="7">no prefix-cache counters in this run\'s log</td></tr>')
            continue
        cells, segs = [], []
        for key, label, color in TIER_KEYS:
            pct = tier_pct(t, key)
            if pct is None:
                # No Certus per-tier split for this run: show Certus as one share.
                cells.append('<td>—</td>')
                continue
            cells.append(f'<td>{pct:.1f}%</td>')
            if pct > 0:
                segs.append(f'<span style="width:{pct:.3f}%;background:{color}" '
                            f'data-tip="{label}: {pct:.1f}%"></span>')
        if t["dram"] is None and t["ext"]:
            pct = 100.0 * t["ext"] / t["lookups"]
            segs.insert(1, f'<span style="width:{pct:.3f}%;background:var(--muted)" '
                           f'data-tip="Certus (no DRAM/SSD split): {pct:.1f}%"></span>')
        tier_rows.append(
            f'<tr><td>{variant}</td><td>{p["dram_gib"]}</td>{"".join(cells)}'
            f'<td>{t["lookups"]:,}</td>'
            f'<td class="barcell"><div class="bar">{"".join(segs)}</div></td></tr>')

tier_legend = "".join(f'<span class="key"><i style="background:{c}"></i>{l}</span>'
                      for _, l, c in TIER_KEYS)

time_charts = []
for variant in variants:
    for p in rows[variant]:
        note = ""
        if p.get("turns") and p.get("turn_start_src") != "logged":
            note = ('<p class="note">Turn start times reconstructed from turn latencies '
                    '(this run did not log them).</p>')
        time_charts.append(f'<h3>{variant} &middot; {p["dram_gib"]} GiB DRAM tier</h3>'
                           f'{ttft_time_chart(p.get("turns") or [])}{note}')

html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DRAM Capacity Sweep</title>
<style>
:root {{
  --bg: #fcfcfb; --fg: #0b0b0b; --muted: #6b6b6b; --surface: #f4f4f2;
  --grid: #e0e0de; --border: #d8d8d4;
  --s1: #2a78d6; --s2: #eb6834; --s3: #1baf7a; --s4: #eda100;
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    --bg: #0d0d0d; --fg: #e8e8e8; --muted: #8a8a8a; --surface: #1a1a19;
    --grid: #2a2a28; --border: #333330;
    --s1: #3987e5; --s2: #d95926; --s3: #199e70; --s4: #c98500;
  }}
}}
:root[data-theme="dark"] {{
  --bg: #0d0d0d; --fg: #e8e8e8; --muted: #8a8a8a; --surface: #1a1a19;
  --grid: #2a2a28; --border: #333330;
  --s1: #3987e5; --s2: #d95926; --s3: #199e70; --s4: #c98500;
}}
body {{ background: var(--bg); color: var(--fg); font: 15px/1.5 system-ui, sans-serif;
       max-width: 820px; margin: 2rem auto; padding: 0 16px; }}
h1 {{ font-size: 1.4rem; margin: 0 0 0.3rem; }}
.sub {{ color: var(--muted); font-size: 0.9rem; margin-bottom: 1.5rem; }}
section {{ background: var(--surface); border: 1px solid var(--border);
           border-radius: 10px; padding: 1.2rem; margin-bottom: 1.2rem; }}
section h2 {{ font-size: 1rem; margin: 0 0 0.8rem; }}
section h3 {{ font-size: 0.9rem; font-weight: 600; margin: 1rem 0 0.3rem; color: var(--muted); }}
table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem;
         font-variant-numeric: tabular-nums; }}
th {{ text-align: left; padding: 6px 8px; border-bottom: 2px solid var(--border);
      color: var(--muted); font-weight: 600; }}
td {{ padding: 6px 8px; border-bottom: 1px solid var(--border); }}
:root {{ --miss: #b7b7b2; }}
@media (prefers-color-scheme: dark) {{ :root:not([data-theme="light"]) {{ --miss: #55554f; }} }}
.barcell {{ width: 34%; min-width: 120px; }}
.bar {{ display: flex; height: 14px; border-radius: 3px; overflow: hidden;
        background: var(--grid); }}
.bar span {{ display: block; height: 100%; }}
.legend {{ display: flex; flex-wrap: wrap; gap: 14px; font-size: 0.8rem;
           color: var(--muted); margin: 0.6rem 0 0; }}
.key i {{ display: inline-block; width: 10px; height: 10px; border-radius: 2px;
          margin-right: 5px; vertical-align: -1px; }}
.note {{ color: var(--muted); font-size: 0.8rem; margin: 0.6rem 0 0; }}
.scroll {{ overflow-x: auto; }}
#tip {{ display: none; position: fixed; background: var(--surface);
        border: 1px solid var(--border); border-radius: 6px; padding: 4px 10px;
        font: 12px/1.4 system-ui; white-space: pre; pointer-events: none;
        box-shadow: 0 2px 8px rgba(0,0,0,.15); z-index: 9; }}
</style>
</head>
<body>
<h1>DRAM Capacity Sweep</h1>
<p class="sub">workload={workload_name} &middot; model={model} &middot; TP={tp} &middot; GPU={gpu_desc}</p>
<p class="sub">num_convs={num_convs} &middot; max_model_len={max_model_len} &middot; output_tokens={output_tokens} &middot; GPU KV cache={gpu_kv_gb + " GiB" if gpu_kv_gb not in ("—", "") else "—"}</p>
{longdoc_line}
{meta_note}

<section>
<h2>Requests / sec vs DRAM tier</h2>
{chart1}
</section>

<section>
<h2>TTFT vs DRAM tier</h2>
{chart2}
</section>

<section>
<h2>TTFT over time, per document</h2>
{"".join(time_charts)}
</section>

<section>
<h2>Hit rate by tier</h2>
<div class="scroll"><table>
<tr><th>Variant</th><th>DRAM (GiB)</th><th>GPU HBM</th><th>Certus DRAM</th>
    <th>Certus SSD</th><th>Remote</th><th>Miss</th><th>Lookups</th><th>Split</th></tr>
{"".join(tier_rows)}
</table></div>
<div class="legend">{tier_legend}</div>
<p class="note">Share of vLLM prefix-cache lookups, counted in tokens. GPU HBM, Certus
(external) and miss come from vLLM's counters; Certus hits are split into DRAM, SSD and
remote using certus-server's own per-tier counts. Miss means the prefix was recomputed.</p>
</section>

<section>
<h2>Data</h2>
<table>
<tr><th>Variant</th><th>DRAM (GiB)</th><th>req/s</th><th>tok/s</th>
    <th>TTFT p50 (s)</th><th>TTFT p97 (s)</th><th>TTFT p99 (s)</th><th>TTFT max (s)</th><th>TTFT, every turn (s, sorted)</th><th>Wall (s)</th><th>Gens</th></tr>
{"".join(table_rows)}
</table>
</section>

<div id="tip"></div>
<script>
const tip=document.getElementById("tip");
document.addEventListener("mousemove",e=>{{
  const t=e.target.closest("[data-tip]");
  if(!t){{tip.style.display="none";return}}
  tip.textContent=t.dataset.tip;tip.style.display="block";
  let x=e.clientX+14,y=e.clientY+14;
  if(x+tip.offsetWidth>innerWidth)x=e.clientX-tip.offsetWidth-8;
  if(y+tip.offsetHeight>innerHeight)y=e.clientY-tip.offsetHeight-8;
  tip.style.left=x+"px";tip.style.top=y+"px";
}});
document.addEventListener("mouseleave",()=>tip.style.display="none",true);
</script>
</body>
</html>"""

with open(report_path, "w") as f:
    f.write(html)
print(f"[sweep] report written to {report_path}")
PYEOF

    echo ""
    echo "[sweep] === sweep complete ==="
    echo "[sweep] results: ${LOGDIR}/"
    echo "[sweep] report:  ${_REPORT}"
    [[ $_SWEEP_FAILED -gt 0 ]] && echo "[sweep] WARNING: ${_SWEEP_FAILED} run(s) failed"
    exit 0
fi

# Auto-resolve the fs-backend repo if not set: prefer the model-fs copy (this
# host keeps it at <model-fs>/llm-d-kv-cache/kv_connectors/llmd_fs_backend),
# fall back to $HOME.
if [[ -z "$FS_BACKEND_DIR" ]]; then
    if [[ -f "${MODEL_FS}/llm-d-kv-cache/kv_connectors/llmd_fs_backend/Dockerfile.wheel" ]]; then
        FS_BACKEND_DIR="${MODEL_FS}/llm-d-kv-cache/kv_connectors/llmd_fs_backend"
    else
        FS_BACKEND_DIR="$HOME/llm-d-kv-cache/kv_connectors/llmd_fs_backend"
    fi
fi

# ── Shared NVMe group + host reconfiguration ──────────────────────────────────
# All storage backends share ONE NVMe group. A device is either kernel-bound with
# XFS (SharedStorage) or vfio-bound for SPDK (Certus-SPDK) — never both at once —
# so the host is flipped between the two via tools/configure-bench.sh, in-run.
# Default group = configure-bench.sh's node-0 set. MEM_METHOD is left to that
# script's default (kernel; mem=32G is already active on this host, no reboot);
# forward it only if the caller set it.
if [[ ${#DEVICE_PCI[@]} -eq 0 ]]; then
    DEVICE_PCI=(0000:61:00.0 0000:62:00.0 0000:63:00.0 0000:64:00.0)
fi
NVME_BDFS="${DEVICE_PCI[*]}"
CONFIG_SH="${REPO_ROOT}/tools/configure-bench.sh"
HUGEPAGES_1G_TARGET="${CERTUS_HUGEPAGES:-16}"   # configure-bench.sh certus default
HUGEPAGES_1G_NODE="${RESOURCE_NUMA:-0}"
# The shared NVMe group ($NVME_BDFS) is reconfigured into a RAID0/XFS for
# SharedStorage and vfio for Certus-SPDK. The RAID's device/mount/label are chosen
# automatically (no flags) so they can never collide with another array on the host
# — e.g. a separate persistent model-fs RAID at /dev/md0 // /mnt/fs-backend-bench:
#   device — reuse whatever is already mounted at the SharedStorage mountpoint (a
#            leftover from an interrupted run), else the lowest /dev/mdN that does
#            not yet exist (md0 taken by model-fs -> md1, and so on);
#   mount  — a dedicated SharedStorage mountpoint nothing else uses;
#   label  — a distinct XFS label.
# certus' teardown_raid_if_active acts on these same values (forwarded below), so it
# only ever stops the shared-group RAID — never the model-fs array.
SHARED_FS="/mnt/fs-backend-bench"  # host-local (ru10): match configure-bench default MOUNT_POINT; no model-fs array here to collide with
SS_XFS_LABEL="fs-bench"  # host-local (ru10): matches the label already on nvme0n1
# Reuse an EXISTING md array only if one is mounted at the exact SharedStorage
# mountpoint. Note: NO --target here. `findmnt --target <dir>` resolves the mount
# that *contains* <dir>, walking UP to the parent when <dir> itself isn't a mount —
# so when $SHARED_FS is unmounted (e.g. the drives are on vfio for the certus phase)
# it returned the ROOT device /dev/mapper/rhel-root, which then became mdadm's array
# node (MD_DEVICE=/dev/rhel-root) — creating a RAID over the live root device node.
# Plain `findmnt <mountpoint>` matches only an exact mountpoint (empty otherwise).
DISK_DEV="$(findmnt -no SOURCE "$SHARED_FS" 2>/dev/null | xargs -r basename)"
# Accept only a real md array; otherwise pick the lowest free /dev/mdN
# (md0 is the persistent model-fs array -> md1, and so on). This picks the ARRAY
# NODE that reconfigure creates for RAID0 (2+ drives) — see MD_DEVICE below.
if [[ "$DISK_DEV" != md* ]]; then
    _n=0; while [[ -e "/dev/md${_n}" ]]; do _n=$((_n + 1)); done; DISK_DEV="md${_n}"
fi

# The IO-stats device (for the runner's /sys/block/<dev>/stat snapshots) is the
# REAL backing device of the mounted shared group: nvme0n1 for a SINGLE drive
# (no array — configure-bench formats the bare device), mdN for RAID0. It is only
# knowable AFTER reconfigure mounts $SHARED_FS (before that the drives may be on
# vfio for the certus phase), so resolve it live at container-launch time. Falls
# back to the array-node guess above if the mount can't be read. Without this a
# single-drive run would hand the container a nonexistent md node and record no
# fs-tier IO. Exact mountpoint match (no --target) — see the walk-up note above.
iostat_dev() {
    local d
    d="$(findmnt -no SOURCE "$SHARED_FS" 2>/dev/null | xargs -r basename)"
    [[ -n "$d" ]] && printf '%s' "$d" || printf '%s' "$DISK_DEV"
}

# Reconfigure the shared NVMe group for a phase via tools/configure-bench.sh.
#   sharedstorage -> kernel nvme + RAID0/XFS at $SHARED_FS
#   certus        -> vfio-pci + 1G hugepages (SPDK)
#   certus-kernel -> kernel nvme (raw, no RAID) + 1G hugepages (io_uring build)
# Runtime-only; configure-bench.sh never reboots. Output tee'd for audit. Assumes
# sudo was already cached (see preflight). Returns configure-bench.sh's exit code.
reconfigure() {  # mode
    local mode="$1"
    local f="${LOGDIR}/reconfigure-${mode}.log"
    # The 1G hugepage BOOT reservation is global host state and must satisfy the
    # most-demanding selected variant. Certus-SPDK needs CERTUS_HUGEPAGES reserved
    # at boot; SharedStorage needs none and normally sets hugepages=0. But in a
    # combined run the phases go certus -> free -> sharedstorage, so letting the
    # sharedstorage phase write 0 clobbers the reservation the certus phase just
    # set — and the required "reboot once and re-run" can then never get its pool
    # (it re-skips and re-writes 0, forever). Pin the sharedstorage phase's boot
    # count to CERTUS_HUGEPAGES whenever certus-spdk is also selected; its runtime
    # pages are still released (free_1g_hugepages) so SharedStorage's RAM is fair.
    local hp_env=()
    if [[ "$mode" == "sharedstorage" ]] && { want certus-spdk || want certus-iouring; }; then
        hp_env=(SS_HUGEPAGES="${CERTUS_HUGEPAGES:-16}")
    fi
    log "reconfigure host -> ${mode} on [${NVME_BDFS}] (see reconfigure-${mode}.log)"
    sudo env \
        NVME_BDFS="$NVME_BDFS" \
        MD_DEVICE="/dev/${DISK_DEV}" \
        MOUNT_POINT="$SHARED_FS" \
        XFS_LABEL="$SS_XFS_LABEL" \
        ${MEM_METHOD:+MEM_METHOD="$MEM_METHOD"} \
        ${CERTUS_HUGEPAGES:+CERTUS_HUGEPAGES="$CERTUS_HUGEPAGES"} \
        "${hp_env[@]}" \
        ${RESOURCE_NUMA:+RESOURCE_NUMA="$RESOURCE_NUMA"} \
        "$CONFIG_SH" "$mode" > "$f" 2>&1
}

# Release the boot-reserved 1G hugepages back to normal RAM (runtime; no reboot).
# Only Certus-SPDK needs the pool, so once it has run we free the ~16 GiB so the
# host-RAM backends (CPUOffload) and page cache aren't starved under mem=32G. Safe
# after stop_server; pages still held by a live process simply won't drop to 0.
free_1g_hugepages() {
    log "releasing 1G hugepages -> RAM (post Certus; see free-hugepages.log)"
    sudo bash -c '
        for f in /sys/devices/system/node/node*/hugepages/hugepages-1048576kB/nr_hugepages; do
            [ -w "$f" ] && echo 0 > "$f"
        done
        awk "/HugePages_Total/ && \$2!=0 {print \"WARN: \" \$2 \" hugepages still reserved (held by a process?)\"}" /proc/meminfo
    ' > "${LOGDIR}/free-hugepages.log" 2>&1 || warn "free_1g_hugepages: see free-hugepages.log"
}

# ── Result accumulation (parallel arrays keyed by index) ──────────────────────
declare -a R_VARIANT=() R_STATUS=() R_WALL=() R_ROUNDS=() R_GENS=() R_TPS=() R_NATIVE=() R_REASON=() R_LOG=()

log()  { echo "[profile] $*"; }
warn() { echo "[profile] WARN: $*" >&2; }

# ── Derive the Certus DRAM tier from total system memory (--total-mem) ─────────
# tier = total − vLLM RAM floor − DPDK/SPDK overhead, clamped to the reserved 1G
# hugepage pool (the tier is a single spdk_zmalloc from that pool, so it can't
# exceed CERTUS_HUGEPAGES − DPDK_HUGEPAGE_OVERHEAD_GIB regardless of total RAM).
# An explicit --memory-tier-size always wins.
if [[ -n "$TOTAL_MEM_GIB" ]]; then
    if ! [[ "$TOTAL_MEM_GIB" =~ ^[0-9]+$ ]]; then
        echo "error: --total-mem expects an integer GiB (got '${TOTAL_MEM_GIB}')" >&2; exit 2
    fi
    # Reject values larger than the RAM physically present. MemTotal runs a bit
    # below nominal (firmware/kernel reserve), so round it up to the next 4 GiB
    # to recover the installed size before comparing — 29.6G MemTotal -> 32G.
    _memtotal_kib=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null)
    if [[ -n "$_memtotal_kib" ]]; then
        _phys_gib=$(( _memtotal_kib / 1048576 ))
        _phys_installed=$(( ( (_phys_gib + 3) / 4 ) * 4 ))   # round up to 4 GiB
        if [[ $TOTAL_MEM_GIB -gt $_phys_installed ]]; then
            echo "error: --total-mem ${TOTAL_MEM_GIB}G exceeds physical RAM" \
                 "(MemTotal ${_phys_gib}G, ~${_phys_installed}G installed)" >&2
            exit 2
        fi
    fi
    if [[ "$MEM_TIER_EXPLICIT" -eq 1 ]]; then
        warn "--total-mem ignored: --memory-tier-size ${MEM_TIER_SIZE} was given explicitly"
    else
        _overhead=$(( VLLM_MIN_RAM_GIB + DPDK_HUGEPAGE_OVERHEAD_GIB ))
        _derived=$(( TOTAL_MEM_GIB - _overhead ))
        if [[ $_derived -le 0 ]]; then
            echo "error: --total-mem ${TOTAL_MEM_GIB}G leaves no room for a DRAM tier after" \
                 "vLLM ${VLLM_MIN_RAM_GIB}G + DPDK/SPDK ${DPDK_HUGEPAGE_OVERHEAD_GIB}G = ${_overhead}G" >&2
            exit 2
        fi
        # Size the hugepage pool the same way configure-bench.sh does — reserve
        # everything above the vLLM floor, capped just under the DPDK single-alloc
        # ceiling — unless CERTUS_HUGEPAGES pins it explicitly. Deriving from the
        # same total means the pool exactly fits the tier (no clamp); an explicit,
        # smaller pool still clamps the tier down to what actually fits.
        if [[ -n "${CERTUS_HUGEPAGES:-}" ]]; then
            _pool=$CERTUS_HUGEPAGES
        else
            _pool=$(( TOTAL_MEM_GIB - VLLM_MIN_RAM_GIB ))
            (( _pool > DPDK_MEMSEG_LIST_GIB - 1 )) && _pool=$(( DPDK_MEMSEG_LIST_GIB - 1 ))
            (( _pool < 0 )) && _pool=0
            # Propagate the derived pool so it actually gets reserved. Without this
            # --total-mem only resized the tier: HUGEPAGES_1G_TARGET, the pre-start
            # preflight, and the reconfigure hand-off (all keyed on CERTUS_HUGEPAGES)
            # stayed at the 16-page default, so a 45G tier was aimed at a 16-page
            # pool → spdk_zmalloc fails every time.
            CERTUS_HUGEPAGES=$_pool
        fi
        # HUGEPAGES_1G_TARGET was captured from CERTUS_HUGEPAGES above (before this
        # block ran); re-sync it so the pre-start preflight checks the derived pool.
        HUGEPAGES_1G_TARGET="$CERTUS_HUGEPAGES"
        _ceiling=$(( _pool - DPDK_HUGEPAGE_OVERHEAD_GIB ))
        if [[ $_derived -gt $_ceiling ]]; then
            warn "--total-mem implies a ${_derived}G tier, but the reserved 1G pool caps it at" \
                 "${_ceiling}G (CERTUS_HUGEPAGES=${_pool} − ${DPDK_HUGEPAGE_OVERHEAD_GIB}G DPDK). Clamping;" \
                 "raise CERTUS_HUGEPAGES and reboot for a larger tier."
            _derived=$_ceiling
        fi
        MEM_TIER_SIZE="${_derived}G"
        log "Certus DRAM tier ${MEM_TIER_SIZE} derived from --total-mem ${TOTAL_MEM_GIB}G" \
            "(− vLLM ${VLLM_MIN_RAM_GIB}G − DPDK/SPDK ${DPDK_HUGEPAGE_OVERHEAD_GIB}G)"
    fi
fi

# Selection helpers
want() {
    local v="$1"
    # certus-iouring needs a separate server build and io_uring enabled on the host,
    # so a plain run (no --only) keeps the established variant set.
    if [[ "$v" == "certus-iouring" && -z "$ONLY" ]]; then return 1; fi
    if [[ -n "$ONLY" ]]; then [[ ",$ONLY," == *",$v,"* ]] || return 1; fi
    if [[ -n "$SKIP" ]]; then [[ ",$SKIP," == *",$v,"* ]] && return 1; fi
    return 0
}

# Emit "null" for an empty/"null" numeric field, else the raw value (JSON literal).
_num_or_null() { local v="$1"; { [[ -z "$v" || "$v" == "null" ]] && echo null; } || echo "$v"; }

# Print one variant's JSON object (args in record() order). Shared by the per-variant
# result files and the aggregate results.json so both stay byte-for-byte consistent.
variant_json() {  # variant status wall rounds gens tps native reason log
    printf '{"variant": "%s", "status": "%s", "wall_s": %s, "rounds": %s, "generations": %s, "tokens_per_sec": %s, "native_metric": %s, "reason": "%s", "log": "%s"}' \
        "$1" "$2" "$(_num_or_null "$3")" "$(_num_or_null "$4")" "$(_num_or_null "$5")" \
        "$(_num_or_null "$6")" "$(_num_or_null "$7")" "${8//\"/\\\"}" "$9"
}

record() {  # variant status wall rounds gens tps native reason log
    R_VARIANT+=("$1"); R_STATUS+=("$2"); R_WALL+=("$3"); R_ROUNDS+=("$4")
    R_GENS+=("$5"); R_TPS+=("$6"); R_NATIVE+=("$7"); R_REASON+=("$8"); R_LOG+=("$9")
    # Flush this variant's result to its own file the instant it finishes, so a later
    # crash (or a --only subset run) can never lose an already-completed backend. The
    # aggregate results.json is still written at the end from the in-memory arrays.
    if [[ -n "${LOGDIR:-}" && -d "${LOGDIR:-}" ]]; then
        local slug; slug="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
        variant_json "$@" > "${LOGDIR}/result-${slug}.json"
    fi
}

# Parse a driver log; echoes "wall|gens|rounds|native|tps".
parse_log() {
    local f="$1" wall gens rounds native tps
    wall="$(grep -oE '(wall|elapsed)=[0-9.]+' "$f" 2>/dev/null | tail -1 | cut -d= -f2)"
    gens="$(grep -oE 'generations=[0-9]+' "$f" 2>/dev/null | tail -1 | cut -d= -f2)"
    rounds="$(grep -oE 'rounds=[0-9]+' "$f" 2>/dev/null | tail -1 | cut -d= -f2)"
    # Native throughput line differs per driver: "tok/s=V" or "(V gen/s)".
    native="$(grep -oE 'tok/s=[0-9.]+' "$f" 2>/dev/null | tail -1 | cut -d= -f2)"
    [[ -z "$native" ]] && native="$(grep -oE '\(([0-9.]+) gen/s\)' "$f" 2>/dev/null | tail -1 | grep -oE '[0-9.]+')"
    tps=""
    if [[ -n "$wall" && -n "$gens" ]]; then
        tps="$(awk -v g="$gens" -v t="$OUTPUT_TOKENS" -v w="$wall" 'BEGIN{ if(w>0) printf "%.0f", g*t/w; }')"
    fi
    echo "${wall}|${gens}|${rounds}|${native}|${tps}"
}

# Surface the vLLM latency-histogram capture into ONE common place per run,
# regardless of workload or path. Every backend deposits the SAME [prom] hist /
# [prom] histjson lines into its variant log — the in-process drivers
# (run_multiturn_*/run_fs_bench, via common.prom_histograms) and the serve-mode
# scraper (synthetic-agentic/scrape_prom.py) alike — so this just lifts them out
# of the per-variant log into a per-variant JSON plus a combined, human-readable
# table in the logdir. Best-effort: a variant with no histograms (CAPTURE_METRICS=0,
# a skip, or an early failure) contributes nothing.
fold_histograms() {  # variant logfile
    local variant="$1" f="$2"
    [[ -f "$f" ]] || return 0
    local jline
    jline="$(grep -F '[prom] histjson ' "$f" 2>/dev/null | tail -1)"
    [[ -n "$jline" ]] && printf '%s\n' "${jline#*histjson }" > "${LOGDIR}/${variant}.histograms.json"
    local sline
    while IFS= read -r sline; do
        [[ -n "$sline" ]] && printf '%-16s %s\n' "$variant" "${sline#*\[prom\] hist }" \
            >> "${LOGDIR}/latency_histograms.txt"
    done < <(grep -F '[prom] hist ' "$f" 2>/dev/null)
}

finish_variant() {  # variant rc logfile
    local variant="$1" rc="$2" f="$3"
    gpu_mark end "$variant"
    local parsed wall gens rounds native tps
    parsed="$(parse_log "$f")"
    IFS='|' read -r wall gens rounds native tps <<<"$parsed"
    fold_histograms "$variant" "$f"
    if [[ "$rc" -eq 0 && -n "$tps" ]]; then
        record "$variant" "OK" "$wall" "$rounds" "$gens" "$tps" "$native" "" "$f"
        log "$variant OK: wall=${wall}s rounds=${rounds} gens=${gens} tokens/s=${tps}"
    else
        record "$variant" "FAILED" "$wall" "$rounds" "$gens" "$tps" "$native" "exit=$rc (see $(basename "$f"))" "$f"
        warn "$variant FAILED (exit=$rc); see $f"
    fi
}

# ── Preflight & environment ───────────────────────────────────────────────────
log "run id ${RUNID}"
log "model=${MODEL} num_convs=${NUM_CONVS} output_tokens=${OUTPUT_TOKENS}"
log "logdir=${LOGDIR}"
mkdir -p "$LOGDIR" "$HF_CACHE" || { echo "error: cannot create logdir/HF cache" >&2; exit 1; }

# Record the workload definition next to the results, so a report built later
# (e.g. --report-only) describes what actually ran instead of this script's
# defaults. Long-doc parameters only ever existed as env vars before this.
# GPU model: the selected GPU's name (first index when GPU is a list or "all").
_gsel="${GPU%%,*}"; [[ "$_gsel" =~ ^[0-9]+$ ]] || _gsel=0
GPU_MODEL="$(nvidia-smi --query-gpu=index,name --format=csv,noheader 2>/dev/null \
    | awk -F', *' -v i="$_gsel" '$1==i{print $2; exit}')"
python3 - "${LOGDIR}/run-params.json" <<PARAMS_EOF || warn "could not write run-params.json"
import json, sys
p = {
    "workload": "${WORKLOAD_NAME:-}", "model": "${MODEL}", "vllm_version": "${VLLM_VERSION}",
    "num_convs": "${NUM_CONVS:-}", "max_model_len": "${MAX_MODEL_LEN}",
    "output_tokens": "${OUTPUT_TOKENS}", "gpu": "${GPU}", "gpu_model": "${GPU_MODEL:-}",
    "tp": "${TENSOR_PARALLEL_SIZE}",
    "gpu_kv_gb": "${GPU_KV_GB:-}", "memory_tier_size": "${MEM_TIER_SIZE:-}",
    "workload_mode": "${WORKLOAD_MODE:-}",
    "longdoc_doc_tokens": "${LONGDOC_DOC_TOKENS:-}", "longdoc_questions": "${LONGDOC_QUESTIONS:-}",
    "longdoc_num_docs": "${LONGDOC_NUM_DOCS:-}", "longdoc_seed": "${LONGDOC_SEED:-}",
}
json.dump(p, open(sys.argv[1], "w"), indent=1)
PARAMS_EOF

# Reconfiguring the shared NVMe group (RAID0/XFS <-> vfio/hugepages) needs root.
# Cache the sudo credential ONCE, up front — before any long-running work — but
# only when a storage backend is actually selected.
if want sharedstorage || want tiered-cpu-fs || want certus-spdk || want certus-iouring; then
    log "shared NVMe group for storage backends: [${NVME_BDFS}]"
    # Fail fast on a mistyped or absent PCI address: every device in the group must
    # exist in sysfs. Otherwise a bad BDF (e.g. a dropped domain digit, 000:61:00.0
    # instead of 0000:61:00.0) aborts configure-bench.sh deep inside its rebind loop
    # with a cryptic driver_override ENOENT, skipping the storage backend after work
    # has already been spent on the others.
    missing=()
    for bdf in "${DEVICE_PCI[@]}"; do
        [[ -e "/sys/bus/pci/devices/${bdf}" ]] || missing+=("$bdf")
    done
    if (( ${#missing[@]} )); then
        echo "error: NVMe device(s) not present on this host: ${missing[*]}" >&2
        echo "       checked /sys/bus/pci/devices/<bdf>; each --device-pci must be a full" >&2
        echo "       PCI address DDDD:BB:DD.F with a four-digit domain (e.g. 0000:61:00.0)." >&2
        echo "       NVMe controllers present on this host:" >&2
        for d in /sys/bus/pci/devices/*; do
            [[ "$(cat "$d/class" 2>/dev/null)" == 0x0108* ]] && echo "         $(basename "$d")" >&2
        done
        exit 1
    fi
    # Confirm we can sudo. `sudo -n true` succeeds without a tty when sudo is
    # passwordless/NOPASSWD or already cached, so the whole run works headless
    # (background, no controlling terminal). Only when that fails do we fall back
    # to interactive `sudo -v`, which prompts once up front on hosts that require
    # a password (and have a tty to type it into).
    if ! sudo -n true 2>/dev/null && ! sudo -v; then
        echo "error: sudo is required to reconfigure the NVMe group via ${CONFIG_SH}" >&2
        exit 1
    fi
fi

if [[ ! -f "$DATASET_HOST" ]]; then
    warn "dataset $DATASET_HOST not found on host (images bake their own copy; container runs are unaffected)"
fi

# Reap stale bench containers (the earlier GPU-pin foot-gun). Match on IMAGE, not
# just NAME: a bench container started without --name gets a random name (e.g.
# "inspiring_swartz") that a name-only pattern misses, yet it still pins the GPU.
# rm -f stops the container, releasing its GPU memory. Runs BEFORE the GPU-free
# check below so that check only flags usage we did not just clear.
reap() {
    local names ids
    names="$(command podman ps -a --format '{{.ID}} {{.Names}} {{.Image}}' 2>/dev/null | grep -E 'certus-(offload|sharedstorage)' | awk '{print $1}')"
    if [[ -n "$names" ]]; then
        warn "reaping stale bench containers: $(echo "$names" | tr '\n' ' ')"
        echo "$names" | xargs -r command podman rm -f >/dev/null 2>&1
    fi
    # Same for the shmq store.
    ids="$(command podman --root "$PODMAN_STORE" --runroot "$PODMAN_RUNROOT" ps -a --format '{{.ID}} {{.Names}} {{.Image}}' 2>/dev/null | grep -E 'certus-shmq-connector' | awk '{print $1}')"
    [[ -n "$ids" ]] && echo "$ids" | xargs -r command podman --root "$PODMAN_STORE" --runroot "$PODMAN_RUNROOT" rm -f >/dev/null 2>&1
}
reap

# ── nvidia-smi resolution ──
# On nodes with a containerized NVIDIA driver (GPU-operator under
# /run/nvidia/driver), the host often has no working nvidia-smi on PATH: the
# driver's own binary can't resolve libnvidia-ml against the host RHCOS libc,
# and a driver-version roll silently wipes whatever host symlink used to work
# — which is exactly how GPU telemetry vanishes from a run. Resolve a working
# invocation ONCE here. NVSMI is an array so it can carry a loader prefix; call
# it as "${NVSMI[@]}" <args>. have_nvidia_smi replaces the old `command -v`
# guards. Validated with `-L` so a broken on-PATH nvidia-smi is rejected in
# favour of the container fallback.
NVSMI=()
_resolve_nvidia_smi() {
    # 1) A working nvidia-smi already on PATH (host install, or the ru10
    #    /var/home/core/bin wrapper).
    if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then
        NVSMI=(nvidia-smi); return 0
    fi
    # 2) Containerized driver: run its nvidia-smi via its OWN dynamic loader and
    #    lib path so every symbol resolves consistently (no chroot, no sudo, no
    #    copied libs). Tracks the stable /run/nvidia/driver mount, so it survives
    #    GPU-operator driver upgrades.
    local drv=/run/nvidia/driver
    local ldr="$drv/usr/lib64/ld-linux-x86-64.so.2"
    local smi="$drv/usr/bin/nvidia-smi"
    if [[ -x "$ldr" && -x "$smi" ]] \
       && "$ldr" --library-path "$drv/usr/lib64" "$smi" -L >/dev/null 2>&1; then
        NVSMI=("$ldr" --library-path "$drv/usr/lib64" "$smi"); return 0
    fi
    NVSMI=(); return 1
}
have_nvidia_smi() { [[ ${#NVSMI[@]} -gt 0 ]]; }
_resolve_nvidia_smi || true

# GPU-free check — after reaping our own stale containers, so it only flags usage
# from a foreign process (which we must not kill). Informational: warns, does not
# abort — the benchmark may still fit, or the user may want to intervene.
if have_nvidia_smi; then
    used="$("${NVSMI[@]}" --query-gpu=memory.used --format=csv,noheader,nounits 2>/dev/null | sort -rn | head -1)"
    if [[ -n "$used" && "$used" -gt 1024 ]]; then
        warn "a GPU still has ${used} MiB in use after reaping bench containers — a foreign process may starve the benchmark"
    fi
else
    warn "nvidia-smi not found — cannot verify GPU availability"
fi

# ── Pin GPU clocks for stable cross-backend timing ──
# The A30/A100 auto-boost clock drifts with temperature and power draw across
# back-to-back runs, so generation throughput (and thus wall time) wanders even
# on byte-identical work — measured ~12% wall spread on repeat Certus-SPDK runs,
# larger than the backend differences we're trying to measure. Lock every GPU to
# its OWN max SM clock (queried per host, never hardcoded) and enable persistence
# mode so all four backends see the same clock. Applies host-wide (the bench uses
# GPU=all). Needs root; this is a stability knob, so warn-and-continue if we can't
# — and always reset to auto-boost on exit (see the EXIT trap) so the GPU isn't
# left pinned after the run.
GPU_CLOCK_LOCKED=0
lock_gpu_clocks() {
    have_nvidia_smi || return 0
    local maxsm
    maxsm="$("${NVSMI[@]}" --query-gpu=clocks.max.sm --format=csv,noheader,nounits 2>/dev/null | sort -rn | head -1)"
    if [[ ! "$maxsm" =~ ^[0-9]+$ ]]; then
        warn "could not read GPU max SM clock — leaving clocks on auto-boost (runs may drift ~10%)"
        return 0
    fi
    # Acquire sudo non-fatally (the storage-backend preflight may not have run for
    # a GPU-only variant). Cached/NOPASSWD works headless; else prompt once here.
    if ! sudo -n true 2>/dev/null && ! sudo -v; then
        warn "no sudo — cannot pin GPU clocks; generation throughput may drift across backends"
        return 0
    fi
    if sudo -n "${NVSMI[@]}" -pm 1 >/dev/null 2>&1 \
       && sudo -n "${NVSMI[@]}" -lgc "${maxsm},${maxsm}" >/dev/null 2>&1; then
        GPU_CLOCK_LOCKED=1
        log "pinned GPU SM clock to ${maxsm} MHz (persistence on) — stable cross-backend timing"
    else
        warn "failed to pin GPU clocks (nvidia-smi -pm/-lgc) — continuing on auto-boost"
    fi
}
unlock_gpu_clocks() {
    [[ "${GPU_CLOCK_LOCKED:-0}" == 1 ]] || return 0
    log "resetting GPU clocks to default (auto-boost)"
    sudo -n "${NVSMI[@]}" -rgc >/dev/null 2>&1 || warn "could not reset GPU clocks (sudo nvidia-smi -rgc)"
    GPU_CLOCK_LOCKED=0
}
lock_gpu_clocks

# ── GPU utilization sampler (time series over the whole run) ──
# A background poller snapshots per-GPU utilization/clock/mem/power every
# GPU_SAMPLE_SEC to gpu-timeline.csv; gpu_mark records the start/end epoch of each
# variant's window to gpu-markers.csv. gpu_report (end of run) slices the timeline
# by those windows into a per-variant table + an over-time sparkline. 2 s is fine
# grain for a ~20 min/variant run (~600 samples) without flooding the file.
GPU_SAMPLE_SEC="${GPU_SAMPLE_SEC:-2}"
GPU_SAMPLER_PID=""
start_gpu_sampler() {
    have_nvidia_smi || return 0
    [[ -n "${LOGDIR:-}" && -d "${LOGDIR:-}" ]] || return 0
    local tl="${LOGDIR}/gpu-timeline.csv"
    echo "epoch_s,gpu_idx,util_gpu_pct,util_mem_pct,mem_used_mib,sm_clock_mhz,temp_c,power_w" > "$tl"
    (
        while true; do
            ts="$(date +%s)"
            "${NVSMI[@]}" --query-gpu=index,utilization.gpu,utilization.memory,memory.used,clocks.sm,temperature.gpu,power.draw \
                --format=csv,noheader,nounits 2>/dev/null \
                | sed "s/^/${ts}, /; s/, /,/g" >> "$tl" || true
            sleep "$GPU_SAMPLE_SEC"
        done
    ) &
    GPU_SAMPLER_PID=$!
    log "sampling GPU telemetry every ${GPU_SAMPLE_SEC}s -> $(basename "$tl")"
}
stop_gpu_sampler() {
    [[ -n "${GPU_SAMPLER_PID:-}" ]] || return 0
    kill "$GPU_SAMPLER_PID" 2>/dev/null
    wait "$GPU_SAMPLER_PID" 2>/dev/null
    GPU_SAMPLER_PID=""
}
# Record a variant-window boundary (start|end) with a wall-clock epoch.
gpu_mark() {  # phase variant
    [[ -n "${LOGDIR:-}" && -d "${LOGDIR:-}" ]] || return 0
    local mk="${LOGDIR}/gpu-markers.csv"
    [[ -f "$mk" ]] || echo "epoch_s,phase,variant" > "$mk"
    echo "$(date +%s),$1,$2" >> "$mk"
}
# Slice the timeline by variant window and print a table + sparkline.
gpu_report() {
    local tl="${LOGDIR}/gpu-timeline.csv" mk="${LOGDIR}/gpu-markers.csv"
    [[ -f "$tl" ]] || return 0
    command -v python3 >/dev/null 2>&1 || { warn "python3 not found — skipping GPU report"; return 0; }
    python3 "${SCRIPT_DIR}/gpu_report.py" "$tl" "$mk" 2>/dev/null | tee "${LOGDIR}/gpu-summary.txt"
    echo "gpu timeline    -> ${tl}"
    echo "gpu summary     -> ${LOGDIR}/gpu-summary.txt"
}
start_gpu_sampler

# Reset clocks / stop the sampler on any exit from here on. Superseded below by a
# combined handler once the Certus-SPDK server exists, so an early exit here still
# unpins the GPU and reaps the sampler.
trap 'stop_gpu_sampler; unlock_gpu_clocks' EXIT

img_exists()      { command podman image exists "$1" >/dev/null 2>&1; }
img_exists_shmq() { command podman --root "$PODMAN_STORE" --runroot "$PODMAN_RUNROOT" image exists "$1" >/dev/null 2>&1; }

# Build a self-contained image (default store) from one of our Dockerfiles,
# honoring any --vllm-version build-arg. Returns build rc.
build_simple() {  # image dockerfile logtag
    log "building $1 from $2 ${VLLM_VERSION:+(vLLM ${VLLM_VERSION})}"
    command podman build "${BUILD_ARGS[@]}" -f "${SCRIPT_DIR}/$2" -t "$1" "$REPO_ROOT" \
        > "${LOGDIR}/build-$3.log" 2>&1
}

# NoOffload, CPUOffload and Tiered all build the SAME Dockerfile.offload image, so
# memoize the build per resolved tag: the first variant to need it builds it, the
# rest reuse it (avoids 2-3 redundant `podman build` passes under --rebuild).
OFFLOAD_IMG_BUILT=""
build_offload() {  # image
    if [[ "$OFFLOAD_IMG_BUILT" == "$1" ]]; then
        log "reusing offload image $1 (built earlier this run)"
        return 0
    fi
    if build_simple "$1" Dockerfile.offload offload; then
        OFFLOAD_IMG_BUILT="$1"
        return 0
    fi
    return 1
}

# Named-workload env + mounts shared by every backend launcher. When --workload
# is set it forwards WORKLOAD_NAME plus any SHAREGPT_MIN_TURNS/MAX_TURNS.
#
# The 12/12 sharegpt set is baked into every image (as DATASET_PATH), so at
# 12/12 this just forwards env and is a harmless no-op. min-turns 2 selects the
# FULL corpus, which is NOT baked: the images differ in where their
# __file__-relative data dir resolves (offload/sharedstorage flatten the
# layout), so instead of trusting that path we bind-mount data/sharegpt
# read-only and point DATASET_PATH at the mount — DATASET_PATH always wins in
# resolve_workload, so this overrides the baked 450x12 default uniformly.
# Empty WORKLOAD_NAME => no extra args, so the baked default dataset is used.
workload_container_args() {  # -> prints podman args, one per line
    [[ -z "$WORKLOAD_NAME" ]] && return 0
    printf '%s\n' "-e" "WORKLOAD_NAME=${WORKLOAD_NAME}"
    [[ -n "$SHAREGPT_MIN_TURNS" ]] && printf '%s\n' "-e" "SHAREGPT_MIN_TURNS=${SHAREGPT_MIN_TURNS}"
    [[ -n "$SHAREGPT_MAX_TURNS" ]] && printf '%s\n' "-e" "SHAREGPT_MAX_TURNS=${SHAREGPT_MAX_TURNS}"
    if [[ "$WORKLOAD_NAME" == "sharegpt" && ( "$SHAREGPT_MIN_TURNS" == "2" || "$SHAREGPT_MIN_TURNS" == "1" ) ]]; then
        if [[ -d "${REPO_ROOT}/data/sharegpt" ]]; then
            printf '%s\n' \
                "-v" "${REPO_ROOT}/data/sharegpt:/workspace/data/sharegpt:ro,z" \
                "-e" "DATASET_PATH=/workspace/data/sharegpt"
        else
            warn "min-turns ${SHAREGPT_MIN_TURNS} needs the full corpus at ${REPO_ROOT}/data/sharegpt (data/sharegpt/*.json) — not found; run will fall back to the baked 450x12 set"
        fi
    elif [[ "$WORKLOAD_NAME" != "sharegpt" ]]; then
        # A self-generating workload (e.g. long-doc-qa builds its own dataset in
        # the container). Every image bakes DATASET_PATH=<450x12 sharegpt>, and an
        # explicit DATASET_PATH WINS over WORKLOAD_NAME in resolve_workload — so
        # unless we blank it, the named workload is silently ignored and the baked
        # 450-conv ShareGPT set runs instead. An empty value reads as unset there.
        printf '%s\n' "-e" "DATASET_PATH="
    fi
}

# Common container run for the three self-contained images (default podman store).
run_container_bench() {  # variant image extra-args...
    local variant="$1" image="$2"; shift 2
    # synthetic-agentic is HTTP-only (inference-perf), so it can't be driven in
    # process. Route this leaf to server mode instead; the caller's preflight/build/
    # reconfigure (which still ran) is exactly what serve mode needs — the offload
    # image this would have run in process is the same image serve_vllm serves.
    if [[ "$WORKLOAD_NAME" == "synthetic-agentic" ]]; then
        run_server_bench "$variant"
        return
    fi
    local extra=("$@") f="${LOGDIR}/${variant}.log"
    local wl=(); mapfile -t wl < <(workload_container_args)
    log "starting ${variant} (image ${image})"
    gpu_mark start "$variant"
    command podman run --rm \
        --pull=never \
        --device "nvidia.com/gpu=${GPU}" \
        -e "MODEL=${MODEL}" \
        -e "NUM_CONVS=${NUM_CONVS}" \
        -e "MAX_ROUNDS=${MAX_ROUNDS}" \
        -e "OUTPUT_TOKENS=${OUTPUT_TOKENS}" \
        -e "MAX_MODEL_LEN=${MAX_MODEL_LEN}" \
        -e "MAX_NUM_SEQS=${MAX_NUM_SEQS}" \
        -e "GPU_MEM_UTIL=${GPU_MEM_UTIL}" \
        -e "ENFORCE_EAGER=${ENFORCE_EAGER}" \
        -e "WORKLOAD_MODE=${WORKLOAD_MODE}" \
        -e "LONGDOC_DOC_TOKENS=${LONGDOC_DOC_TOKENS}" \
        -e "LONGDOC_QUESTIONS=${LONGDOC_QUESTIONS}" \
        -e "LONGDOC_NUM_DOCS=${LONGDOC_NUM_DOCS}" \
        -e "LONGDOC_SEED=${LONGDOC_SEED}" \
        -e "HF_HUB_OFFLINE=${HF_HUB_OFFLINE:-1}" \
        -e "TRANSFORMERS_OFFLINE=${TRANSFORMERS_OFFLINE:-1}" \
        -e "GPU_KV_GB=${GPU_KV_GB}" \
        -e "TIER_DEBUG=${TIER_DEBUG:-0}" \
        -e "VLLM_ALLOW_LONG_MAX_MODEL_LEN=${VLLM_ALLOW_LONG_MAX_MODEL_LEN:-1}" \
        -v "${HF_CACHE}:/root/.cache/huggingface:z" \
        "${wl[@]}" \
        "${extra[@]}" \
        "$image" 2>&1 | tee "$f"
    local rc="${PIPESTATUS[0]}"
    finish_variant "$variant" "$rc" "$f"
}

# ── Server-mode workload runner (--workload synthetic-agentic) ────────────────
# The synthetic-agentic workload is a ReplayGraph DAG driven by inference-perf, an
# HTTP-only load generator, so it CANNOT run in-process like the ShareGPT/long-doc
# drivers. Each backend is instead served as ONE vLLM server (serve_vllm.sh, where
# the KV backend is just a --kv-transfer-config connector arm) and driven over
# :${SA_PORT} by the inference-perf client container. Crucially the backend
# LIFECYCLE is unchanged — the host reconfigure, the Certus-SPDK server, hugepage
# release, GPU clock pinning and the results schema are all reused; only this leaf
# swaps the in-process driver for serve+client. Records a row in the SAME schema
# as finish_variant so the table/skill render it unchanged.
SA_DIR="${REPO_ROOT}/benchmarks/synthetic-agentic"
SA_SERVE="${SA_DIR}/serve_vllm.sh"
SA_CLIENT_IMG="${SA_CLIENT_IMG:-synthetic-agentic-client:latest}"
SA_PORT="${SA_PORT:-8000}"
# Poll the served vLLM's /metrics on this cadence during the client run so the SA
# arm captures the SAME vLLM Prometheus offload counters the in-process drivers
# emit (prefix-cache queries/hits, external/offload-tier queries/hits, kv_offload
# store/load bytes). The scraper writes render_kvprofile's `[prom] round N: k=v`
# lines (values are per-interval deltas), which get folded into the variant log so
# tools/render_kvprofile.py renders an SA run with no changes. Counters live on the
# SERVER (they belong to the connector, not the HTTP client), hence the scrape.
SA_PROM="${SA_DIR}/scrape_prom.py"
SA_PROM_INTERVAL="${SA_PROM_INTERVAL:-10}"
# Companion host sampler for the Tiered-CPU-FS arm: vLLM's /metrics carries the
# connector's LOGICAL byte movement but not physical device I/O, so ssd_read_bytes/
# ssd_write_bytes stay empty. This diffs /proc/diskstats for the FS-tier device and
# emits those two keys as [prom] lines (same interval, folded into the variant log).
# FS-tier only — the certus arm's SPDK device bypasses the kernel block layer and is
# invisible to diskstats (SA_CERTUS_IOSTAT below covers it via GetIoStats instead).
SA_DISK="${SA_DIR}/sample_diskstats.py"
# Same idea for the Certus-SPDK arm: its SPDK NVMe extent tier is invisible to
# /proc/diskstats, so ssd_read_bytes/ssd_write_bytes would stay empty for Certus too.
# This poller reads the certus-server's own GetIoStats shmq op (device read/write
# bytes) off the mailbox at $SHM_PATH and emits the same two [prom] keys, folded into
# the variant log exactly like the FS-tier disk sidecar.
SA_CERTUS_IOSTAT="${SA_DIR}/sample_certus_iostat.py"
# synthetic-agentic sessions run long and compact mid-session above 8500 tokens, so
# the 8192 in-process default is too small here (peak pre-compaction context is
# ~8500 + one input turn ~= 11K). But max_model_len also sets a HARD GPU-KV floor:
# vLLM's engine core refuses to start unless GPU KV cache can hold ONE request of
# max_model_len (32768 -> 4.0 GiB for Llama-3-8B). On a constrained-KV offload run
# (e.g. 24 GiB A30 @ 0.75 util: ~1.65 GiB KV after 15 GiB weights) 32768 exceeds
# that floor and crashes init ("estimated maximum model length is 13504"). So the
# default must clear the ~11K workload peak yet fit the floor: 12288 needs ~1.5 GiB
# KV and exceeds the 8500 compaction trigger with headroom. Bigger GPU / higher util
# can go larger via --max-model-len (or SA_MAX_MODEL_LEN); serve_vllm applies
# Llama-3 RoPE x4 so any value up to 32768 is representable.
SA_MAX_MODEL_LEN="${SA_MAX_MODEL_LEN:-12288}"
[[ "$MAX_MODEL_LEN" -gt "$SA_MAX_MODEL_LEN" ]] && SA_MAX_MODEL_LEN="$MAX_MODEL_LEN"

# synthetic-agentic is a chat + tool-calling workload, so its server needs a model
# with a chat template AND tool support. The suite's default base
# NousResearch/Meta-Llama-3-8B has neither (vLLM 400s on the chat template and on
# forced tool_choice), so this arm defaults to the -Instruct variant. It shares
# the base tokenizer/vocab, so the deterministic replay DAG (sized by token count)
# is unchanged; only the served model differs. An explicit --model wins; force the
# base model here with SA_MODEL=NousResearch/Meta-Llama-3-8B if you really want it.
SA_MODEL="${SA_MODEL:-$MODEL}"
[[ "$SA_MODEL" == "NousResearch/Meta-Llama-3-8B" ]] && SA_MODEL="NousResearch/Meta-Llama-3-8B-Instruct"

# How many sessions the inference-perf client generates + replays (the workload's
# "how many" knob; renders data.synthetic_agentic.num_sessions). Precedence:
# SA_NUM_SESSIONS wins; else an explicit --num-convs N (NUM_CONVS>0) maps to it so
# the documented "how many" flag Just Works here too; else the config default 200.
# A short run replays sessions 0..N-1 = a byte-identical prefix of the full run
# (determinism is per (seed, session_index)); good for a smoke, but too small an N
# may not overflow GPU KV, leaving the offload tier cold — keep it large to compare
# backends fairly.
SA_NUM_SESSIONS="${SA_NUM_SESSIONS:-}"
if [[ -z "$SA_NUM_SESSIONS" ]]; then
    if [[ "${NUM_CONVS:-0}" -gt 0 ]]; then SA_NUM_SESSIONS="$NUM_CONVS"; else SA_NUM_SESSIONS=200; fi
fi

# synthetic-agentic reuses --min-turns/--max-turns as the PER-SESSION turn range.
# SA's turns_per_session is a uniform(min,max), so the two flags map straight onto
# it — and, unlike the ShareGPT corpus selectors, they may legitimately differ. Axis
# split: --num-convs = how many sessions, --min/--max-turns = how long each one is.
# Unset => the yaml default uniform(3,8); max mirrors min when only --min-turns is
# given (matches the ShareGPT mirroring). The 12/12|2/2 constraint is sharegpt-only
# (guarded above), so SA accepts any min<=max.
SA_TURNS_MIN="${SHAREGPT_MIN_TURNS:-3}"
SA_TURNS_MAX="${SHAREGPT_MAX_TURNS:-${SHAREGPT_MIN_TURNS:-8}}"

# Map a profile_all variant -> serve_vllm CONNECTOR arm (empty = unsupported).
sa_connector_for() {
    case "$1" in
        NoOffload)     echo none ;;
        CPUOffload)    echo cpu ;;
        Tiered-CPU-FS) echo tiered ;;
        Certus-SPDK)   echo certus ;;
        Certus-iouring) echo certus ;;
        *)             echo "" ;;
    esac
}

# Build the serve_vllm.sh env for a connector. certus reuses the already-running
# host Certus-SPDK server (its /dev/shm mailbox) and the shmq image, which lives in
# the custom podman store — so it needs ENGINE pointed there (unquoted word-split).
sa_serve_env() {  # connector -> prints NAME=VALUE lines
    local connector="$1"
    printf '%s\n' \
        "CONNECTOR=${connector}" \
        "MODEL=${SA_MODEL}" \
        "PORT=${SA_PORT}" \
        "GPU=${GPU}" \
        "MAX_MODEL_LEN=${SA_MAX_MODEL_LEN}" \
        "MAX_NUM_SEQS=${MAX_NUM_SEQS}" \
        "GPU_MEM_UTIL=${GPU_MEM_UTIL}" \
        "ENFORCE_EAGER=${ENFORCE_EAGER}" \
        "CPU_BYTES=${CPU_BYTES}" \
        "HF_CACHE=${HF_CACHE}" \
        "OFFLOAD_IMAGE=${IMG_CPU}" \
        "SERVER_NAME=sa-vllm-${connector}" \
        "DETACH=1"
    case "$connector" in
        tiered)
            # Same fs-tier layout as the in-process Tiered-CPU-FS leaf: RAID0/XFS at
            # $SHARED_FS, tier root at /mnt/fs-tier/kv-tier inside the container.
            printf '%s\n' \
                "FS_TIER_HOST=${SHARED_FS}" \
                "FS_TIER_MOUNT=/mnt/fs-tier" \
                "FS_ROOT_DIR=/mnt/fs-tier/kv-tier"
            ;;
        certus)
            printf '%s\n' \
                "SHM_PATH=${SHM_PATH}" \
                "SLAB_SIZE_BYTES=${SLAB_SIZE_BYTES}" \
                "SHMQ_IMAGE=${IMG_SHMQ}" \
                "ENGINE=podman --root ${PODMAN_STORE} --runroot ${PODMAN_RUNROOT}"
            ;;
    esac
}

run_server_bench() {  # variant
    local variant="$1"
    local connector; connector="$(sa_connector_for "$variant")"
    local f="${LOGDIR}/${variant}.log"
    if [[ -z "$connector" ]]; then
        record "$variant" "SKIPPED" "" "" "" "" "" "synthetic-agentic has no serve_vllm connector arm for ${variant} (supported: NoOffload/CPUOffload/Tiered-CPU-FS/Certus-SPDK/Certus-iouring)" ""
        warn "${variant} SKIPPED (synthetic-agentic): no serve_vllm connector arm"
        return 0
    fi
    # The inference-perf client image (HTTP load generator, default store).
    if ! img_exists "$SA_CLIENT_IMG"; then
        if [[ "$DO_REBUILD" -eq 1 ]]; then
            log "building ${SA_CLIENT_IMG} (inference-perf client) — see build-inference-perf.log"
            if ! command podman build "${BUILD_ARGS[@]}" \
                    -f "${SA_DIR}/Dockerfile.inference-perf" -t "$SA_CLIENT_IMG" "$SA_DIR" \
                    > "${LOGDIR}/build-inference-perf.log" 2>&1; then
                record "$variant" "SKIPPED" "" "" "" "" "" "inference-perf client image build failed (see build-inference-perf.log)" ""
                warn "${variant} SKIPPED (synthetic-agentic): client image build failed"
                return 0
            fi
        else
            record "$variant" "SKIPPED" "" "" "" "" "" "client image ${SA_CLIENT_IMG} missing (pass --rebuild to build it, or build ${SA_DIR}/Dockerfile.inference-perf)" ""
            warn "${variant} SKIPPED (synthetic-agentic): client image missing"
            return 0
        fi
    fi

    local -a env_lines=(); mapfile -t env_lines < <(sa_serve_env "$connector")
    gpu_mark start "$variant"
    log "${variant} (synthetic-agentic): serving vLLM (connector=${connector}) on :${SA_PORT}"
    # Bring the server up detached; on failure record SKIPPED and bail (leave no
    # orphan — stop is idempotent).
    if ! env "${env_lines[@]}" bash "$SA_SERVE" up > "${LOGDIR}/serve-${connector}.log" 2>&1; then
        env "${env_lines[@]}" bash "$SA_SERVE" stop >/dev/null 2>&1 || true
        gpu_mark end "$variant"
        record "$variant" "SKIPPED" "" "" "" "" "" "vLLM server (connector=${connector}) failed to become ready (see serve-${connector}.log)" "${LOGDIR}/serve-${connector}.log"
        warn "${variant} SKIPPED (synthetic-agentic): server not ready"
        return 0
    fi

    # Scrape the server's vLLM /metrics for the whole client run so the SA arm
    # records the same offload counters the in-process drivers do. It writes
    # `[prom] round N: k=delta` lines to a sidecar; we fold that into $f afterwards
    # (below) so render_kvprofile — which parses the variant log — needs no change.
    # Runs on the HOST against localhost:${SA_PORT} (the server is --network host).
    local prom_sidecar="${LOGDIR}/${variant}.prom.log"
    local prom_pid=""
    if [[ -f "$SA_PROM" ]] && command -v python3 >/dev/null 2>&1; then
        : > "$prom_sidecar"
        python3 "$SA_PROM" \
            --url "http://localhost:${SA_PORT}/metrics" \
            --interval "$SA_PROM_INTERVAL" \
            --out "$prom_sidecar" >> "${LOGDIR}/scrape-${connector}.log" 2>&1 &
        prom_pid="$!"
    else
        warn "${variant} (synthetic-agentic): no ${SA_PROM} or python3 — /metrics NOT scraped (render_kvprofile will have no counters)"
    fi

    # Physical device I/O (not on vLLM /metrics — see SA_DISK / SA_CERTUS_IOSTAT).
    # Both samplers emit the same ssd_read_bytes/ssd_write_bytes [prom] lines, folded
    # into $f alongside the /metrics rounds; only the source differs per connector:
    #   tiered → diff /proc/diskstats for the device backing $SHARED_FS
    #   certus → certus-server GetIoStats over the shmq mailbox at $SHM_PATH
    #            (the SPDK NVMe extent tier is invisible to /proc/diskstats)
    local disk_sidecar="${LOGDIR}/${variant}.disk.log"
    local disk_pid=""
    if [[ "$connector" == "tiered" && -f "$SA_DISK" ]] && command -v python3 >/dev/null 2>&1; then
        : > "$disk_sidecar"
        python3 "$SA_DISK" \
            --mount "$SHARED_FS" \
            --interval "$SA_PROM_INTERVAL" \
            --out "$disk_sidecar" >> "${LOGDIR}/iostat-${connector}.log" 2>&1 &
        disk_pid="$!"
    elif [[ "$connector" == "certus" && -f "$SA_CERTUS_IOSTAT" ]] && command -v python3 >/dev/null 2>&1; then
        : > "$disk_sidecar"
        python3 "$SA_CERTUS_IOSTAT" \
            --shm-path "$SHM_PATH" \
            --interval "$SA_PROM_INTERVAL" \
            --out "$disk_sidecar" >> "${LOGDIR}/iostat-${connector}.log" 2>&1 &
        disk_pid="$!"
    fi

    log "${variant} (synthetic-agentic): driving load with inference-perf -> ${f}"
    local start="$SECONDS"
    # --pids-limit=0 (unlimited): the load generator forks one worker process per
    # host CPU and each worker's HF-tokenizers pool wants ncpu threads; the default
    # 2048 pids ceiling is hit on many-core boxes and workers die with a rayon
    # ThreadPoolBuildError (EAGAIN). The client image also pins RAYON_NUM_THREADS=1
    # to cut the demand; this lifts the ceiling as a belt-and-suspenders safety net.
    command podman run --rm --network host \
        --pids-limit=0 \
        -e "BASE_URL=http://localhost:${SA_PORT}" \
        -e "MODEL=${SA_MODEL}" \
        -e "NUM_SESSIONS=${SA_NUM_SESSIONS}" \
        -e "SA_TURNS_MIN=${SA_TURNS_MIN}" \
        -e "SA_TURNS_MAX=${SA_TURNS_MAX}" \
        -v "${HF_CACHE}:/root/.cache/huggingface:z" \
        -v "${LOGDIR}:/results:z" \
        "$SA_CLIENT_IMG" run 2>&1 | tee "$f"
    local rc="${PIPESTATUS[0]}"
    local wall=$((SECONDS - start))

    # Stop the scraper BEFORE server teardown so its final /metrics sample (taken on
    # SIGTERM) still hits a live server, then fold the counter lines into $f.
    if [[ -n "$prom_pid" ]]; then
        kill -TERM "$prom_pid" 2>/dev/null || true
        wait "$prom_pid" 2>/dev/null || true
        if [[ -s "$prom_sidecar" ]]; then
            cat "$prom_sidecar" >> "$f"
            log "${variant} (synthetic-agentic): folded $(grep -c '^\[prom\]' "$prom_sidecar" 2>/dev/null || echo 0) /metrics rounds into $(basename "$f")"
        else
            warn "${variant} (synthetic-agentic): /metrics scrape produced no rounds (see scrape-${connector}.log)"
        fi
    fi
    # Fold the device-I/O sampler (ssd_read_bytes/ssd_write_bytes) the same way —
    # diskstats for tiered, GetIoStats for certus (see the launch branch above).
    if [[ -n "$disk_pid" ]]; then
        kill -TERM "$disk_pid" 2>/dev/null || true
        wait "$disk_pid" 2>/dev/null || true
        if [[ -s "$disk_sidecar" ]]; then
            cat "$disk_sidecar" >> "$f"
            log "${variant} (synthetic-agentic): folded $(grep -c '^\[prom\]' "$disk_sidecar" 2>/dev/null || echo 0) device-I/O rounds into $(basename "$f")"
        else
            warn "${variant} (synthetic-agentic): device-I/O sampler produced no rounds (see iostat-${connector}.log)"
        fi
    fi

    env "${env_lines[@]}" bash "$SA_SERVE" stop >/dev/null 2>&1 || true
    gpu_mark end "$variant"

    # Same common histogram surfacing as the in-process path (finish_variant):
    # the scrape_prom.py sidecar's [prom] hist/histjson lines were folded into $f
    # above, so lift them into the logdir's per-variant JSON + combined table.
    fold_histograms "$variant" "$f"

    # inference-perf writes its own report to the mounted logdir (the primary,
    # richest comparable: throughput, TTFT, per-request latency). Best-effort scrape
    # a single throughput number for the summary row; the report file is the truth.
    local native
    native="$(grep -oiE '(output[ _]?token|token)[^0-9]*throughput[^0-9]*[0-9.]+' "$f" 2>/dev/null | grep -oE '[0-9.]+' | tail -1)"
    [[ -z "$native" ]] && native="$(grep -oiE 'throughput[^0-9]*[0-9.]+' "$f" 2>/dev/null | grep -oE '[0-9.]+' | tail -1)"
    if [[ "$rc" -eq 0 ]]; then
        # generations/tokens_per_sec aren't a clean fit for a session-graph workload;
        # keep wall (measured here) + inference-perf's throughput as native_metric.
        record "$variant" "OK" "$wall" "" "" "" "$native" "" "$f"
        log "${variant} OK (synthetic-agentic): wall=${wall}s throughput=${native:-n/a} (see inference-perf report in ${LOGDIR})"
    else
        record "$variant" "FAILED" "$wall" "" "" "" "$native" "inference-perf exit=$rc (see $(basename "$f"))" "$f"
        warn "${variant} FAILED (synthetic-agentic, exit=$rc); see $f"
    fi
}

# ══ NoOffload ═════════════════════════════════════════════════════════════════
if want nooffload; then
    if [[ "$DO_REBUILD" -eq 1 ]]; then
        if build_offload "$IMG_NOOFFLOAD"; then
            run_container_bench "NoOffload" "$IMG_NOOFFLOAD" -e "OFFLOAD_MODE=none"
        else
            reason="image ${IMG_NOOFFLOAD} build failed (see build-offload.log)"
            record "NoOffload" "SKIPPED" "" "" "" "" "" "$reason" ""
            warn "NoOffload SKIPPED: $reason"
        fi
    elif img_exists "$IMG_NOOFFLOAD"; then
        run_container_bench "NoOffload" "$IMG_NOOFFLOAD" -e "OFFLOAD_MODE=none"
    else
        reason="image ${IMG_NOOFFLOAD} missing (pass --rebuild to build it)"
        record "NoOffload" "SKIPPED" "" "" "" "" "" "$reason" ""
        warn "NoOffload SKIPPED: $reason"
    fi
fi

# ══ Certus-SPDK ═══════════════════════════════════════════════════════════════
# Runs BEFORE CPUOffload and SharedStorage so it consumes the boot-reserved 1G
# hugepage pool while it is still intact (no runtime realloc, no reboot). The pool
# is released right after (free_1g_hugepages) so the host-RAM backends get it back.
SERVER_PID=""
# Snapshot certus-server /metrics into the logdir. Counters are cumulative since
# server start, so one scrape at teardown covers the whole run. Writes the raw
# exposition (certus-metrics.prom) plus certus-tier-hits.json with the DRAM / SSD /
# remote split of Certus-served lookups, which should sum to vLLM's
# external_prefix_cache_hits for the same run.
scrape_certus_metrics() {
    [[ "${CERTUS_METRICS_PORT:-0}" -gt 0 ]] || return 0
    [[ -n "${LOGDIR:-}" && -d "${LOGDIR:-}" ]] || return 0
    # CERTUS_METRICS_SUFFIX is set per certus variant so two in one run don't clobber.
    local prom="${LOGDIR}/certus-metrics${CERTUS_METRICS_SUFFIX:-}.prom"
    local hits="${LOGDIR}/certus-tier-hits${CERTUS_METRICS_SUFFIX:-}.json"
    if ! curl -sf --max-time 5 "http://127.0.0.1:${CERTUS_METRICS_PORT}/metrics" -o "$prom"; then
        warn "certus /metrics scrape failed on port ${CERTUS_METRICS_PORT} — no DRAM/SSD hit split for this run"
        rm -f "$prom"
        return 0
    fi
    awk '
        $1=="certus_lookup_hits_dram_total"   {d=$2}
        $1=="certus_lookup_hits_ssd_total"    {s=$2}
        $1=="certus_remote_lookup_hits_total" {r=$2}
        $1=="certus_lookup_misses_total"      {m=$2}
        END {
            d+=0; s+=0; r+=0; m+=0; t=d+s+r
            pd = t>0 ? 100*d/t : 0; ps = t>0 ? 100*s/t : 0; pr = t>0 ? 100*r/t : 0
            printf "{\"dram_hits\": %d, \"ssd_hits\": %d, \"remote_hits\": %d, \"certus_misses\": %d, \"served\": %d, \"dram_pct\": %.2f, \"ssd_pct\": %.2f, \"remote_pct\": %.2f}\n", d, s, r, m, t, pd, ps, pr
        }' "$prom" > "$hits"
    log "certus tier hits: $(cat "$hits")"
}
stop_server() {
    [[ -z "$SERVER_PID" ]] && return 0
    sudo kill -0 "$SERVER_PID" 2>/dev/null || { SERVER_PID=""; return 0; }
    scrape_certus_metrics
    log "stopping certus server (pid ${SERVER_PID})"
    sudo kill -TERM "$SERVER_PID" 2>/dev/null
    for _ in $(seq 1 8); do
        sudo kill -0 "$SERVER_PID" 2>/dev/null || { SERVER_PID=""; return 0; }
        sleep 1
    done
    warn "server ignored SIGTERM (SPDK teardown) — escalating to SIGKILL"
    sudo kill -9 "$SERVER_PID" 2>/dev/null
    wait "$SERVER_PID" 2>/dev/null
    SERVER_PID=""
}
trap 'stop_server; stop_gpu_sampler; unlock_gpu_clocks' EXIT

# True if a certus-server-yaml binary was built with the full-kernel-block profile.
# build.rs compiles only the selected profile's name into the binary, so the name
# is present in that build and absent from the SPDK ones.
is_kernel_block_bin() { grep -aq 'full-kernel-block' "$1" 2>/dev/null; }

# Check (or with --rebuild, build) the shmq client image once per run; both certus
# variants use it. Sets SHMQ_SKIP to a skip reason, empty when the image is ready.
# Call it directly, not in $(...): the once-per-run state must survive the call.
SHMQ_IMAGE_STATE=""   # "" = not checked yet, "ok", or the skip reason
SHMQ_SKIP=""
ensure_shmq_image() {
    if [[ -z "$SHMQ_IMAGE_STATE" ]]; then
        SHMQ_IMAGE_STATE="ok"
        if [[ "$DO_REBUILD" -eq 1 ]]; then
            log "building ${IMG_SHMQ} into ${PODMAN_STORE}"
            command podman --root "$PODMAN_STORE" --runroot "$PODMAN_RUNROOT" build \
                "${BUILD_ARGS[@]}" \
                -f "${REPO_ROOT}/certus-shmq-connector/Dockerfile" \
                -t "${IMG_SHMQ#localhost/}" "$REPO_ROOT" \
                > "${LOGDIR}/build-shmq.log" 2>&1 \
                || SHMQ_IMAGE_STATE="shmq image build failed (see build-shmq.log)"
        elif ! img_exists_shmq "$IMG_SHMQ"; then
            SHMQ_IMAGE_STATE="image ${IMG_SHMQ} missing (pass --rebuild to build it)"
        fi
    fi
    SHMQ_SKIP=""
    [[ "$SHMQ_IMAGE_STATE" == "ok" ]] || SHMQ_SKIP="$SHMQ_IMAGE_STATE"
}

# After reconfigure certus/certus-kernel: echo a skip reason if the 1G pool fell
# short. configure-bench.sh has already set the boot param, so the fix is a single
# reboot + re-run; here we degrade to a clean SKIP.
check_1g_pool() {
    local hp_path="/sys/devices/system/node/node${HUGEPAGES_1G_NODE}/hugepages/hugepages-1048576kB/nr_hugepages"
    local hp_now; hp_now="$(cat "$hp_path" 2>/dev/null || echo 0)"
    if [[ "${hp_now:-0}" -lt "$HUGEPAGES_1G_TARGET" ]]; then
        echo "1G hugepages under-allocated (got ${hp_now}/${HUGEPAGES_1G_TARGET}); boot param set by configure-bench.sh — reboot once and re-run"
    fi
}

# Start a certus-server-yaml build on the given device flags, wait for its mailbox,
# then drive the selected workload through the shmq client (or vLLM serve for
# synthetic-agentic). Shared by Certus-SPDK and Certus-iouring; the label names the
# result row, and its lowercase slug the client log. Certus-SPDK keeps the
# historical server.log / certus-metrics.prom names; other labels get a suffix.
run_certus_variant() {  # label bin dev-flag...
    local label="$1" bin="$2"; shift 2
    local dev_flags=("$@")
    local slug; slug="$(printf '%s' "$label" | tr '[:upper:]' '[:lower:]')"
    local slog="${LOGDIR}/server.log"
    CERTUS_METRICS_SUFFIX=""
    if [[ "$label" != "Certus-SPDK" ]]; then
        slog="${LOGDIR}/server-${slug}.log"
        CERTUS_METRICS_SUFFIX="-${slug}"
    fi
    local up f rc
    # Pin the whole server to the NVMe/hugepage NUMA node (HUGEPAGES_1G_NODE,
    # normally node 0). The 1G pages and the NVMe group both live there; without
    # this the SPDK reactor can land on the other socket and try to allocate the
    # memory tier from that node's (empty) 1G pool — "set_mempolicy failed" +
    # spdk_zmalloc failure. GPU access is NUMA-agnostic, so binding host CPU and
    # memory to node 0 (everything but the GPU) is exactly what we want.
    numa_prefix=()
    if command -v numactl >/dev/null 2>&1; then
        numa_prefix=(numactl "--cpunodebind=${HUGEPAGES_1G_NODE}" "--membind=${HUGEPAGES_1G_NODE}")
    fi
    # Start from a clean mailbox so a stale file from a crashed prior run
    # can't fool the client preflight (the server recreates it anyway).
    rm -f "$SHM_PATH"
    log "starting ${label} server: ${dev_flags[*]} --memory-tier-size ${MEM_TIER_SIZE} shm=${SHM_PATH} channels=${CHANNELS} (numa node ${HUGEPAGES_1G_NODE})"
    # certus-server-yaml bundles libcudart, which dlopen()s libcuda.so.1 (the
    # NVIDIA driver's userspace API lib). Normally that's in the ldconfig cache
    # and this block is a no-op; where the driver lives off the default loader
    # path -- ostree/RHCOS (/var/home/core/nvdrv/NVIDIA-<ver>) or a GPU-operator
    # driver container (/run/nvidia/driver/...) -- CUDA init otherwise fails with
    # cudaErrorInsufficientDriver ("driver version is insufficient"). Discover
    # the dir and put it on LD_LIBRARY_PATH so the launch never depends on the
    # caller's environment.
    _libcuda_ok=0
    if ldconfig -p 2>/dev/null | grep -q 'libcuda\.so\.1'; then _libcuda_ok=1; fi
    if [[ "$_libcuda_ok" -eq 0 && -n "${LD_LIBRARY_PATH:-}" ]]; then
        _oldifs=$IFS; IFS=:
        for _d in $LD_LIBRARY_PATH; do
            if [[ -e "$_d/libcuda.so.1" ]]; then _libcuda_ok=1; break; fi
        done
        IFS=$_oldifs
    fi
    if [[ "$_libcuda_ok" -eq 0 ]]; then
        _cuda_dir=""
        _nv_ver="$(cat /sys/module/nvidia/version 2>/dev/null || true)"
        for _d in \
            ${_nv_ver:+"/var/home/core/nvdrv/NVIDIA-$_nv_ver"} \
            /run/nvidia/driver/usr/lib64 \
            /run/nvidia/driver/usr/lib/x86_64-linux-gnu \
            /usr/lib64 /usr/lib/x86_64-linux-gnu; do
            if [[ -e "$_d/libcuda.so.1" ]]; then _cuda_dir="$_d"; break; fi
        done
        if [[ -z "$_cuda_dir" ]]; then
            _hit="$(find /var/home/core/nvdrv /run/nvidia /opt/nvidia -maxdepth 5 -name 'libcuda.so.1' -print -quit 2>/dev/null || true)"
            if [[ -n "$_hit" ]]; then _cuda_dir="$(dirname "$_hit")"; fi
        fi
        if [[ -n "$_cuda_dir" ]]; then
            export LD_LIBRARY_PATH="${_cuda_dir}:${LD_LIBRARY_PATH:-}"
            log "${label} server: added ${_cuda_dir} to LD_LIBRARY_PATH for libcuda.so.1"
        else
            warn "${label} server: libcuda.so.1 not found off the ldconfig path; CUDA init may fail (set LD_LIBRARY_PATH to the NVIDIA driver dir)"
        fi
    fi
    metrics_flags=()
    [[ "${CERTUS_METRICS_PORT:-0}" -gt 0 ]] && metrics_flags=(--metrics-port "$CERTUS_METRICS_PORT")
    sudo env LD_LIBRARY_PATH="${LD_LIBRARY_PATH:-}" "${numa_prefix[@]}" "$bin" "${dev_flags[@]}" \
        "${metrics_flags[@]}" \
        --memory-tier-size "$MEM_TIER_SIZE" \
        --memory-tier-eviction-threshold "$EVICT_THRESH" \
        --shm-path "$SHM_PATH" \
        --channels "$CHANNELS" \
        --format \
        > "$slog" 2>&1 &
    SERVER_PID=$!

    # Readiness: no TCP port. The server builds the whole stack, then
    # publishes the mailbox at SHM_PATH last — so its presence means the
    # server is serving and the client container can attach via --ipc=host.
    up=0
    for _ in $(seq 1 "$SERVER_WAIT"); do
        if ! sudo kill -0 "$SERVER_PID" 2>/dev/null; then break; fi
        if [[ -e "$SHM_PATH" ]]; then up=1; sudo chmod a+rw "$SHM_PATH"; break; fi
        sleep 1
    done

    if [[ "$up" -ne 1 ]]; then
        record "$label" "SKIPPED" "" "" "" "" "" "server mailbox ${SHM_PATH} did not appear within ${SERVER_WAIT}s (see $(basename "$slog"))" "$slog"
        warn "${label} SKIPPED: server did not come up"
        stop_server
    elif [[ "$WORKLOAD_NAME" == "synthetic-agentic" ]]; then
        # Server mode: the host certus server is up and owns the mailbox;
        # attach a vLLM serve (CertusShmqOffloadingSpec via --ipc=host) and drive
        # it with inference-perf instead of the in-process shmq client.
        log "server serving, mailbox ${SHM_PATH} — synthetic-agentic via vLLM serve + inference-perf"
        run_server_bench "$label"
        stop_server
    else
        log "server serving, mailbox ${SHM_PATH} — launching shmq client"
        f="${LOGDIR}/${slug}.log"
        gpu_mark start "$label"
        # No CERTUS_SERVER: the shared /dev/shm mailbox at SHM_PATH is the
        # endpoint (run-bench.sh shares it into the container via --ipc=host).
        IMAGE="$IMG_SHMQ" \
        GPU="$GPU" \
        SHM_PATH="$SHM_PATH" \
        NUM_CONVS="$NUM_CONVS" \
        DATASET_HOST="$DATASET_OVERRIDE" \
        MAX_ROUNDS="$MAX_ROUNDS" \
        OUTPUT_TOKENS="$OUTPUT_TOKENS" \
        MAX_MODEL_LEN="$MAX_MODEL_LEN" \
        MAX_NUM_SEQS="$MAX_NUM_SEQS" \
        MODEL="$MODEL" \
        SLAB_SIZE_BYTES="$SLAB_SIZE_BYTES" \
        TENSOR_PARALLEL_SIZE="$TENSOR_PARALLEL_SIZE" \
        GPU_MEM_UTIL="$GPU_MEM_UTIL" \
        GPU_KV_GB="$GPU_KV_GB" \
        ENFORCE_EAGER="$ENFORCE_EAGER" \
        WORKLOAD_MODE="$WORKLOAD_MODE" \
        TRACE_OFFLOAD="$TRACE_OFFLOAD" \
        TRACE_SUBMIT="$TRACE_SUBMIT" \
        TRACE_OUT="$LOGDIR" \
        WORKLOAD_NAME="$WORKLOAD_NAME" \
        SHAREGPT_MIN_TURNS="$SHAREGPT_MIN_TURNS" \
        SHAREGPT_MAX_TURNS="$SHAREGPT_MAX_TURNS" \
        LONGDOC_DOC_TOKENS="$LONGDOC_DOC_TOKENS" \
        LONGDOC_QUESTIONS="$LONGDOC_QUESTIONS" \
        LONGDOC_NUM_DOCS="$LONGDOC_NUM_DOCS" \
        LONGDOC_SEED="$LONGDOC_SEED" \
        HF_CACHE="$HF_CACHE" \
        VLLM_ALLOW_LONG_MAX_MODEL_LEN="${VLLM_ALLOW_LONG_MAX_MODEL_LEN:-1}" \
        PODMAN_STORE="$PODMAN_STORE" \
        PODMAN_RUNROOT="$PODMAN_RUNROOT" \
            bash "${REPO_ROOT}/certus-shmq-connector/run-bench.sh" 2>&1 | tee "$f"
        rc="${PIPESTATUS[0]}"
        finish_variant "$label" "$rc" "$f"
        stop_server
    fi
}

if want certus-spdk; then
    cs_skip=""
    if [[ ${#DEVICE_PCI[@]} -eq 0 ]]; then
        cs_skip="no --device-pci given (Certus-SPDK server needs an NVMe device)"
    elif [[ ! -x "$SERVER_BIN" ]]; then
        cs_skip="server binary not built at ${SERVER_BIN} (cargo build --release -p certus-server-yaml --features rw-telemetry)"
    elif is_kernel_block_bin "$SERVER_BIN"; then
        # The kernel-block build ignores --device-pci and falls back to
        # /dev/nvme<i>n1, which can name drives outside the group.
        cs_skip="${SERVER_BIN} is a full-kernel-block (io_uring) build; Certus-SPDK needs an SPDK build (run that build as certus-iouring instead)"
    fi
    if [[ -z "$cs_skip" ]]; then ensure_shmq_image; cs_skip="$SHMQ_SKIP"; fi

    # Flip the shared group to vfio-pci + 1G hugepages for SPDK (runtime; no reboot).
    # Certus-SPDK runs BEFORE SharedStorage, so the boot-reserved 1G pool is still
    # intact here and allocate_hugepages_node is normally a no-op (pool already at
    # target). Then verify the pool actually reached target — a reboot is warranted
    # ONLY if it fell short (e.g. the pages were freed/fragmented earlier this boot).
    if [[ -z "$cs_skip" ]]; then
        if ! reconfigure certus; then
            cs_skip="host reconfigure -> certus failed (see reconfigure-certus.log)"
        else
            cs_skip="$(check_1g_pool)"
        fi
    fi

    if [[ -n "$cs_skip" ]]; then
        record "Certus-SPDK" "SKIPPED" "" "" "" "" "" "$cs_skip" ""
        warn "Certus-SPDK SKIPPED: $cs_skip"
    else
        dev_flags=()
        for d in "${DEVICE_PCI[@]}"; do dev_flags+=(--device-pci "$d"); done
        run_certus_variant "Certus-SPDK" "$SERVER_BIN" "${dev_flags[@]}"
    fi
fi

# ══ Certus-iouring ════════════════════════════════════════════════════════════
# The same certus stack and shmq client as Certus-SPDK, served by the
# full-kernel-block build: the drives stay on the kernel nvme driver and the extent
# tier does io_uring on the raw block devices (SPDK only provides the hugepage DMA
# pool). Runs right after Certus-SPDK, while the 1G pool is still reserved.
if want certus-iouring; then
    ci_skip=""
    _iou="$(cat /proc/sys/kernel/io_uring_disabled 2>/dev/null || echo 0)"
    if [[ ${#DEVICE_PCI[@]} -eq 0 ]]; then
        ci_skip="no --device-pci given (Certus-iouring server needs an NVMe device)"
    elif [[ ! -x "$IOURING_SERVER_BIN" ]]; then
        ci_skip="server binary not built at ${IOURING_SERVER_BIN} (scripts/build-certus-kernel-block.sh, or pass --iouring-server-bin)"
    elif ! is_kernel_block_bin "$IOURING_SERVER_BIN"; then
        ci_skip="${IOURING_SERVER_BIN} is not a full-kernel-block (io_uring) build (scripts/build-certus-kernel-block.sh, or pass --iouring-server-bin)"
    elif [[ "$_iou" == 2 ]]; then
        # 1 still allows root (the server runs under sudo); 2 blocks every process.
        ci_skip="io_uring is disabled on this host (kernel.io_uring_disabled=2); enable with: sudo sysctl kernel.io_uring_disabled=0"
    fi
    if [[ -z "$ci_skip" ]]; then ensure_shmq_image; ci_skip="$SHMQ_SKIP"; fi

    if [[ -z "$ci_skip" ]]; then
        if ! reconfigure certus-kernel; then
            ci_skip="host reconfigure -> certus-kernel failed (see reconfigure-certus-kernel.log)"
        else
            ci_skip="$(check_1g_pool)"
        fi
    fi

    # The kernel-block server opens block devices, not PCI addresses: resolve each
    # BDF in the group to its namespace node. reconfigure certus-kernel has already
    # stopped any md array on these drives and refused mounted ones; re-check here
    # so the --format below can only ever reach the named, idle drives.
    dev_flags=()
    if [[ -z "$ci_skip" ]]; then
        for d in "${DEVICE_PCI[@]}"; do
            _blk=""
            for _ns in /sys/bus/pci/devices/"$d"/nvme/nvme*/nvme*n*; do
                [[ -d "$_ns" ]] && { _blk="$(basename "$_ns")"; break; }
            done
            if [[ -z "$_blk" || ! -b "/dev/$_blk" ]]; then
                ci_skip="${d}: no kernel block device (is it on the nvme driver?)"; break
            fi
            if lsblk -nro MOUNTPOINTS "/dev/$_blk" 2>/dev/null | grep -q . \
               || compgen -G "/sys/block/${_blk}/holders/*" >/dev/null; then
                ci_skip="${d}: /dev/${_blk} is mounted or held by another device (md/dm); refusing to format it"; break
            fi
            dev_flags+=(--device-path "/dev/$_blk")
        done
    fi

    if [[ -n "$ci_skip" ]]; then
        record "Certus-iouring" "SKIPPED" "" "" "" "" "" "$ci_skip" ""
        warn "Certus-iouring SKIPPED: $ci_skip"
    else
        log "Certus-iouring drives: ${dev_flags[*]}"
        run_certus_variant "Certus-iouring" "$IOURING_SERVER_BIN" "${dev_flags[@]}"
    fi
fi

# ══ Free 1G hugepages ═════════════════════════════════════════════════════════
# Certus-SPDK is the only backend that needs the boot-reserved 1G pool. Now that it
# has run (and its server is stopped), release those ~16 GiB back to normal RAM so
# the host-RAM backends below aren't starved under mem=32G. Runtime, no reboot.
if want cpuoffload || want sharedstorage || want tiered-cpu-fs; then
    free_1g_hugepages
fi

# ══ CPUOffload ════════════════════════════════════════════════════════════════
if want cpuoffload; then
    if [[ "$DO_REBUILD" -eq 1 ]]; then
        if build_offload "$IMG_CPU"; then
            run_container_bench "CPUOffload" "$IMG_CPU" -e "CPU_BYTES=${CPU_BYTES}"
        else
            reason="image ${IMG_CPU} build failed (see build-offload.log)"
            record "CPUOffload" "SKIPPED" "" "" "" "" "" "$reason" ""
            warn "CPUOffload SKIPPED: $reason"
        fi
    elif img_exists "$IMG_CPU"; then
        run_container_bench "CPUOffload" "$IMG_CPU" -e "CPU_BYTES=${CPU_BYTES}"
    else
        reason="image ${IMG_CPU} missing (pass --rebuild to build it)"
        record "CPUOffload" "SKIPPED" "" "" "" "" "" "$reason" ""
        warn "CPUOffload SKIPPED: $reason"
    fi
fi

# ══ SharedStorage ═════════════════════════════════════════════════════════════
# vLLM <= 0.23 path: llmd_fs_backend on kernel nvme + RAID0/XFS. (For 0.23+ prefer
# the Tiered variant below, which uses vLLM's native TieringOffloadingManager.)
# Runs AFTER Certus-SPDK (1G pool already released by free_1g_hugepages above): the
# reconfigure rebinds the shared group from vfio-pci back to kernel nvme + RAID0/XFS.
if want sharedstorage; then
    ss_skip=""
    # Bring the shared group up as kernel nvme + RAID0/XFS at $SHARED_FS.
    if ! reconfigure sharedstorage; then
        ss_skip="host reconfigure -> sharedstorage failed (see reconfigure-sharedstorage.log)"
    elif [[ ! -d "$SHARED_FS" ]]; then
        ss_skip="'$SHARED_FS' not present after reconfigure (see reconfigure-sharedstorage.log)"
    fi
    if [[ -z "$ss_skip" ]] && { [[ "$DO_REBUILD" -eq 1 ]] || ! img_exists "$IMG_SHARED"; }; then
        if [[ "$DO_REBUILD" -eq 1 ]]; then
            if [[ -f "${FS_BACKEND_DIR}/Dockerfile.wheel" ]]; then
                log "building ${IMG_SHARED} (FS_BACKEND_DIR=${FS_BACKEND_DIR})"
                # When a vLLM version is pinned, match the compiled wheel's torch
                # ABI to that base image by probing its torch/CUDA.
                declare -a ss_env=(FS_BACKEND_DIR="$FS_BACKEND_DIR" RUNTIME_IMG="$IMG_SHARED")
                if [[ -n "$VLLM_VERSION" ]]; then
                    ss_env+=(VLLM_VERSION="$VLLM_VERSION")
                    log "sharedstorage: probing torch in vllm/vllm-openai:v${VLLM_VERSION}"
                    # NB: the vllm-openai base image has an ENTRYPOINT that wraps
                    # args (`vllm ...`), so probe with --entrypoint python3 or the
                    # command never runs and the probe comes back empty.
                    probe="$(command podman run --rm --entrypoint python3 "docker.io/vllm/vllm-openai:v${VLLM_VERSION}" -c \
                        'import torch;print(torch.__version__.split("+")[0]);print((torch.version.cuda or "").replace(".",""))' 2>/dev/null)"
                    tv="$(echo "$probe" | sed -n 1p)"; cd_digits="$(echo "$probe" | sed -n 2p)"
                    if [[ -n "$tv" && -n "$cd_digits" ]]; then
                        log "sharedstorage: base torch=${tv} cuda=cu${cd_digits}"
                        ss_env+=(TORCH_VERSION="$tv" TORCH_CUDA_INDEX="cu${cd_digits}")
                    else
                        warn "sharedstorage: torch probe failed — using build-sharedstorage.sh defaults (may mismatch ABI; set TORCH_* / CUDA_BASE_TAG)"
                    fi
                fi
                ( cd "$SCRIPT_DIR" && env "${ss_env[@]}" bash build-sharedstorage.sh ) \
                    > "${LOGDIR}/build-sharedstorage.log" 2>&1 \
                    || ss_skip="build failed (see build-sharedstorage.log)"
            else
                ss_skip="image missing and FS_BACKEND_DIR '${FS_BACKEND_DIR}' has no Dockerfile.wheel"
            fi
        else
            ss_skip="image ${IMG_SHARED} missing (pass --rebuild with FS_BACKEND_DIR set)"
        fi
    fi
    if [[ -n "$ss_skip" ]]; then
        record "SharedStorage" "SKIPPED" "" "" "" "" "" "$ss_skip" ""
        warn "SharedStorage SKIPPED: $ss_skip"
    else
        mkdir -p "${SHARED_FS}/shared-kv"
        dev="$(iostat_dev)"
        run_container_bench "SharedStorage" "$IMG_SHARED" \
            -v "${SHARED_FS}:/mnt/fs-backend-bench:z" \
            -e "DRAM=${DRAM}" \
            -e "DISK_DEV=${dev}" \
            -e "SKIP_PREFLIGHT=1"
    fi
fi

# ══ Tiered-CPU-FS (CPU primary + FS secondary) ═══════════════════════════════
# vLLM 0.23+ path: the native TieringOffloadingManager — CPU tier as primary, a
# filesystem tier as secondary. Reuses the CPUOffload image (same
# OffloadingConnector); the only difference is SECONDARY_TIER=fs, which selects
# TieringOffloadingSpec + the fs secondary written to FS_ROOT_DIR on the RAID0/XFS
# group. Runs in the same kernel-nvme/RAID0 phase as SharedStorage (after
# Certus-SPDK + free_1g_hugepages).
if want tiered-cpu-fs; then
    t_skip=""
    # Native TieringOffloadingSpec requires vLLM >= 0.23 (SharedStorage covers older).
    if [[ -n "$VLLM_VERSION" ]]; then
        _mm="${VLLM_VERSION%.*}"
        _min="$(printf '%s\n0.23\n' "$_mm" | sort -V | head -1)"
        [[ "$_min" == "$_mm" && "$_mm" != "0.23" ]] && \
            t_skip="Tiered-CPU-FS needs vLLM >= 0.23 (got ${VLLM_VERSION}); use SharedStorage for older"
    fi
    # Bring the shared group up as kernel nvme + RAID0/XFS at $SHARED_FS (the fs tier).
    if [[ -z "$t_skip" ]] && ! reconfigure sharedstorage; then
        t_skip="host reconfigure -> RAID0/XFS failed (see reconfigure-sharedstorage.log)"
    elif [[ -z "$t_skip" && ! -d "$SHARED_FS" ]]; then
        t_skip="'$SHARED_FS' not present after reconfigure (see reconfigure-sharedstorage.log)"
    fi
    # Reuses the CPUOffload image. Under --rebuild, force a fresh build the same
    # way nooffload/cpuoffload do: build_offload is memoized per tag, so if
    # CPUOffload already built it earlier this invocation this is a no-op reuse,
    # but --only tiered-cpu-fs (no CPUOffload) still gets a fresh build even when
    # a stale image already exists. Without --rebuild, run the existing image or
    # skip if missing.
    if [[ -z "$t_skip" ]]; then
        if [[ "$DO_REBUILD" -eq 1 ]]; then
            build_offload "$IMG_CPU" || \
                t_skip="image ${IMG_CPU} build failed (see build-offload.log)"
        elif ! img_exists "$IMG_CPU"; then
            t_skip="image ${IMG_CPU} missing (pass --rebuild to build it)"
        fi
    fi
    if [[ -n "$t_skip" ]]; then
        record "Tiered-CPU-FS" "SKIPPED" "" "" "" "" "" "$t_skip" ""
        warn "Tiered-CPU-FS SKIPPED: $t_skip"
    else
        # fs secondary-tier root on the RAID0/XFS group, mounted into the container.
        mkdir -p "${SHARED_FS}/kv-tier"
        # The TieringOffloadingSpec CPU primary tier is a SINGLE mmap in /dev/shm
        # (/dev/shm/vllm_offload_*.mmap), sized to cpu_bytes_to_use and faulted in
        # with MADV_POPULATE_WRITE. The container's default /dev/shm is 64 MiB, so
        # populating a 16 GiB region dies with "OSError: [Errno 14] Bad address".
        # (Plain CPUOffload uses a CUDA pinned buffer, not /dev/shm, so it is fine.)
        # Give /dev/shm the tier size + 2 GiB headroom.
        tier_shm=$((CPU_BYTES + 2 * (1 << 30)))
        # DISK_DEV lets the runner snapshot /sys/block/<dev>/stat per round so the
        # fs secondary tier's real SSD read/write is recorded (like SharedStorage).
        # Resolve the live backing device (nvme0n1 single-drive, mdN for RAID0).
        run_container_bench "Tiered-CPU-FS" "$IMG_CPU" \
            --shm-size="${tier_shm}" \
            -v "${SHARED_FS}:/mnt/fs-tier:z" \
            -e "CPU_BYTES=${CPU_BYTES}" \
            -e "SECONDARY_TIER=fs" \
            -e "FS_ROOT_DIR=/mnt/fs-tier/kv-tier" \
            -e "DISK_DEV=$(iostat_dev)"
    fi
fi

# ── GPU utilization report (stop the sampler first so the CSV is complete) ─────
stop_gpu_sampler
gpu_report

# ── Emit results.json ─────────────────────────────────────────────────────────
json="${LOGDIR}/results.json"
{
    echo "{"
    echo "  \"vllm_version\": $([[ -n "$VLLM_VERSION" ]] && echo "\"${VLLM_VERSION}\"" || echo null),"
    # Record the model actually SERVED. The synthetic-agentic arm serves the
    # -Instruct variant (SA_MODEL) rather than the base --model, so the slide
    # subtitle must name that, not ${MODEL}.
    echo "  \"model\": \"$([[ "$WORKLOAD_NAME" == "synthetic-agentic" ]] && echo "${SA_MODEL}" || echo "${MODEL}")\","
    echo "  \"num_convs\": ${NUM_CONVS},"
    echo "  \"max_rounds\": ${MAX_ROUNDS},"
    echo "  \"output_tokens\": ${OUTPUT_TOKENS},"
    echo "  \"logdir\": \"${LOGDIR}\","
    echo "  \"variants\": ["
    n=${#R_VARIANT[@]}
    for i in "${!R_VARIANT[@]}"; do
        printf '    %s' "$(variant_json \
            "${R_VARIANT[$i]}" "${R_STATUS[$i]}" "${R_WALL[$i]}" "${R_ROUNDS[$i]}" \
            "${R_GENS[$i]}" "${R_TPS[$i]}" "${R_NATIVE[$i]}" "${R_REASON[$i]}" "${R_LOG[$i]}")"
        [[ $((i+1)) -lt $n ]] && echo "," || echo ""
    done
    echo "  ]"
    echo "}"
} > "$json"

# ── Human table ───────────────────────────────────────────────────────────────
echo ""
echo "=============================== KV-Offload Profile ==============================="
echo "model=$([[ "$WORKLOAD_NAME" == "synthetic-agentic" ]] && echo "${SA_MODEL}" || echo "${MODEL}")  num_convs=${NUM_CONVS}  output_tokens=${OUTPUT_TOKENS}${VLLM_VERSION:+  vllm=${VLLM_VERSION}}"
echo "logdir=${LOGDIR}"
echo ""
printf "%-15s %-10s %10s %7s %8s %10s\n" "Variant" "Status" "wall(s)" "rounds" "gens" "tokens/s"
printf "%-15s %-10s %10s %7s %8s %10s\n" "---------------" "----------" "----------" "-------" "--------" "----------"
for i in "${!R_VARIANT[@]}"; do
    if [[ "${R_STATUS[$i]}" == "OK" ]]; then
        printf "%-15s %-10s %10s %7s %8s %10s\n" \
            "${R_VARIANT[$i]}" "OK" "${R_WALL[$i]:--}" "${R_ROUNDS[$i]:--}" "${R_GENS[$i]:--}" "${R_TPS[$i]:--}"
    else
        printf "%-15s %-10s %s\n" "${R_VARIANT[$i]}" "${R_STATUS[$i]}" "(${R_REASON[$i]})"
    fi
done
echo "================================================================================="
echo "results.json    -> ${json}"
echo "per-variant     -> ${LOGDIR}/result-<variant>.json"
