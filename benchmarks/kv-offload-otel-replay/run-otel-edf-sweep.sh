#!/bin/bash
# run-otel-edf-sweep.sh — run one SYSTEM's block of the Certus-vs-cputier EDF sweep.
#
# Hugepages must be changed (sudo) between systems, so the sweep runs in blocks:
#   pass 1:  SYSTEM=certus  PASS=1 ./run-otel-edf-sweep.sh   (hugepages: >= cap+8 on node 0)
#            SYSTEM=cputier PASS=1 ./run-otel-edf-sweep.sh   (hugepages released)
#   pass 2:  SYSTEM=cputier PASS=2 ...   then   SYSTEM=certus PASS=2 ...
#
# POINTS: space-separated "<tier_GiB>:<arrival_rate_per_min>" arms, run in order;
# rate "overload" = TIME_SCALE=0 at OVERLOAD_RATE. Each arm runs DURATION_S (3600)
# via run-otel-edf-arm.sh, then COOLDOWN_S (600) idle. Results land in
#   ${SWEEP_ROOT}/pass<P>/<system>-<GiB>g-<rate>/
# and a one-line-per-arm index in ${SWEEP_ROOT}/arms.tsv.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

SYSTEM="${SYSTEM:?set SYSTEM=certus, cputier or cpuonly}"
PASS="${PASS:?set PASS=1 or PASS=2}"
SWEEP_ROOT="${SWEEP_ROOT:-/mnt/certus1/otel-m200-edf/sweep}"
POINTS="${POINTS:-16:7.5 32:7.5 64:7.5 96:7.5 32:1.9 32:3.7 32:overload}"
OVERLOAD_RATE="${OVERLOAD_RATE:-7.5}"
COOLDOWN_S="${COOLDOWN_S:-600}"
KEEP_TIER="${KEEP_TIER:-0}"          # 1 = keep each cputier fs-tier dir after its arm
SERVER_BIN="${SERVER_BIN:-/mnt/certus1/otel-m200-edf/target/release/certus-server}"
export SERVER_BIN

hp() { cat "/sys/devices/system/node/node$1/hugepages/hugepages-1048576kB/$2"; }

# ── Preconditions ────────────────────────────────────────────────────────────
max_cap=0
for p in $POINTS; do c="${p%%:*}"; (( c > max_cap )) && max_cap=$c; done
case "$SYSTEM" in
  certus)
    need=$(( max_cap + 8 ))
    have=$(hp 0 free_hugepages)
    if (( have < need )); then
      echo "error: certus block needs >= ${need} free 1G hugepages on node 0 (has ${have})" >&2
      exit 1
    fi ;;
  cputier|cpuonly)
    # The CPU tier is ordinary pinned /dev/shm memory, so it needs MemAvailable
    # for the tier plus vLLM's host footprint. Reserved hugepages are fine as
    # long as that fits (lets certus and cputier/cpuonly arms interleave).
    total=$(( $(hp 0 nr_hugepages) + $(hp 1 nr_hugepages) ))
    avail=$(( $(awk '/^MemAvailable:/ {print $2}' /proc/meminfo) / 1048576 ))
    need=$(( max_cap + ${HOST_HEADROOM_GIB:-64} ))
    if (( avail < need )); then
      echo "error: ${SYSTEM} needs >= ${need} GiB MemAvailable (has ${avail}; ${total} x 1G hugepages reserved)" >&2
      exit 1
    fi ;;
  *) echo "error: SYSTEM must be certus, cputier or cpuonly" >&2; exit 2 ;;
esac

mkdir -p "$SWEEP_ROOT/pass$PASS"
IDX="$SWEEP_ROOT/arms.tsv"
[[ -f "$IDX" ]] || printf 'pass\tsystem\ttier_gib\trate\tstart\tend\trc\tdir\n' > "$IDX"

temps() {  # NVMe temperatures readable without root (kernel-bound drives only)
  for h in /sys/class/nvme/nvme*/hwmon*/temp1_input; do
    [[ -r "$h" ]] && printf '%s=%s ' "$(basename "$(dirname "$(dirname "$h")")")" "$(( $(cat "$h") / 1000 ))"
  done
  echo
}

n=0; total_arms=$(wc -w <<< "$POINTS")
for p in $POINTS; do
  n=$((n + 1))
  cap="${p%%:*}"; rate="${p##*:}"
  dir="$SWEEP_ROOT/pass$PASS/${SYSTEM}-${cap}g-${rate}"
  if [[ -f "$dir/arm.env" ]] && grep -q '^RC=0' "$dir/arm.env"; then
    echo "[sweep] skip $dir (already done)"; continue
  fi
  [[ -e "$dir" ]] && mv "$dir" "${dir}.failed-$(date +%H%M%S)"
  if [[ "$rate" == overload ]]; then ts=0; r="$OVERLOAD_RATE"; else ts=1.0; r="$rate"; fi
  start=$(date -Is)
  echo "[sweep] ($n/$total_arms) pass$PASS $SYSTEM tier=${cap}G rate=${rate} -> $dir  [$start]"
  echo "[sweep] nvme temps before: $(temps)"
  SYSTEM="$SYSTEM" TIME_SCALE="$ts" ARRIVAL_RATE_PER_MIN="$r" \
  MEM_TIER_SIZE="${cap}G" CPU_BYTES=$(( cap * (1 << 30) )) \
    "$HERE/run-otel-edf-arm.sh" "$dir"
  rc=$?
  end=$(date -Is)
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$PASS" "$SYSTEM" "$cap" "$rate" "$start" "$end" "$rc" "$dir" >> "$IDX"
  echo "[sweep] arm rc=$rc"

  # ── Cooldown: stop already done by the arm script; drop the fs tier, idle ──
  if [[ "$SYSTEM" == cputier && "$KEEP_TIER" != 1 ]]; then
    tier=$(sed -n 's/^FS_TIER_DIR=//p' "$dir/arm.env")
    [[ -n "$tier" && -d "$tier" ]] && { du -sh "$tier" > "$dir/fs-tier-size.txt" 2>/dev/null; rm -rf "$tier"; }
  fi
  if (( n < total_arms )); then
    echo "[sweep] cooldown ${COOLDOWN_S}s"
    sleep "$COOLDOWN_S"
    echo "[sweep] nvme temps after cooldown: $(temps)"
  fi
done
echo "[sweep] block done: pass$PASS $SYSTEM"
