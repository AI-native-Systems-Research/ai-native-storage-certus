#!/usr/bin/env python3
"""Compare arms from different run-longdoc-tier-sweep.sh sweeps side by side (pass
means + per arm), using the per-arm metrics of summarize-longdoc-tier-sweep.py.

    python3 compare-longdoc-arms.py "Certus LRU=certus:<ROOT_A>" \
        "Certus TinyLFU=certus:<ROOT_B>" "cputier=cputier:<ROOT_A>" > COMPARE.md

Each argument is LABEL=SYSTEM:ROOT; every rc=0 arm ROOT/pass*/SYSTEM is averaged.
Ratios are against the first column.
"""

import glob
import importlib.util
import os
import re
import sys

_spec = importlib.util.spec_from_file_location(
    "longdoc_sum", os.path.join(os.path.dirname(os.path.abspath(__file__)), "summarize-longdoc-tier-sweep.py"))
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)

ROWS = [
    ("**Query TTFT p50 (s)**", "q50", 3, True),
    ("**Query TTFT p90 (s)**", "q90", 3, True),
    ("**Query TTFT p95 (s)**", "q95", 3, True),
    ("**Query TTFT p99 (s)**", "q99", 3, True),
    ("Query TTFT mean (s)", "qmean", 3, True),
    ("Query round time (s)", "q_time", 1, True),
    ("Warmup TTFT p50 (s)", "w50", 3, False),
    ("Warmup round time (s)", "w_time", 1, False),
    ("KV loaded to GPU (GB)", "load_gb", 1, False),
    ("KV read from SSD (GB)", "ssd_read_gb", 1, False),
    ("KV stored (GB)", "store_gb", 1, False),
    ("Tier hit rate", "hit", 3, False),
    ("Prompt tokens recomputed", "recompute", 3, False),
    ("Preemptions", "preempt", 0, False),
    ("KV load time, summed (s)", "t_load", 1, False),
]


def load(system, root):
    out = []
    for d in sorted(glob.glob(os.path.join(root, "pass*", system))):
        m = re.match(r"pass(\d+)$", os.path.basename(os.path.dirname(d)))
        env = os.path.join(d, "arm.env")
        if not m or not os.path.exists(env) or "RC=0" not in open(env).read():
            continue
        out.append((int(m.group(1)), S.arm(d, system)))
    return out


def main():
    cols = []
    for spec in sys.argv[1:]:
        label, rest = spec.split("=", 1)
        system, root = rest.split(":", 1)
        arms = load(system, root)
        if not arms:
            sys.exit(f"no rc=0 {system} arms under {root}")
        cols.append((label, system, root, arms))

    def mean(arms, k):
        xs = [a[k] for _, a in arms if a[k] is not None]
        return sum(xs) / len(xs) if xs else None

    base = cols[0][0]
    print("## Pass means\n")
    hdr = ["Metric"] + [c[0] for c in cols] + [f"{c[0]} / {base}" for c in cols[1:]]
    print("| " + " | ".join(hdr) + " |")
    print("|" + "---|" * len(hdr))
    for label, k, nd, ratio in ROWS:
        vals = [mean(c[3], k) for c in cols]
        cells = [("–" if v is None else (S.fmt(v, nd) if nd else str(round(v)))) for v in vals]
        rats = [(S.fmt(v / vals[0], 2) if ratio and vals[0] and v is not None else "") for v in vals[1:]]
        print("| " + " | ".join([label] + cells + rats) + " |")

    print("\n## Per arm\n")
    print("| Arm | Pass | Query TTFT p50 / p90 / p99 (s) | Query round (s) | Tier hit | KV from SSD (GB) |")
    print("|---|---|---|---|---|---|")
    for label, _, _, arms in cols:
        for p, a in sorted(arms, key=lambda x: x[0]):
            print(f"| {label} | {p} | {S.fmt(a['q50'])} / {S.fmt(a['q90'])} / {S.fmt(a['q99'])} | "
                  f"{S.fmt(a['q_time'], 1)} | {S.fmt(a['hit'])} | {S.fmt(a['ssd_read_gb'], 1)} |")

    print("\nSources:\n")
    for label, system, root, arms in cols:
        print(f"- {label}: `{system}` arms of `{root}` (passes {', '.join(str(p) for p, _ in sorted(arms))})")


if __name__ == "__main__":
    main()
