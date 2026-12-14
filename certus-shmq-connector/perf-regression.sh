#!/bin/bash
# perf-regression.sh — A/B performance regression test for the certus-shmq
# connector on one GPU node.
#
# Runs the same multi-turn ShareGPT replay (run-bench.sh) RUNS times for a
# REFERENCE image and a CANDIDATE image, interleaved (ref, cand, ref, cand, ...)
# so slow drift on the node hits both sides equally. Every run gets a freshly
# started and formatted certus-server-yaml, so each starts from the same state.
# perf_regression.py then compares the medians and gates on:
#
#   output throughput (tok/s)       fail if > 5% lower
#   TTFT mean                       fail if > 10% higher
#   inter-token latency mean        fail if > 10% higher
#   Certus prefix-cache hit rate    fail if > 3 percentage points lower
#
# and reports (without gating) gen/s, TTFT p90, request latency, Certus
# load/store bytes per generation, and preemptions.
#
# Typical uses:
#   * a vLLM upgrade: REF = current newest supported version, CAND = new version,
#     both built from the same tree (build_connector_container.sh <ver>);
#   * a connector change: REF = image built from unstable, CAND = image built
#     from the branch, same vLLM version.
#
# Usage:
#   REF_IMAGE=localhost/certus-shmq-connector:vllm0.30.0 \
#   CAND_IMAGE=localhost/certus-shmq-connector:vllm0.35.0 \
#   DEVICE_PCI=0000:61:00.0 ./certus-shmq-connector/perf-regression.sh
#
# Required env:
#   REF_IMAGE, CAND_IMAGE   connector images (see build_connector_container.sh)
#   DEVICE_PCI              NVMe BDF for certus-server, already bound to vfio-pci.
#                           *** It is FORMATTED on every run: all data on it is
#                           destroyed. *** Pick one on the GPU's NUMA node.
# Optional env (defaults shown):
#   RUNS=3                  runs per side
#   OUT_DIR=perf-regression-<timestamp>   logs + summary.md/summary.json
#   REF_LABEL / CAND_LABEL  names in the report (default: the image refs)
#   REF_ENV / CAND_ENV      space-separated KEY=VALUE settings for one side's
#                           run-bench.sh only, e.g. CAND_ENV="CONNECTOR_SRC=$PWD/certus_shmq_connector"
#                           to test a connector change without rebuilding the image
#   TOLERANCES=""           space-separated KEY=VALUE gate overrides passed to
#                           perf_regression.py, e.g. "output_tok_per_s=0.08 ttft_p90_s=0.2"
#   SERVER_BIN=<repo>/target/release/certus-server-yaml  (CERTUS_PROFILE=full build)
#   CERTUS_PROFILE=full     MEMORY_TIER_SIZE=2G  CHANNELS=32
#   SERVER_LD_LIBRARY_PATH  extra library path for the server (e.g. GDRCopy's dir)
#   SERVER_START_SECS=120   how long to wait for the server's mailbox
#   RUN_TIMEOUT=3000        seconds per client run
#   Workload (forwarded to run-bench.sh; keep identical across compared runs):
#   MODEL=NousResearch/Meta-Llama-3-8B-Instruct  NUM_CONVS=100  MAX_ROUNDS=6
#   GPU_KV_GB=2 (small GPU KV cache so most KV goes through Certus)  GPU=0
#   TEMPERATURE=0 (greedy, so every run replays the same conversations)
#   SEED=1234 (vLLM engine + sampler seed)  LONGDOC_SEED=1234 (long-doc-qa corpus)
#   WORKLOAD_NAME (default: the image's ShareGPT 12-turn set), e.g. long-doc-qa
#   with LONGDOC_DOC_TOKENS / LONGDOC_QUESTIONS / LONGDOC_NUM_DOCS
#   plus anything run-bench.sh reads: PODMAN_STORE, PODMAN_RUNROOT, HF_CACHE, ...
#
# Exit status: 0 = no regression, 1 = regression, 2 = a run or the setup failed.
#
# The server runs as root (DPDK needs physical addresses); the script uses sudo
# when not already root. It refuses to start if another certus-server is running
# or the mailbox path already exists, rather than killing someone else's server.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

die() { echo "perf-regression: error: $*" >&2; exit 2; }
log() { echo "[perf-regression] $*" >&2; }

: "${REF_IMAGE:?set REF_IMAGE (reference connector image)}"
: "${CAND_IMAGE:?set CAND_IMAGE (candidate connector image)}"
: "${DEVICE_PCI:?set DEVICE_PCI (NVMe BDF bound to vfio-pci; it is formatted on every run)}"
RUNS="${RUNS:-3}"
OUT_DIR="${OUT_DIR:-perf-regression-$(date +%Y%m%d-%H%M%S)}"
REF_LABEL="${REF_LABEL:-${REF_IMAGE}}"
CAND_LABEL="${CAND_LABEL:-${CAND_IMAGE}}"
SERVER_BIN="${SERVER_BIN:-${REPO_ROOT}/target/release/certus-server-yaml}"
CERTUS_PROFILE="${CERTUS_PROFILE:-full}"
MEMORY_TIER_SIZE="${MEMORY_TIER_SIZE:-2G}"
CHANNELS="${CHANNELS:-32}"
SHM_PATH="${SHM_PATH:-/dev/shm/certus-shmq}"
SERVER_START_SECS="${SERVER_START_SECS:-120}"
RUN_TIMEOUT="${RUN_TIMEOUT:-3000}"
export MODEL="${MODEL:-NousResearch/Meta-Llama-3-8B-Instruct}"
export NUM_CONVS="${NUM_CONVS:-100}"
export MAX_ROUNDS="${MAX_ROUNDS:-6}"
export GPU_KV_GB="${GPU_KV_GB:-2}"
# Greedy sampling: the replay appends each reply to the next prompt, so with
# sampling the two sides would replay different conversations after round 1.
export TEMPERATURE="${TEMPERATURE:-0}"
# Fixed vLLM engine + sampler seed, and (for WORKLOAD_NAME=long-doc-qa) corpus seed.
export SEED="${SEED:-1234}"
export LONGDOC_SEED="${LONGDOC_SEED:-1234}"
export GPU="${GPU:-0}"
export SHM_PATH

[[ "${RUNS}" =~ ^[1-9][0-9]*$ ]] || die "RUNS must be a positive integer (got '${RUNS}')"
SUDO=(); [[ ${EUID} -ne 0 ]] && SUDO=(sudo)

# ── Preflight ──
[[ -x "${SERVER_BIN}" ]] || die "server binary not found: ${SERVER_BIN}
  build it with: CERTUS_PROFILE=full cargo build -r -p certus-server-yaml"
dev="/sys/bus/pci/devices/${DEVICE_PCI}"
[[ -d "${dev}" ]] || die "no PCI device ${DEVICE_PCI}"
drv="$(basename "$(readlink "${dev}/driver" 2>/dev/null)" 2>/dev/null)"
[[ "${drv}" == "vfio-pci" ]] || die "${DEVICE_PCI} is bound to '${drv:-none}', not vfio-pci
  bind it with: sudo scripts/spdk-scripts/bind_vfio.sh bind ${DEVICE_PCI}"
# Match the process name, not -f: a shell whose command line merely mentions
# the binary (e.g. ssh host 'SERVER_BIN=.../certus-server-yaml ...') must not count.
if pgrep certus-server >/dev/null; then
    die "a certus-server is already running (pid $(pgrep certus-server | head -1)); stop it first"
fi
[[ -e "${SHM_PATH}" ]] && die "mailbox ${SHM_PATH} already exists (another server, or a stale file to remove)"
"${SUDO[@]}" true || die "sudo is required to run certus-server"
command -v python3 >/dev/null || die "python3 not found"

mkdir -p "${OUT_DIR}" || die "cannot create ${OUT_DIR}"
OUT_DIR="$(cd "${OUT_DIR}" && pwd)"

SERVER_PID=""
stop_server() {
    [[ -n "${SERVER_PID}" ]] || return 0
    "${SUDO[@]}" kill -TERM "${SERVER_PID}" 2>/dev/null
    for _ in $(seq 1 15); do "${SUDO[@]}" kill -0 "${SERVER_PID}" 2>/dev/null || break; sleep 1; done
    "${SUDO[@]}" kill -KILL "${SERVER_PID}" 2>/dev/null
    for _ in $(seq 1 10); do "${SUDO[@]}" kill -0 "${SERVER_PID}" 2>/dev/null || break; sleep 1; done
    SERVER_PID=""
    "${SUDO[@]}" rm -f "${SHM_PATH}"
    sleep 2   # let the vfio group be released before the next attach
}
trap stop_server EXIT
trap 'log "interrupted"; exit 2' INT TERM

start_server() {  # $1 = server log path
    local ld="${SERVER_LD_LIBRARY_PATH:+LD_LIBRARY_PATH=${SERVER_LD_LIBRARY_PATH}}"
    SERVER_PID="$("${SUDO[@]}" bash -c "${ld} CERTUS_PROFILE=${CERTUS_PROFILE} nohup '${SERVER_BIN}' \
        --memory-tier-size ${MEMORY_TIER_SIZE} --shm-path '${SHM_PATH}' --channels ${CHANNELS} \
        --format --device-pci ${DEVICE_PCI} > '$1' 2>&1 & echo \$!")"
    for _ in $(seq 1 "${SERVER_START_SECS}"); do
        [[ -e "${SHM_PATH}" ]] && break
        "${SUDO[@]}" kill -0 "${SERVER_PID}" 2>/dev/null || break
        sleep 1
    done
    if [[ ! -e "${SHM_PATH}" ]]; then
        log "server did not create ${SHM_PATH}; last lines of $1:"
        tail -20 "$1" >&2
        return 1
    fi
    # The client container runs rootless; let it map the root-owned mailbox.
    "${SUDO[@]}" chmod 666 "${SHM_PATH}"
}

run_one() {  # $1 = side (ref|cand), $2 = image, $3 = iteration, $4 = side env
    local d="${OUT_DIR}/$1-$3"
    local -a side_env=()
    read -r -a side_env <<< "${4:-}"
    mkdir -p "${d}"
    log "run $3/${RUNS} $1: ${2}"
    start_server "${d}/server.log" || return 1
    env "${side_env[@]}" IMAGE="$2" timeout "${RUN_TIMEOUT}" "${SCRIPT_DIR}/run-bench.sh" > "${d}/client.log" 2>&1
    local rc=$?
    stop_server
    if [[ ${rc} -ne 0 ]]; then
        log "$1 run $3 failed (exit ${rc}$([[ ${rc} -eq 124 ]] && echo ", timed out after ${RUN_TIMEOUT}s")); see ${d}/client.log"
        tail -5 "${d}/client.log" >&2
        return 1
    fi
    grep -m1 -E "^\[run\] DONE" "${d}/client.log" >&2
}

{
    echo "date: $(date -Is)"
    echo "host: $(hostname)"
    echo "gpu: $(nvidia-smi --query-gpu=name,driver_version --format=csv,noheader 2>/dev/null | head -1)"
    echo "repo: $(git -C "${REPO_ROOT}" rev-parse --short HEAD 2>/dev/null) $(git -C "${REPO_ROOT}" status --porcelain 2>/dev/null | grep -q . && echo '(dirty)')"
    echo "reference: ${REF_LABEL} (${REF_IMAGE})"
    echo "candidate: ${CAND_LABEL} (${CAND_IMAGE})"
    echo "reference env: ${REF_ENV:-none}"
    echo "candidate env: ${CAND_ENV:-none}"
    echo "runs per side: ${RUNS}"
    echo "server: ${SERVER_BIN} profile=${CERTUS_PROFILE} device=${DEVICE_PCI} memory_tier=${MEMORY_TIER_SIZE} channels=${CHANNELS}"
    echo "workload: model=${MODEL} num_convs=${NUM_CONVS} max_rounds=${MAX_ROUNDS} gpu_kv_gb=${GPU_KV_GB} temperature=${TEMPERATURE} seed=${SEED}"
    echo "workload_name: ${WORKLOAD_NAME:-sharegpt (image default)}${WORKLOAD_NAME:+ longdoc_doc_tokens=${LONGDOC_DOC_TOKENS:-4000} longdoc_questions=${LONGDOC_QUESTIONS:-8} longdoc_num_docs=${LONGDOC_NUM_DOCS:-1000} longdoc_seed=${LONGDOC_SEED}}"
    echo "tolerance overrides: ${TOLERANCES:-none}"
} > "${OUT_DIR}/meta.txt"
log "results -> ${OUT_DIR}"

for i in $(seq 1 "${RUNS}"); do
    run_one ref "${REF_IMAGE}" "${i}" "${REF_ENV:-}" || exit 2
    run_one cand "${CAND_IMAGE}" "${i}" "${CAND_ENV:-}" || exit 2
done

tol_args=()
for t in ${TOLERANCES:-}; do tol_args+=(--tolerance "${t}"); done
python3 "${SCRIPT_DIR}/perf_regression.py" \
    --ref "${OUT_DIR}"/ref-*/client.log --cand "${OUT_DIR}"/cand-*/client.log \
    --ref-label "${REF_LABEL}" --cand-label "${CAND_LABEL}" \
    "${tol_args[@]}" --out-dir "${OUT_DIR}"
rc=$?
log "summary: ${OUT_DIR}/summary.md (exit ${rc})"
exit ${rc}
