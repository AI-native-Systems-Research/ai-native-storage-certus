#!/usr/bin/env python3
"""Combine CC-weka EDF tier-sweep runs into one Markdown summary.

    python3 summarize-ccweka-tiers.py OUT.md SWEEP_DIR [SWEEP_DIR ...]

Each SWEEP_DIR holds pass<P>/<system>-<GiB>g-<rate>/ arm directories written by
run-otel-edf-sweep.sh (EDF results JSON, and server.log for Certus) and optionally
skip-<system>-<GiB>g markers from a failed smoke test. Latency/throughput use turns
dispatched in [WINDOW_START, run end) (env WINDOW_START, default 1800 s); counters
cover the whole run. Certus SSD reads are derived from the server's FINAL tier-events
line (promotions->memory / promotions->gpu x KV load bytes).
"""

import glob
import json
import os
import re
import sys

WINDOW = float(os.environ.get("WINDOW_START", "1800"))
WINDOW_END = float(os.environ["WINDOW_END"]) if os.environ.get("WINDOW_END") else None
PASSES = {int(x) for x in os.environ["PASSES"].split(",")} if os.environ.get("PASSES") else None
STALL_S = 600.0  # a single turn longer than this is flagged as a stall
SYSTEMS = [("certus", "Certus"), ("cputier", "cputier"), ("cpuonly", "DRAM-only")]


def pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p * len(v)))] if v else None


def arm_metrics(path):
    d = json.load(open(path))
    e = d["edf"]
    cm = d.get("counter_movement", {})
    g = lambda k: cm.get("vllm:" + k, 0.0)  # noqa: E731
    run = e["metrics"]["run_end_s"]
    load = g("kv_offload_load_bytes_total")
    ssd = g("kv_offload_tiering_read_bytes_total")
    srv = os.path.join(os.path.dirname(path), "server.log")
    if os.path.exists(srv):
        m = re.search(r"FINAL tier-events promotions\[->memory (\d+), ->gpu (\d+)\]",
                      open(srv, errors="replace").read())
        if m and int(m.group(2)):
            ssd = load * int(m.group(1)) / int(m.group(2))
    end = min(run, WINDOW_END) if WINDOW_END else run
    T = [t for t in e["turns"] if WINDOW <= t["dispatch"] < end and t["ttft"] is not None]
    longest = max(e["turns"], key=lambda t: t["end"] - t["dispatch"])
    tt = [t["ttft"] for t in T]
    big = [t["ttft"] for t in T if t["prompt"] >= 100000]
    span = max(end - WINDOW, 1e-9)
    pq = g("prompt_tokens_total")
    eq = g("external_prefix_cache_queries_total")
    return {
        "turns_s": len(T) / span,
        "prompt_tok_s": sum(t["prompt"] for t in T) / span,
        "turns_all": len(e["turns"]),
        "finished": e["metrics"]["conversations"]["finished"],
        "ttft50": pct(tt, .5), "ttft90": pct(tt, .9), "ttft99": pct(tt, .99),
        "ttft50_big": pct(big, .5),
        "qw99": pct([t["dispatch"] - t["ready"] for t in T], .99),
        "load_tb": load / 1e12, "ssd_tb": ssd / 1e12,
        "store_tb": g("kv_offload_store_bytes_total") / 1e12,
        "hit": g("external_prefix_cache_hits_total") / eq if eq else None,
        "recomp": 1 - g("prompt_tokens_cached_total") / pq if pq else None,
        "preempt": g("num_preemptions_total"),
        "longest_s": longest["end"] - longest["dispatch"], "longest_at": longest["dispatch"],
        "longest_prompt": longest["prompt"],
        "xfer_s": (g("kv_offload_load_time_total") + g("kv_offload_store_time_total")
                   + g("kv_offload_tiering_read_time_total")
                   + g("kv_offload_tiering_write_time_total")),
    }


def collect(dirs):
    arms, skips = {}, set()
    for d in dirs:
        for s in glob.glob(os.path.join(d, "skip-*")):
            m = re.match(r"skip-(\w+)-(\d+)g$", os.path.basename(s))
            if m:
                skips.add((m.group(1), int(m.group(2))))
        for a in glob.glob(os.path.join(d, "pass*", "*-*g-*")):
            m = re.match(r"pass(\d+)/(certus|cputier|cpuonly)-(\d+)g-", os.path.relpath(a, d))
            res = glob.glob(os.path.join(a, "*_results.json"))
            if m and res and (PASSES is None or int(m.group(1)) in PASSES):
                arms[(m.group(2), int(m.group(3)), int(m.group(1)))] = arm_metrics(res[0])
    return arms, skips


def mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def f(v, nd=2):
    return "–" if v is None else f"{v:.{nd}f}"


def main():
    out, dirs = sys.argv[1], sys.argv[2:]
    arms, skips = collect(dirs)
    tiers = sorted({k[1] for k in arms} | {k[1] for k in skips})
    pm = {}
    for (s, t, p), m in arms.items():
        pm.setdefault((s, t), []).append(m)
    def pmean(s, t, k):
        ms = pm.get((s, t))
        return mean([m[k] for m in ms]) if ms else None
    L = []
    L.append("# CC-weka DRAM-tier sweep: Certus vs cputier vs DRAM-only\n")
    win = f"{WINDOW:.0f}–{WINDOW_END:.0f} s" if WINDOW_END else f"from {WINDOW:.0f} s to the run end"
    L.append(f"Arms: {len(arms)} ({', '.join(str(t) + ' GB' for t in tiers)}); passes: "
             f"{','.join(map(str, sorted(PASSES))) if PASSES else 'all'} (means if several). "
             f"Latency/throughput over turns dispatched {win}; counters over the whole run. "
             "'skipped' = the system failed its smoke test at that tier.\n")
    rows = [
        ("Turns/s", "turns_s", 3), ("Prompt tokens served/s", "prompt_tok_s", 0),
        ("Turns completed, whole run", "turns_all", 0), ("Conversations finished", "finished", 1),
        ("TTFT p50 (s)", "ttft50", 2), ("TTFT p90 (s)", "ttft90", 2), ("TTFT p99 (s)", "ttft99", 1),
        ("TTFT p50, prompts ≥ 100k (s)", "ttft50_big", 2), ("Slot wait p99 (s)", "qw99", 0),
        ("KV loaded to GPU (TB)", "load_tb", 2), ("KV read from SSD (TB)", "ssd_tb", 2),
        ("KV stored (TB)", "store_tb", 2), ("Tier hit rate", "hit", 2),
        ("Prompt tokens recomputed", "recomp", 3), ("Total transfer time (s)", "xfer_s", 0),
        ("Preemptions", "preempt", 0),
    ]
    for label, k, nd in rows:
        L.append(f"\n### {label}\n")
        L.append("| Tier | " + " | ".join(n for _, n in SYSTEMS) + " | cputier / Certus | DRAM-only / Certus |")
        L.append("|---|" + "---|" * (len(SYSTEMS) + 2))
        for t in tiers:
            vals = {}
            cells = []
            for s, _ in SYSTEMS:
                v = pmean(s, t, k)
                vals[s] = v
                if v is None and (s, t) in skips:
                    cells.append("skipped")
                elif k == "recomp" and v is not None:
                    cells.append(f"{100 * v:.1f}%")
                else:
                    cells.append(f(v, nd))
            rat = [f(vals[s] / vals["certus"], 2) if vals.get("certus") and vals.get(s) is not None else "–"
                   for s in ("cputier", "cpuonly")]
            L.append(f"| {t} GB | " + " | ".join(cells) + " | " + " | ".join(rat) + " |")
    L.append("\n## Per arm\n")
    L.append("| Tier | System | Pass | Turns/s | TTFT p50 / p90 / p99 (s) | KV load / SSD read / store (TB) | Hit | Recomputed | Longest turn |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for (s, t, p) in sorted(arms, key=lambda k: (k[1], [x for x, _ in SYSTEMS].index(k[0]), k[2])):
        m = arms[(s, t, p)]
        L.append(f"| {t} GB | {dict(SYSTEMS)[s]} | {p} | {m['turns_s']:.3f} | {f(m['ttft50'])} / {f(m['ttft90'])} / "
                 f"{f(m['ttft99'], 1)} | {m['load_tb']:.2f} / {m['ssd_tb']:.2f} / {m['store_tb']:.2f} | "
                 f"{f(m['hit'])} | {100 * m['recomp']:.1f}% | "
                 + (f"**{m['longest_s']:.0f} s at {m['longest_at']:.0f} s ({m['longest_prompt']} tokens): stall**"
                    if m['longest_s'] > STALL_S else f"{m['longest_s']:.0f} s") + " |")
    if skips:
        L.append("\nSkipped (smoke test failed): " + ", ".join(f"{dict(SYSTEMS)[s]} at {t} GB" for s, t in sorted(skips)))
    open(out, "w").write("\n".join(L) + "\n")
    print(f"wrote {out}: {len(arms)} arms, tiers {tiers}, skipped {sorted(skips)}")


if __name__ == "__main__":
    main()
