#!/usr/bin/env python3
"""Summarize the Certus-vs-cputier EDF OTel sweep into one Markdown table.

    python3 summarize-otel-edf-sweep.py [SWEEP_ROOT] > summary.md

Reads every <SWEEP_ROOT>/pass*/<system>-<GiB>g-<rate>/ arm directory (its
*_results.json written by run_otel_async's EDF mode) and prints one row per arm,
sorted by load point, then tier size, system and pass, plus a pass-averaged
Certus/cputier comparison table.
"""

import glob
import json
import os
import re
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else "/mnt/certus1/otel-m200-edf/sweep"
RATE_ORDER = {"1.9": 0, "3.7": 1, "7.5": 2, "overload": 3}
LOAD_NAME = {"1.9": "light", "3.7": "medium", "7.5": "heavy", "overload": "overload"}


def load_arms():
    arms = []
    for d in sorted(glob.glob(os.path.join(ROOT, "pass*", "*-*g-*"))):
        m = re.match(r"pass(\d+)/(certus|cputier|cpuonly)-(\d+)g-([\w.]+)$",
                     os.path.relpath(d, ROOT))
        if not m:
            continue
        res = glob.glob(os.path.join(d, "*_results.json"))
        if not res:
            continue
        with open(res[0]) as f:
            r = json.load(f)
        if not r.get("edf"):
            continue
        p, system, gib, rate = m.groups()
        cm = r.get("counter_movement", {})
        g = lambda k: cm.get("vllm:" + k, 0.0)  # noqa: E731
        met = r["edf"]["metrics"]
        conv, ss = met["conversations"], met["steady_state"]
        eq = g("external_prefix_cache_queries_total")
        arms.append({
            "pass": int(p), "system": system, "gib": int(gib), "rate": rate,
            "released": conv["released"], "finished": conv["finished"],
            "miss": conv["miss_rate"],
            "ttft50": ss["ttft_s"]["p50"], "ttft99": ss["ttft_s"]["p99"],
            "ttft99_k": ss["ttft_s_after_turn0"]["p99"],
            "qwait99": ss["queue_wait_s"]["p99"],
            "lat50": ss["turn_latency_s"]["p50"],
            "toks": ss["gen_tok_per_s"],
            "ext_hit": (g("external_prefix_cache_hits_total") / eq) if eq else None,
            "load_gb": g("kv_offload_load_bytes_total") / 1e9,
            "store_gb": g("kv_offload_store_bytes_total") / 1e9,
        })
    return arms


def fmt(v, nd=3):
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def key(a):
    return (RATE_ORDER.get(a["rate"], 9), a["gib"], a["system"], a["pass"])


def main():
    arms = load_arms()
    if not arms:
        print(f"no completed arms under {ROOT}")
        return
    print(f"# EDF OTel sweep — {len(arms)} arms ({ROOT})\n")
    print("Steady-state window (dispatch ≥ 600 s) for latency/throughput; "
          "conversation counts and KV bytes over the whole hour.\n")
    cols = ["Load", "Tier GB", "System", "Pass", "Released", "Finished", "Miss rate",
            "TTFT p50 s", "TTFT p99 s", "TTFT p99 (turn>0) s", "Slot wait p99 s",
            "Turn lat p50 s", "Gen tok/s", "Tier hit", "KV load GB", "KV store GB"]
    print("| " + " | ".join(cols) + " |")
    print("|" + "---|" * len(cols))
    for a in sorted(arms, key=key):
        print("| " + " | ".join([
            LOAD_NAME.get(a["rate"], a["rate"]), str(a["gib"]), a["system"], str(a["pass"]),
            str(a["released"]), str(a["finished"]), fmt(a["miss"]),
            fmt(a["ttft50"]), fmt(a["ttft99"]), fmt(a["ttft99_k"]), fmt(a["qwait99"], 1),
            fmt(a["lat50"], 2), fmt(a["toks"], 0), fmt(a["ext_hit"]),
            fmt(a["load_gb"], 0), fmt(a["store_gb"], 0)]) + " |")

    # Pass-averaged head-to-head per load point.
    pts = {}
    for a in arms:
        pts.setdefault((a["rate"], a["gib"]), {}).setdefault(a["system"], []).append(a)
    print("\n## Head-to-head (mean over passes)\n")
    systems = [s for s in ("certus", "cputier", "cpuonly")
               if any(a["system"] == s for a in arms)]
    others = [s for s in systems if s != "certus"]
    hc = (["Load", "Tier GB", "Metric"] + systems
          + [f"{s} / certus" for s in others if "certus" in systems])
    print("| " + " | ".join(hc) + " |")
    print("|" + "---|" * len(hc))
    for (rate, gib) in sorted(pts, key=lambda k: (RATE_ORDER.get(k[0], 9), k[1])):
        by = pts[(rate, gib)]
        for mk, label in [("ttft99", "TTFT p99 s"), ("qwait99", "Slot wait p99 s"),
                          ("toks", "Gen tok/s"), ("miss", "Miss rate")]:
            vals = {}
            for s in systems:
                xs = [a[mk] for a in by.get(s, []) if a[mk] is not None]
                vals[s] = sum(xs) / len(xs) if xs else None
            ratios = []
            if "certus" in systems:
                for s in others:
                    ratios.append(fmt(vals[s] / vals["certus"], 2)
                                  if vals["certus"] and vals[s] is not None else "–")
            print("| " + " | ".join([LOAD_NAME.get(rate, rate), str(gib), label]
                                    + [fmt(vals[s]) for s in systems] + ratios) + " |")


if __name__ == "__main__":
    main()
