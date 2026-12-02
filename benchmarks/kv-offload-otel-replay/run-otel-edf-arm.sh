#!/bin/bash
# run-otel-edf-arm.sh — run ONE arm of the Certus-vs-cputier EDF OTel replay.
#
#   SYSTEM=certus  ./run-otel-edf-arm.sh <out_dir>
#   SYSTEM=cputier ./run-otel-edf-arm.sh <out_dir>
#   SYSTEM=cpuonly ./run-otel-edf-arm.sh <out_dir>
#
# Both systems get identical vLLM / workload / scheduler settings (vLLM 0.30
# images, Qwen2.5-7B, EDF over request slots, same seeded release schedule); only
# the KV tier differs:
#   certus  : host certus-server, SPDK on CERTUS_PCI (3 NVMe, NUMA 0), MEM_TIER_SIZE
#             DRAM tier, formatted fresh at start. Client = certus-otel-shmq-connector.
#   cputier : vLLM TieringOffloadingSpec, CPU_BYTES pinned DRAM tier + fs tier in a
#             fresh per-arm dir under FS_TIER_ROOT (XFS on md0). Client = certus-otel-offload.
#   cpuonly : vLLM CPUOffloadingSpec, CPU_BYTES pinned DRAM tier only (no SSD tier;
#             evicted blocks are recomputed). Client = certus-otel-offload.
#
# Writes <out_dir>/{run.log,outer.log,server.log,*_results.json,arm.env}.
# Knobs (env, defaults below): NUM_CONVS, TIME_SCALE, SLOTS, ARRIVAL_RATE_PER_MIN,
# ARRIVAL_SEED, EDF_SLACK, MAX_GAP_S, DURATION_S, STEADY_STATE_START_S,
# MEM_TIER_SIZE / CPU_BYTES, ARM_TIMEOUT (hard kill, default DURATION_S + 1500).
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${HERE}/../.." && pwd)"

OUT="${1:?usage: SYSTEM=certus|cputier $0 <out_dir>}"
SYSTEM="${SYSTEM:?set SYSTEM=certus, cputier or cpuonly}"
mkdir -p "$OUT"

# ── Shared workload / engine settings (identical for both systems) ───────────
export OTEL_HOST="${OTEL_HOST:-/mnt/certus1/otel-syn-m200-n1000-weka}"
export NUM_CONVS="${NUM_CONVS:-}"
export TIME_SCALE="${TIME_SCALE:-1.0}"
# Native Qwen2.5 window: the corpus peaks at ~19.3k prompt tokens, so no YaRN.
export MAX_MODEL_LEN="${MAX_MODEL_LEN:-32768}"
export CONTEXT_CAP="${CONTEXT_CAP:-30000}"
export ADMIT_ORDER=edf
SLOTS="${SLOTS:-32}"
export ACTIVE_SESSIONS="$SLOTS"
export MAX_NUM_SEQS="${MAX_NUM_SEQS:-$SLOTS}"   # slots <= max_num_seqs keeps EDF in charge
export ARRIVAL_RATE_PER_MIN="${ARRIVAL_RATE_PER_MIN:-3.7}"
export ARRIVAL_SEED="${ARRIVAL_SEED:-0}"
export EDF_SLACK="${EDF_SLACK:-1.5}"
export MAX_GAP_S="${MAX_GAP_S:-300}"
export DURATION_S="${DURATION_S:-3600}"
export STEADY_STATE_START_S="${STEADY_STATE_START_S:-600}"
export GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.90}"
export PROM_PORT="${PROM_PORT:-8000}"
export DRIVER_SRC_OFFLOAD="${REPO_ROOT}/benchmarks/kv-offload-replay"
export RESULTS_HOST="$OUT"
export LOG="$OUT/run.log"
ARM_TIMEOUT="${ARM_TIMEOUT:-$(( ${DURATION_S%.*} + 1500 ))}"

# ── Per-system tier settings ─────────────────────────────────────────────────
MEM_TIER_SIZE="${MEM_TIER_SIZE:-32G}"
CPU_BYTES="${CPU_BYTES:-$((32 * (1 << 30)))}"
CERTUS_PCI="${CERTUS_PCI:-0000:61:00.0 0000:62:00.0 0000:63:00.0}"
FS_TIER_ROOT="${FS_TIER_ROOT:-/mnt/fs-backend-bench/otel-m200-cputier}"
SHM_PATH="${SHM_PATH:-/dev/shm/certus-shmq}"
# Default to the server relinked against the DPDK build with 260 GiB memseg caps
# (the repo's target/release binary predates it and cannot allocate a >= 32 GiB tier).
SERVER_BIN="${SERVER_BIN:-/mnt/certus1/otel-m200-edf/target/release/certus-server}"
CHANNELS="${CHANNELS:-8}"
DEFAULT_STORE=(--root "$(podman info --format '{{.Store.GraphRoot}}')"
               --runroot "$(podman info --format '{{.Store.RunRoot}}')")

env | grep -E '^(MODEL|OTEL_HOST|NUM_CONVS|TIME_SCALE|MAX_MODEL_LEN|CONTEXT_CAP|ADMIT_ORDER|ACTIVE_SESSIONS|MAX_NUM_SEQS|ARRIVAL_|EDF_|MAX_GAP_S|DURATION_S|STEADY_STATE_START_S|GPU_MEM_UTIL)=' \
  | sort > "$OUT/arm.env"
{ echo "SYSTEM=$SYSTEM"; echo "MEM_TIER_SIZE=$MEM_TIER_SIZE"; echo "CPU_BYTES=$CPU_BYTES"
  echo "CERTUS_PCI=$CERTUS_PCI"; echo "FS_TIER_ROOT=$FS_TIER_ROOT"
  echo "GIT_HEAD=$(git -C "$REPO_ROOT" rev-parse --short HEAD)$(git -C "$REPO_ROOT" diff --quiet || echo -dirty)"
  echo "START=$(date -Is)"; } >> "$OUT/arm.env"

SERVER_PID=""
stop_server() {
  [[ -z "$SERVER_PID" ]] && return 0
  if kill -0 "$SERVER_PID" 2>/dev/null; then
    kill -TERM "$SERVER_PID" 2>/dev/null
    for _ in $(seq 1 8); do kill -0 "$SERVER_PID" 2>/dev/null || break; sleep 1; done
    kill -0 "$SERVER_PID" 2>/dev/null && kill -9 "$SERVER_PID" 2>/dev/null
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  SERVER_PID=""
}
trap stop_server EXIT

case "$SYSTEM" in
  certus)
    [[ -x "$SERVER_BIN" ]] || { echo "error: no server binary at $SERVER_BIN" >&2; exit 1; }
    dev_flags=(); for d in $CERTUS_PCI; do dev_flags+=(--device-pci "$d"); done
    rm -f "$SHM_PATH"
    numactl --cpunodebind=0 --membind=0 "$SERVER_BIN" "${dev_flags[@]}" \
      --memory-tier-size "$MEM_TIER_SIZE" \
      --memory-tier-eviction-threshold "${EVICT_THRESH:-0.9}" \
      --shm-path "$SHM_PATH" --channels "$CHANNELS" \
      --poller-base-cpu "${POLLER_BASE_CPU:-2}" --shmq-poller-cpu "${SHMQ_POLLER_CPU:-6}" \
      --format > "$OUT/server.log" 2>&1 &
    SERVER_PID=$!
    up=0
    for _ in $(seq 1 "${SERVER_WAIT:-180}"); do
      kill -0 "$SERVER_PID" 2>/dev/null || break
      grep -q "serving" "$OUT/server.log" 2>/dev/null && { up=1; break; }
      sleep 1
    done
    [[ "$up" -eq 1 ]] || { echo "error: certus-server not serving (see $OUT/server.log)" >&2; exit 1; }
    echo "[arm] certus-server serving (pid $SERVER_PID)"
    IMAGE="${IMAGE_CERTUS:-localhost/certus-otel-shmq-connector:vllm0.30.0}" \
    PODMAN_STORE="${DEFAULT_STORE[1]}" PODMAN_RUNROOT="${DEFAULT_STORE[3]}" \
    DRIVER_SRC="$REPO_ROOT" SHM_PATH="$SHM_PATH" \
      timeout "$ARM_TIMEOUT" "$HERE/run-docker-otel-shmq-prom.sh" > "$OUT/outer.log" 2>&1
    rc=$?
    ;;
  cputier)
    tier="$FS_TIER_ROOT/$(basename "$OUT")"
    if [[ -e "$tier" ]]; then echo "error: tier dir $tier already exists" >&2; exit 1; fi
    mkdir -p "$tier"
    echo "FS_TIER_DIR=$tier" >> "$OUT/arm.env"
    IMAGE="${IMAGE_CPUTIER:-localhost/certus-otel-offload:vllm0.30.0}" \
    DRIVER_SRC="$DRIVER_SRC_OFFLOAD" CPU_BYTES="$CPU_BYTES" DISK_DIR_HOST="$tier" \
      timeout "$ARM_TIMEOUT" "$HERE/run-docker-otel-cputier-prom.sh" > "$OUT/outer.log" 2>&1
    rc=$?
    ;;
  cpuonly)
    # OFFLOAD_MODE unset + no SECONDARY_TIER/DISK_DIR = the offload runner's
    # CPUOffload branch (CPUOffloadingSpec, pinned host RAM).
    IMAGE="${IMAGE_CPUTIER:-localhost/certus-otel-offload:vllm0.30.0}" \
    DRIVER_SRC="$DRIVER_SRC_OFFLOAD" CPU_BYTES="$CPU_BYTES" \
    SECONDARY_TIER= DISK_DIR= OFFLOAD_MODE= \
      timeout "$ARM_TIMEOUT" "$HERE/run-docker-otel-offload-prom.sh" > "$OUT/outer.log" 2>&1
    rc=$?
    ;;
  *) echo "error: SYSTEM must be certus, cputier or cpuonly" >&2; exit 2 ;;
esac

echo "END=$(date -Is)" >> "$OUT/arm.env"
echo "RC=$rc" >> "$OUT/arm.env"
echo "[arm] $SYSTEM rc=$rc -> $OUT"
exit "$rc"
