#!/bin/bash
# run-longdoc-tier-sweep.sh — long-doc-qa counterpart of the Granite 32 GB m2000 EDF
# OTel sweep: the same three KV tiers (certus / cputier / DRAM-only), 3 systems x
# 2 interleaved passes, but driven by LMCache's long_doc_qa.py client against
# `vllm serve` instead of the in-process OTel replay driver.
#
#   ./run-longdoc-tier-sweep.sh                       # full sweep (defaults below)
#   SMOKE=1 ./run-longdoc-tier-sweep.sh               # 4 docs x 2k, 1 pass, no cooldown
#   SYSTEMS_P1="certus" PASSES=1 ./run-longdoc-tier-sweep.sh
#
# Per arm:
#   certus  : certus-server-yaml (SERVER_BIN, 4 NVMe, MEMORY_TIER_SIZE DRAM tier,
#             eviction 0.9, formatted fresh) + run-serve-certus-shmq.sh
#   cputier : run-serve-cputier.sh FS_TIER=1 (CPU_BYTES pinned DRAM + fresh fs tier
#             dir on /raid0, a 4-NVMe RAID0)
#   cpuonly : run-serve-cputier.sh FS_TIER=0 (CPUOffloadingSpec, DRAM only)
# All arms: same image family (vLLM 0.30 with the kvload-HOL scheduler fix, md5
# checked in the running container), same vllm serve flags, max_num_seqs = INFLIGHT.
#
# Writes ${ROOT}/pass<P>/<system>/{serve.log,certus-server.log,client.log,
# warmup_round.csv,query_round.csv,metrics-{before,after}.prom,arm.env} and
# ${ROOT}/arms.tsv. Summarize with summarize-longdoc-tier-sweep.py ${ROOT}.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${HERE}/../.." && pwd)"
SERVE_DIR="${REPO_ROOT}/benchmarks/ccweka-conc-aiperf"

# ── Workload (long-doc-qa) ───────────────────────────────────────────────────
NUM_DOCUMENTS="${NUM_DOCUMENTS:-32}"
DOCUMENT_LENGTH="${DOCUMENT_LENGTH:-28000}"
REPEAT_COUNT="${REPEAT_COUNT:-4}"
REPEAT_MODE="${REPEAT_MODE:-random}"
SHUFFLE_SEED="${SHUFFLE_SEED:-0}"
OUTPUT_LEN="${OUTPUT_LEN:-100}"
INFLIGHT="${INFLIGHT:-16}"
CLIENT_TIMEOUT="${CLIENT_TIMEOUT:-5400}"

# ── Engine (matches the m2000 arms) ──────────────────────────────────────────
export MODEL="${MODEL:-ibm-granite/granite-4.1-8b}"
export SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-granite-4.1-8b}"
export MAX_MODEL_LEN="${MAX_MODEL_LEN:-32768}"
export GPU_MEM_UTIL="${GPU_MEM_UTIL:-0.90}"
export DTYPE="${DTYPE:-float16}"
export PORT="${PORT:-8000}"
export VLLM_FIX3=0                     # not applied in m2000 (and upstream in 0.30)
export EXTRA_SERVE_ARGS="--max-num-seqs ${INFLIGHT}"

# ── Tiers ────────────────────────────────────────────────────────────────────
TIER_GB="${TIER_GB:-32}"
SERVER_BIN="${SERVER_BIN:-/mnt/certus1/dwaddington-spdk-tier128/certus/target/release/certus-server-yaml}"
DEVICE_PCIS="${DEVICE_PCIS:-0000:61:00.0 0000:62:00.0 0000:63:00.0 0000:64:00.0}"
SHM_PATH="${SHM_PATH:-/dev/shm/certus-shmq}"
FS_TIER_ROOT="${FS_TIER_ROOT:-/raid0/longdoc-fs-tier}"
IMAGE_CERTUS="${IMAGE_CERTUS:-localhost/certus-shmq-connector:vllm0.30.0}"
IMAGE_CPUTIER="${IMAGE_CPUTIER:-localhost/certus-offload:vllm0.30.0}"
SCHED_MD5="a01271366fcb7ec89237c795b8565151"   # patched vllm/v1/core/sched/scheduler.py
SCHED_PATH="/usr/local/lib/python3.12/dist-packages/vllm/v1/core/sched/scheduler.py"

# ── Schedule ─────────────────────────────────────────────────────────────────
PASSES="${PASSES:-1 2}"
SYSTEMS_P1="${SYSTEMS_P1:-cputier cpuonly certus}"
SYSTEMS_P2="${SYSTEMS_P2:-certus cpuonly cputier}"
COOLDOWN_S="${COOLDOWN_S:-600}"
if [[ "${SMOKE:-0}" == 1 ]]; then
  NUM_DOCUMENTS=4 DOCUMENT_LENGTH=2000 REPEAT_COUNT=2 PASSES=1 COOLDOWN_S=0 CLIENT_TIMEOUT=900
fi
ROOT="${ROOT:-/mnt/certus1/vllm-serve-matrix/longdoc-granite-${TIER_GB}g-$([[ ${SMOKE:-0} == 1 ]] && echo smoke-)$(date +%Y%m%d_%H%M%S)}"
mkdir -p "$ROOT"
LOGF="$ROOT/sweep.log"
log() { echo "[$(date +%H:%M:%S)] $*" | tee -a "$LOGF"; }

# ── Helpers ──────────────────────────────────────────────────────────────────
SERVE_PID="" ; SERVER_PID=""
gpu_used() { nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i 0 2>/dev/null || echo -1; }
api_up() { curl -sf -m 5 "http://127.0.0.1:${PORT}/v1/models" >/dev/null; }
scrape() { curl -sf -m 20 "http://127.0.0.1:${PORT}/metrics" > "$1" || log "WARN: metrics scrape failed ($1)"; }
ctr_of() { podman ps --filter "ancestor=$1" --format '{{.ID}}' | head -1; }

stop_serve() {
  local img="$1"
  [[ -n "$SERVE_PID" ]] || return 0
  # The container may still be starting; keep stopping until none of $img is left.
  local c
  for _ in $(seq 1 30); do
    c="$(ctr_of "$img")"
    [[ -z "$c" ]] && ! kill -0 "$SERVE_PID" 2>/dev/null && break
    [[ -n "$c" ]] && podman stop -t 60 "$c" >/dev/null 2>&1
    sleep 2
  done
  kill -0 "$SERVE_PID" 2>/dev/null && kill -KILL -- -"$SERVE_PID" 2>/dev/null
  wait "$SERVE_PID" 2>/dev/null; SERVE_PID=""
  for _ in $(seq 1 60); do (( $(gpu_used) < 1000 )) && break; sleep 2; done
}
stop_server() {
  pgrep -f "certus-server-yaml.*--shm-path ${SHM_PATH}" >/dev/null || { SERVER_PID=""; return 0; }
  pkill -TERM -f "certus-server-yaml.*--shm-path ${SHM_PATH}" 2>/dev/null
  for _ in $(seq 1 60); do pgrep -f "certus-server-yaml.*--shm-path ${SHM_PATH}" >/dev/null || break; sleep 1; done
  pkill -KILL -f "certus-server-yaml.*--shm-path ${SHM_PATH}" 2>/dev/null
  # Drives must be released before the next server binds them.
  local vfio=() g
  for d in $DEVICE_PCIS; do g=$(basename "$(readlink -f /sys/bus/pci/devices/$d/iommu_group)"); vfio+=("/dev/vfio/$g"); done
  for _ in $(seq 1 120); do fuser -s "${vfio[@]}" 2>/dev/null || break; sleep 0.5; done
  [[ -n "$SERVER_PID" ]] && wait "$SERVER_PID" 2>/dev/null
  SERVER_PID=""
}
cleanup() { stop_serve "$IMAGE_CERTUS"; stop_serve "$IMAGE_CPUTIER"; stop_server; }
trap 'log "interrupted"; cleanup; exit 130' INT TERM

preflight() {
  local bad=0
  (( $(gpu_used) < 1000 )) || { log "FAIL: GPU 0 in use ($(gpu_used) MiB)"; bad=1; }
  ss -ltn | grep -q ":${PORT} " && { log "FAIL: port ${PORT} busy"; bad=1; }
  pgrep -f 'certus-server' >/dev/null && { log "FAIL: a certus-server is running"; bad=1; }
  [[ -x "$SERVER_BIN" ]] || { log "FAIL: no SERVER_BIN $SERVER_BIN"; bad=1; }
  local hp; hp=$(cat /sys/devices/system/node/node0/hugepages/hugepages-1048576kB/free_hugepages)
  (( hp >= TIER_GB + 4 )) || { log "FAIL: node0 free 1G hugepages ${hp} < $((TIER_GB + 4))"; bad=1; }
  for img in "$IMAGE_CERTUS" "$IMAGE_CPUTIER"; do
    [[ "$(podman image inspect "$img" --format '{{index .Labels "org.certus.vllm-fix-kvload-hol"}}' 2>/dev/null)" == 1 ]] \
      || { log "FAIL: $img lacks the kvload-hol scheduler fix label"; bad=1; }
  done
  return $bad
}

run_arm() {  # <pass> <system>
  local pass="$1" sys="$2" dir="$ROOT/pass$1/$2" img rc=0
  mkdir -p "$dir"
  log "=== pass$pass $sys -> $dir"
  preflight || { log "preflight failed; skipping arm"; return 2; }
  { echo "SYSTEM=$sys"; echo "PASS=$pass"; echo "MODEL=$MODEL"; echo "TIER_GB=$TIER_GB"
    echo "NUM_DOCUMENTS=$NUM_DOCUMENTS"; echo "DOCUMENT_LENGTH=$DOCUMENT_LENGTH"
    echo "REPEAT_COUNT=$REPEAT_COUNT"; echo "REPEAT_MODE=$REPEAT_MODE"; echo "SHUFFLE_SEED=$SHUFFLE_SEED"
    echo "OUTPUT_LEN=$OUTPUT_LEN"; echo "INFLIGHT=$INFLIGHT"; echo "MAX_MODEL_LEN=$MAX_MODEL_LEN"
    echo "GPU_MEM_UTIL=$GPU_MEM_UTIL"; echo "DTYPE=$DTYPE"; echo "DEVICE_PCIS=$DEVICE_PCIS"
    echo "SERVER_BIN=$SERVER_BIN"; echo "GIT_HEAD=$(git -C "$REPO_ROOT" rev-parse --short HEAD)"
    echo "START=$(date -Is)"; } > "$dir/arm.env"

  case "$sys" in
    certus)
      img="$IMAGE_CERTUS"
      rm -f "$SHM_PATH"
      SERVER_BIN="$SERVER_BIN" MEMORY_TIER_SIZE="${TIER_GB}G" SHM_PATH="$SHM_PATH" DEVICE_PCIS="$DEVICE_PCIS" \
        EVICTION_THRESHOLD=0.9 setsid "${SERVE_DIR}/start-certus-optimized.sh" > "$dir/certus-server.log" 2>&1 &
      SERVER_PID=$!
      local up=0
      for _ in $(seq 1 180); do
        kill -0 "$SERVER_PID" 2>/dev/null || break
        [[ -e "$SHM_PATH" ]] && grep -q "serving" "$dir/certus-server.log" && { up=1; break; }
        sleep 1
      done
      (( up )) || { log "certus-server did not come up (see certus-server.log)"; stop_server; echo "RC=3" >> "$dir/arm.env"; return 3; }
      log "certus-server serving (pid $SERVER_PID)"
      IMAGE="$img" setsid "${SERVE_DIR}/run-serve-certus-shmq.sh" > "$dir/serve.log" 2>&1 &
      SERVE_PID=$! ;;
    cputier|cpuonly)
      img="$IMAGE_CPUTIER"
      local fs=1 tier=""; [[ "$sys" == cpuonly ]] && fs=0
      if (( fs )); then
        tier="$FS_TIER_ROOT/pass${pass}-${sys}"
        [[ -e "$tier" ]] && { log "tier dir $tier exists; refusing"; return 2; }
        mkdir -p "$tier"; echo "FS_TIER_DIR=$tier" >> "$dir/arm.env"
      fi
      IMAGE="$img" FS_TIER="$fs" FS_TIER_HOST="${tier:-/raid0/kv-fs-tier-unused}" \
        CPU_BYTES=$(( TIER_GB * (1 << 30) )) \
        setsid "${SERVE_DIR}/run-serve-cputier.sh" > "$dir/serve.log" 2>&1 &
      SERVE_PID=$! ;;
  esac

  local up=0
  for _ in $(seq 1 900); do
    kill -0 "$SERVE_PID" 2>/dev/null || break
    api_up && { up=1; break; }
    sleep 1
  done
  if (( ! up )); then
    log "vllm serve did not come up (see serve.log)"; stop_serve "$img"; stop_server
    echo "RC=4" >> "$dir/arm.env"; return 4
  fi
  local c md5; c="$(ctr_of "$img")"
  md5="$(podman exec "$c" md5sum "$SCHED_PATH" 2>/dev/null | awk '{print $1}')"
  echo "SCHED_MD5=$md5" >> "$dir/arm.env"
  if [[ "$md5" != "$SCHED_MD5" ]]; then
    log "FAIL: scheduler md5 $md5 != patched $SCHED_MD5; aborting arm"
    stop_serve "$img"; stop_server; echo "RC=5" >> "$dir/arm.env"; return 5
  fi
  log "vllm serve up; patched scheduler verified ($md5)"

  scrape "$dir/metrics-before.prom"
  ( cd "$dir" && timeout "$CLIENT_TIMEOUT" python3 "${HERE}/long_doc_qa.py" \
      --base-url "http://127.0.0.1:${PORT}/v1" --model "$SERVED_MODEL_NAME" \
      --num-documents "$NUM_DOCUMENTS" --document-length "$DOCUMENT_LENGTH" \
      --repeat-count "$REPEAT_COUNT" --repeat-mode "$REPEAT_MODE" --shuffle-seed "$SHUFFLE_SEED" \
      --output-len "$OUTPUT_LEN" --max-inflight-requests "$INFLIGHT" \
      --output responses.txt --json-output ) > "$dir/client.log" 2>&1
  rc=$?
  scrape "$dir/metrics-after.prom"
  log "client rc=$rc  ($(grep -E 'Query round mean TTFT|Query round time' "$dir/client.log" | sed 's/\x1b\[[0-9;]*m//g' | tr '\n' ' '))"

  stop_serve "$img"
  [[ "$sys" == certus ]] && stop_server
  if [[ -n "${tier:-}" && -d "$tier" ]]; then
    du -sh "$tier" > "$dir/fs-tier-size.txt" 2>/dev/null; rm -rf "$tier"
  fi
  { echo "END=$(date -Is)"; echo "RC=$rc"; } >> "$dir/arm.env"
  return $rc
}

# ── Main ─────────────────────────────────────────────────────────────────────
log "sweep root $ROOT  docs=${NUM_DOCUMENTS}x${DOCUMENT_LENGTH} repeat=${REPEAT_COUNT} (${REPEAT_MODE}) out=${OUTPUT_LEN} inflight=${INFLIGHT} tier=${TIER_GB}G"
IDX="$ROOT/arms.tsv"
[[ -f "$IDX" ]] || printf 'pass\tsystem\tstart\tend\trc\tdir\n' > "$IDX"
first=1
for pass in $PASSES; do
  if [[ "$pass" == 1 ]]; then order="$SYSTEMS_P1"; else order="$SYSTEMS_P2"; fi
  for sys in $order; do
    (( first )) || { log "cooldown ${COOLDOWN_S}s"; sleep "$COOLDOWN_S"; }
    first=0
    start=$(date -Is)
    run_arm "$pass" "$sys"; rc=$?
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$pass" "$sys" "$start" "$(date -Is)" "$rc" "$ROOT/pass$pass/$sys" >> "$IDX"
  done
done
log "ALL DONE"
