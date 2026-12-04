#!/usr/bin/env python3
"""Detailed per-system summary of a run-otel-edf-sweep.sh sweep, in the layout of
SUMMARY-granite-32g-m2000.md (pass means, untrimmed-turn TTFT percentiles, per-arm
rows, KV transfer time).

    python3 summarize-otel-edf-detail.py <SWEEP_ROOT> [--title "..."] > SUMMARY.md

Window: turns dispatched at or after edf.config.steady_state_start_s, to the end.
"Trimmed" turn: k > 0 and prompt[k] < prompt[k-1] + gen[k-1], i.e. the prompt no
longer extends the previous turn's context because the driver dropped the oldest
turns to fit CONTEXT_CAP (the prefix changes and the prompt is recomputed). This is
inferred from token counts: a trim that drops less than the new turn adds is not
detected.
KV bytes, tier hit rate and recompute share come from counter_movement (vLLM
counters over the arm; labelled counters are summed across labels). Certus SSD reads
= KV load bytes x promotions->memory / promotions->gpu from the certus-server FINAL
tier-events line; cputier SSD traffic from the fs-tier read/write counters.
"""

import glob
import json
import os
import re
import sys

SYSTEMS = ("certus", "cputier", "cpuonly")
LABEL = {"certus": "Certus", "cputier": "cputier", "cpuonly": "DRAM-only"}


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def arm(d, system):
    res = glob.glob(os.path.join(d, "*_results.json"))
    if not res:
        return None
    r = json.load(open(res[0]))
    e = r.get("edf")
    if not e:
        return None
    cfg, met = e["config"], e["metrics"]
    ws = cfg.get("steady_state_start_s", 0.0)
    turns = sorted(e["turns"], key=lambda t: (t["c"], t["k"]))
    prev = {}
    trimmed_flag = {}
    for t in turns:
        p = prev.get(t["c"])
        trimmed_flag[(t["c"], t["k"])] = bool(p and t["k"] > 0 and t["prompt"] < p["prompt"] + p["gen"])
        prev[t["c"]] = t
    win = [t for t in turns if t["dispatch"] >= ws]
    all_ttft = [t["ttft"] for t in win]
    untr = [t["ttft"] for t in win if not trimmed_flag[(t["c"], t["k"])]]
    trm = [t["ttft"] for t in win if trimmed_flag[(t["c"], t["k"])]]
    lat = [t["end"] - t["dispatch"] for t in win]
    qwait = [t["dispatch"] - t["ready"] for t in win]
    cm = r.get("counter_movement", {})
    g = lambda k: cm.get("vllm:" + k, 0.0)  # noqa: E731
    load, store = g("kv_offload_load_bytes_total"), g("kv_offload_store_bytes_total")
    eq, pt = g("external_prefix_cache_queries_total"), g("prompt_tokens_total")
    ssd_read = ssd_write = t_ssd_r = t_ssd_w = None
    if system == "certus":
        fin = None
        log = os.path.join(d, "server.log")
        if os.path.exists(log):
            for line in open(log, errors="replace"):
                if "FINAL tier-events" in line:
                    fin = line
        if fin:
            m = re.search(r"promotions\[->memory (\d+), ->gpu (\d+)\]", fin)
            pm, pg = int(m.group(1)), int(m.group(2))
            ssd_read = load * pm / pg if pg else 0.0
    elif system == "cputier":
        ssd_read, ssd_write = g("kv_offload_tiering_read_bytes_total"), g("kv_offload_tiering_write_bytes_total")
        t_ssd_r, t_ssd_w = g("kv_offload_tiering_read_time_total"), g("kv_offload_tiering_write_time_total")
    else:
        ssd_read = 0.0
    conv = met["conversations"]
    gen_win = sum(t["gen"] for t in win)
    span = (max(t["end"] for t in win) - ws) if win else 0
    return {
        "run_end": met.get("run_end_s"), "released": conv["released"], "finished": conv["finished"],
        "missed": conv.get("missed"), "stopped_by_duration": e.get("stopped_by_duration"),
        "n_turns": len(turns), "n_win": len(win), "n_trim": len(trm),
        "trim_ttft50": pct(trm, 50),
        "a50": pct(all_ttft, 50), "a90": pct(all_ttft, 90), "a99": pct(all_ttft, 99),
        "u50": pct(untr, 50), "u90": pct(untr, 90), "u95": pct(untr, 95), "u99": pct(untr, 99),
        "lat50": pct(lat, 50), "qw99": pct(qwait, 99),
        "gen_tps": gen_win / span if span else None,
        "ttft_sum_all": sum(t["ttft"] for t in turns),
        "load_gb": load / 1e9, "store_gb": store / 1e9,
        "ssd_read_gb": None if ssd_read is None else ssd_read / 1e9,
        "ssd_write_gb": None if ssd_write is None else ssd_write / 1e9,
        "hit": g("external_prefix_cache_hits_total") / eq if eq else None,
        "recompute": 1 - g("prompt_tokens_cached_total") / pt if pt else None,
        "preempt": g("num_preemptions_total"),
        "t_load": g("kv_offload_load_time_total"), "t_store": g("kv_offload_store_time_total"),
        "t_ssd_r": t_ssd_r, "t_ssd_w": t_ssd_w, "cfg": cfg,
    }


def fmt(v, nd=3):
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def main():
    root = sys.argv[1]
    title = sys.argv[sys.argv.index("--title") + 1] if "--title" in sys.argv else f"EDF OTel sweep {root}"
    arms = {}
    for d in sorted(glob.glob(os.path.join(root, "pass*", "*-*g-*"))):
        m = re.match(r"pass(\d+)/(certus|cputier|cpuonly)-(\d+)g-([\w.]+)$", os.path.relpath(d, root))
        if not m:
            continue
        env = open(os.path.join(d, "arm.env")).read() if os.path.exists(os.path.join(d, "arm.env")) else ""
        if "RC=0" not in env:
            continue
        a = arm(d, m.group(2))
        if a:
            arms.setdefault(m.group(2), []).append((int(m.group(1)), a))
    systems = [s for s in SYSTEMS if s in arms]
    others = [s for s in systems if s != "certus"]

    def mean(s, k):
        xs = [a[k] for _, a in arms[s] if a[k] is not None]
        return sum(xs) / len(xs) if xs else None

    print(f"# {title}\n")
    cfg = next(iter(arms.values()))[0][1]["cfg"]
    print(f"{cfg['slots']} slots, {cfg['arrival_rate_per_min']} conv/min (seed {cfg['arrival_seed']}), "
          f"EDF_SLACK={cfg['slack']}, MAX_GAP_S={cfg['max_gap_s']:g}, time_scale {cfg['time_scale']:g}, "
          f"run cap {cfg['duration_s']:g} s. Window: turns dispatched from {cfg['steady_state_start_s']:g} s "
          f"to the end. Arms: {', '.join(f'{LABEL[s]} x{len(arms[s])}' for s in systems)}.\n")

    rows = [
        ("Run length (s)", "run_end", 0, False),
        ("Conversations finished", "finished", 1, False),
        ("Deadline misses", "missed", 1, False),
        ("TTFT p50 (s), all turns", "a50", 3, True),
        ("TTFT p90 (s), all turns", "a90", 3, True),
        ("TTFT p99 (s), all turns", "a99", 3, True),
        ("**TTFT p50 (s), untrimmed turns**", "u50", 3, True),
        ("**TTFT p90 (s), untrimmed**", "u90", 3, True),
        ("**TTFT p95 (s), untrimmed**", "u95", 3, True),
        ("**TTFT p99 (s), untrimmed**", "u99", 3, True),
        ("Trimmed turns in window", "n_trim", 1, False),
        ("Turn latency p50 (s)", "lat50", 2, False),
        ("Slot wait p99 (s)", "qw99", 2, False),
        ("Gen tok/s (window)", "gen_tps", 0, False),
        ("KV loaded to GPU (GB)", "load_gb", 0, False),
        ("KV read from SSD (GB)", "ssd_read_gb", 0, False),
        ("KV stored (GB)", "store_gb", 0, False),
        ("Tier hit rate", "hit", 3, False),
        ("Prompt tokens recomputed", "recompute", 3, False),
        ("Preemptions", "preempt", 0, False),
        ("Total time to first token, all turns (s)", "ttft_sum_all", 0, True),
    ]
    print("## Pass means\n")
    hdr = ["Metric"] + [LABEL[s] for s in systems] + [f"{LABEL[s]} / Certus" for s in others if "certus" in systems]
    print("| " + " | ".join(hdr) + " |")
    print("|" + "---|" * len(hdr))
    for label, k, nd, ratio in rows:
        vals = {s: mean(s, k) for s in systems}
        cells = [fmt(vals[s], nd) if nd else (fmt(round(vals[s])) if vals[s] is not None else "–") for s in systems]
        rat = []
        if "certus" in systems:
            for s in others:
                rat.append(fmt(vals[s] / vals["certus"], 2) if ratio and vals["certus"] and vals[s] is not None else "")
        print("| " + " | ".join([label] + cells + rat) + " |")

    print("\n## Per arm (window)\n")
    print("| System | Pass | Run (s) | Finished / misses | Untrimmed TTFT p50 / p90 / p95 / p99 (s) | Trimmed turns (median TTFT) |")
    print("|---|---|---|---|---|---|")
    for s in systems:
        for p, a in sorted(arms[s], key=lambda x: x[0]):
            print(f"| {s} | {p} | {fmt(a['run_end'], 0)} | {a['finished']} / {a['missed']} | "
                  f"{fmt(a['u50'])} / {fmt(a['u90'])} / {fmt(a['u95'])} / {fmt(a['u99'])} | "
                  f"{a['n_trim']} ({fmt(a['trim_ttft50'], 2)} s) |")

    print("\n## KV transfer time per arm (summed over jobs; upper bound on GPU waiting, not GPU idle time)\n")
    print("| System | Pass | KV loads to GPU (s) | KV stores from GPU (s) | SSD -> DRAM reads (s) | DRAM -> SSD writes (s) |")
    print("|---|---|---|---|---|---|")
    for s in systems:
        for p, a in sorted(arms[s], key=lambda x: x[0]):
            r_ = fmt(a["t_ssd_r"], 0) if s == "cputier" else ("(in loads)" if s == "certus" else "–")
            w_ = fmt(a["t_ssd_w"], 0) if s == "cputier" else ("(in stores)" if s == "certus" else "–")
            print(f"| {s} | {p} | {fmt(a['t_load'], 0)} | {fmt(a['t_store'], 0)} | {r_} | {w_} |")


if __name__ == "__main__":
    main()
