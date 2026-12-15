#!/bin/bash
# Granite, 32 GB DRAM tier, synth-32convs-M2000 (post-fix generator, 2,536 turns)
# (/mnt/certus1/otel-synth-32convs-M2000-weka), EDF + recorded intervals (gaps capped 300 s).
# The m2000-n32 run's settings (examples/run-all-granite-32g-m2000-n32.sh) on node0:
# 3 systems x 2 interleaved passes, 600 s cooldown, arms run until every
# conversation finishes (DURATION_S safety cap).
#
# node0 differences vs the node4 m2000 run: certus-server-yaml (32 channels) on 4
# NVMe, cputier fs tier on /raid0 (4-NVMe RAID0), otel images rebuilt on vLLM 0.30.0
# WITH the kvload-HOL scheduler fix.
#
#   ./run-all-granite-32g-synth-m2000-node0.sh            # full sweep
#   SMOKE=1 ./run-all-granite-32g-synth-m2000-node0.sh    # 2 convs, 240 s, 1 pass
#
# Overrides: SERVER_BIN (e.g. a certus-server-yaml built with CERTUS_PROFILE=full-optimized
# for TinyLFU), SYSTEMS (default "cputier cpuonly certus"; pass 2 runs them reversed),
# TAG (appended to the sweep directory name), OTEL_HOST, DURATION_S.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$HERE" || exit 1

export MODEL=ibm-granite/granite-4.1-8b SLOTS=16
export OTEL_HOST=${OTEL_HOST:-/mnt/certus1/otel-synth-32convs-M2000-weka}
export SERVER_BIN=${SERVER_BIN:-/mnt/certus1/dwaddington-spdk-tier128/certus/target/release/certus-server-yaml}
export CERTUS_PCI="0000:61:00.0 0000:62:00.0 0000:63:00.0 0000:64:00.0"
export CHANNELS=32
export FS_TIER_ROOT=/raid0/otel-edf-cputier
export IMAGE_CERTUS=localhost/certus-otel-shmq-connector:vllm0.30.0
export IMAGE_CPUTIER=localhost/certus-otel-offload:vllm0.30.0
export COOLDOWN_S=0
CD=600; PASSES="1 2"
if [[ "${SMOKE:-0}" == 1 ]]; then
  export NUM_CONVS=2 STEADY_STATE_START_S=60 DURATION_S=240
  export SWEEP_ROOT=/mnt/certus1/otel-edf-node0/smoke-synth-m2000-$(date +%Y%m%d_%H%M%S)
  CD=0; PASSES=1
else
  export STEADY_STATE_START_S=300 DURATION_S=${DURATION_S:-7200}
  export SWEEP_ROOT=/mnt/certus1/otel-edf-node0/sweep-granite-32g-synth-m2000${TAG:+-$TAG}-$(date +%Y%m%d_%H%M%S)
fi
mkdir -p "$SWEEP_ROOT" "$FS_TIER_ROOT"
P="$SWEEP_ROOT/progress.log"
log() { echo "[$(date -Is)] $*" | tee -a "$P"; }

for img in "$IMAGE_CERTUS" "$IMAGE_CPUTIER"; do
  [[ "$(podman image inspect "$img" --format '{{index .Labels "org.certus.vllm-fix-kvload-hol"}}' 2>/dev/null)" == 1 ]] \
    || { log "FAIL: $img missing or lacks the kvload-hol fix label"; exit 1; }
done
ls -Z "$OTEL_HOST/conv_00000.json" | grep -q container_file_t \
  || { log "FAIL: corpus not container-readable (chcon -R -t container_file_t $OTEL_HOST)"; exit 1; }

first=1
for pass in $PASSES; do
  SYS="${SYSTEMS:-cputier cpuonly certus}"
  if [ "$pass" = 1 ]; then order="$SYS"; else order="$(echo $SYS | tr ' ' '\n' | tac | tr '\n' ' ')"; fi
  for sys in $order; do
    [ $first = 1 ] || { log "cooldown ${CD}s"; sleep "$CD"; }
    first=0
    log "start pass$pass $sys"
    SYSTEM=$sys PASS=$pass POINTS="32:7.5" ./run-otel-edf-sweep.sh >> "$SWEEP_ROOT/block-pass$pass-$sys.log" 2>&1
    log "end pass$pass $sys rc=$?"
  done
done
log "ALL DONE"
