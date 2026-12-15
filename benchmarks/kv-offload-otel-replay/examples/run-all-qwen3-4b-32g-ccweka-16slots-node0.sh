#!/bin/bash
# CC-weka EDF sweep with 16 slots on node0: Qwen3-4B-Instruct-2507, 131k window, 1-token
# outputs, block-exact prefix replay (weka_corpus.py), 32 GB DRAM tier, 7.5 conv/min
# releases, gaps capped 300 s, 7200 s arms, window from 1800 s. Settings of the node4
# 1-slot sweep (sweep-qwen3-4b-32g-ccweka/run-all.sh) except:
#   SLOTS=16 (MAX_NUM_SEQS follows); node0 hardware: certus-server-yaml (32 channels) on
#   4 NVMe, cputier fs tier on /raid0 (4-NVMe RAID0); vLLM 0.30.0 images with the
#   kvload-HOL scheduler fix (the node4 images were stock; 2 slots wedged stock cputier).
# Smoke: 16 convs released at t=0, 360 s, each system; the sweep runs only if all pass.
#
#   ./run-all-qwen3-4b-32g-ccweka-16slots-node0.sh
#   SMOKE_ONLY=1 ./run-all-qwen3-4b-32g-ccweka-16slots-node0.sh
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$HERE" || exit 1

export MODEL=Qwen/Qwen3-4B-Instruct-2507 MAX_MODEL_LEN=131072 CONTEXT_CAP=130560 SLOTS=16
export OTEL_HOST=${OTEL_HOST:-/mnt/certus1/traces/cc-traces-weka-062126.trunc262k-out1}
export SERVER_BIN=${SERVER_BIN:-/mnt/certus1/dwaddington-spdk-tier128/certus/target/release/certus-server-yaml}
export CERTUS_PCI="0000:61:00.0 0000:62:00.0 0000:63:00.0 0000:64:00.0"
export CHANNELS=32
export FS_TIER_ROOT=/raid0/otel-edf-cputier
export IMAGE_CERTUS=localhost/certus-otel-shmq-connector:vllm0.30.0
export IMAGE_CPUTIER=localhost/certus-otel-offload:vllm0.30.0
export MEM_TIER_SIZE=32G CPU_BYTES=$((32 * (1 << 30)))
export COOLDOWN_S=0
S=${SWEEP_ROOT:-/mnt/certus1/otel-edf-node0/sweep-qwen3-4b-32g-ccweka-16slots-$(date +%Y%m%d_%H%M%S)}
mkdir -p "$S/smoke" "$FS_TIER_ROOT"
P="$S/progress.log"
log() { echo "[$(date -Is)] $*" | tee -a "$P"; }

for img in "$IMAGE_CERTUS" "$IMAGE_CPUTIER"; do
  [[ "$(podman image inspect "$img" --format '{{index .Labels "org.certus.vllm-fix-kvload-hol"}}' 2>/dev/null)" == 1 ]] \
    || { log "FAIL: $img missing or lacks the kvload-hol fix label"; exit 1; }
done
f1=$(find "$OTEL_HOST" -maxdepth 1 -type f -name "*.json" -print -quit)
[[ -n "$f1" ]] && ls -Z "$f1" | grep -q container_file_t \
  || { log "FAIL: corpus not container-readable (chcon -R -t container_file_t $OTEL_HOST)"; exit 1; }

ok=1
for sys in cputier cpuonly certus; do
  R="$S/smoke/$sys"
  log "smoke start $sys"
  SYSTEM=$sys NUM_CONVS=16 TIME_SCALE=0 ARRIVAL_RATE_PER_MIN=0 DURATION_S=360 STEADY_STATE_START_S=60 \
    ARM_TIMEOUT=2400 ./run-otel-edf-arm.sh "$R" > "$R.arm.log" 2>&1
  rc=$?
  n=$(python3 -I -c "import json,glob; f=glob.glob('$R/*results.json'); print(len(json.load(open(f[0]))['edf']['turns']) if f else 0)" 2>/dev/null)
  log "smoke end $sys rc=$rc turns=$n"
  { [ "$rc" = 0 ] && [ "${n:-0}" -gt 0 ]; } || ok=0
  sleep 120
done
[ $ok = 1 ] || { log "SMOKE FAILED — sweep not started"; exit 1; }
[[ "${SMOKE_ONLY:-0}" == 1 ]] && { log "SMOKE OK (SMOKE_ONLY)"; exit 0; }

export STEADY_STATE_START_S=1800 DURATION_S=7200 SWEEP_ROOT="$S"
first=1
for pass in 1 2; do
  if [ "$pass" = 1 ]; then order="cputier cpuonly certus"; else order="certus cpuonly cputier"; fi
  for sys in $order; do
    [ $first = 1 ] || { log "cooldown 600s"; sleep 600; }
    first=0
    log "start pass$pass $sys"
    SYSTEM=$sys PASS=$pass POINTS="32:7.5" ./run-otel-edf-sweep.sh >> "$S/block-pass$pass-$sys.log" 2>&1
    log "end pass$pass $sys rc=$?"
  done
done
log "ALL DONE"
