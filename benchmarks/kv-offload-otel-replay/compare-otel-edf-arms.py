#!/usr/bin/env python3
"""Compare arms from different EDF OTel sweeps side by side (pass means + per arm),
using the per-arm metrics of summarize-otel-edf-detail.py.

    python3 compare-otel-edf-arms.py "Certus LRU=certus:<SWEEP_A>" \
        "Certus TinyLFU=certus:<SWEEP_B>" "cputier=cputier:<SWEEP_A>" > COMPARE.md

Each argument is LABEL=SYSTEM:SWEEP_ROOT; every rc=0 arm of SYSTEM under SWEEP_ROOT
(pass*/SYSTEM-*) is averaged. Ratios are against the first column.
"""

import glob
import importlib.util
import os
import re
import sys

_spec = importlib.util.spec_from_file_location(
    "edf_detail", os.path.join(os.path.dirname(os.path.abspath(__file__)), "summarize-otel-edf-detail.py"))
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)

ROWS = [
    ("Run length (s)", "run_end", 0, False),
    ("Deadline misses", "missed", 1, False),
    ("**TTFT p50 (s), untrimmed turns**", "u50", 3, True),
    ("**TTFT p90 (s), untrimmed**", "u90", 3, True),
    ("**TTFT p95 (s), untrimmed**", "u95", 3, True),
    ("**TTFT p99 (s), untrimmed**", "u99", 3, True),
    ("Trimmed turns in window", "n_trim", 1, False),
    ("Slot wait p99 (s)", "qw99", 2, True),
    ("Gen tok/s (window)", "gen_tps", 0, False),
    ("KV loaded to GPU (GB)", "load_gb", 0, False),
    ("KV read from SSD (GB)", "ssd_read_gb", 0, False),
    ("KV stored (GB)", "store_gb", 0, False),
    ("Tier hit rate", "hit", 3, False),
    ("Prompt tokens recomputed", "recompute", 3, False),
    ("Preemptions", "preempt", 0, False),
    ("KV load time, summed (s)", "t_load", 0, False),
    ("Total time to first token, all turns (s)", "ttft_sum_all", 0, True),
]


def load(system, root):
    out = []
    for d in sorted(glob.glob(os.path.join(root, "pass*", f"{system}-*"))):
        m = re.match(r"pass(\d+)$", os.path.basename(os.path.dirname(d)))
        env = os.path.join(d, "arm.env")
        if not m or not os.path.exists(env) or "RC=0" not in open(env).read():
            continue
        a = D.arm(d, system)
        if a:
            out.append((int(m.group(1)), a))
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
        cells = [("–" if v is None else (D.fmt(v, nd) if nd else str(round(v)))) for v in vals]
        rats = [(D.fmt(v / vals[0], 2) if ratio and vals[0] and v is not None else "") for v in vals[1:]]
        print("| " + " | ".join([label] + cells + rats) + " |")

    print("\n## Per arm (window)\n")
    print("| Arm | Pass | Untrimmed TTFT p50 / p90 / p95 / p99 (s) | Slot wait p99 (s) | Tier hit | KV from SSD (GB) | KV load time (s) |")
    print("|---|---|---|---|---|---|---|")
    for label, _, _, arms in cols:
        for p, a in sorted(arms, key=lambda x: x[0]):
            print(f"| {label} | {p} | {D.fmt(a['u50'])} / {D.fmt(a['u90'])} / {D.fmt(a['u95'])} / {D.fmt(a['u99'])} | "
                  f"{D.fmt(a['qw99'], 2)} | {D.fmt(a['hit'])} | {D.fmt(a['ssd_read_gb'], 0)} | {D.fmt(a['t_load'], 0)} |")

    print("\nSources:\n")
    for label, system, root, arms in cols:
        print(f"- {label}: `{system}` arms of `{root}` (passes {', '.join(str(p) for p, _ in sorted(arms))})")


if __name__ == "__main__":
    main()
