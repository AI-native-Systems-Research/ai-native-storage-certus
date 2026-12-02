#!/bin/bash
# Granite, 32 GB DRAM tier, m2000-n32 corpus (32 conversations), heavy release
# rate, EDF + recorded intervals (gaps capped 300 s). Arms run until every
# conversation finishes (7200 s safety cap). 3 systems x 2 passes, interleaved,
# 600 s cooldown. Waits for the corpus to be container-readable first.
cd /home/dwaddington/ai-native-storage-certus/benchmarks/kv-offload-otel-replay
export MODEL=ibm-granite/granite-4.1-8b SLOTS=16 STEADY_STATE_START_S=300 DURATION_S=7200
export OTEL_HOST=/mnt/certus1/otel-syn-m2000-n32-weka SWEEP_ROOT=/mnt/certus1/otel-m200-edf/sweep-granite-32g-m2000-n32 COOLDOWN_S=0
log() { echo "[$(date -Is)] $*" >> /mnt/certus1/otel-m200-edf/sweep-granite-32g-m2000-n32/progress.log; }
until ls -Z /mnt/certus1/otel-syn-m2000-n32-weka/conv_00000.json | grep -q container_file_t; do
  log "waiting for corpus relabel (chcon -R -t container_file_t /mnt/certus1/otel-syn-m2000-n32-weka)"; sleep 120
done
first=1
for pass in 1 2; do
  if [ $pass = 1 ]; then order="cputier cpuonly certus"; else order="certus cpuonly cputier"; fi
  for sys in $order; do
    [ $first = 1 ] || { log "cooldown 600s"; sleep 600; }
    first=0
    if [ $sys = certus ]; then
      while [ $(cat /sys/devices/system/node/node0/hugepages/hugepages-1048576kB/free_hugepages) -lt 40 ]; do
        log "waiting for >= 40 free 1G hugepages on node 0"; sleep 300
      done
    fi
    log "start pass$pass $sys"
    SYSTEM=$sys PASS=$pass POINTS="32:7.5" ./run-otel-edf-sweep.sh >> /mnt/certus1/otel-m200-edf/sweep-granite-32g-m2000-n32/block-pass$pass-$sys.log 2>&1
    log "end pass$pass $sys rc=$?"
  done
done
log "ALL DONE"
