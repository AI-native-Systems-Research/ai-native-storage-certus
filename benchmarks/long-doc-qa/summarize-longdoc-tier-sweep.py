#!/usr/bin/env python3
"""Summarize a run-longdoc-tier-sweep.sh sweep into Markdown (same shape as the
m2000 EDF OTel summary: pass means per system, ratios vs Certus, per-arm rows).

    python3 summarize-longdoc-tier-sweep.py <ROOT> > SUMMARY.md

Per arm (<ROOT>/pass<P>/<system>/): TTFT from long_doc_qa's warmup_round.csv /
query_round.csv; KV bytes, tier hit rate and recompute share from the vLLM
/metrics delta (metrics-after.prom - metrics-before.prom); Certus SSD reads from
the certus-server FINAL tier-events line (promotions->memory / promotions->gpu x
KV load bytes, as in the m2000 summary); cputier SSD traffic from the fs-tier
read/write counters.
"""

import csv
import glob
import os
import re
import sys

SYSTEMS = ("certus", "cputier", "cpuonly")
LABEL = {"certus": "Certus", "cputier": "cputier", "cpuonly": "DRAM-only"}


def prom(path):
    m = {}
    if not os.path.exists(path):
        return m
    for line in open(path):
        if line.startswith("#") or "_created" in line or "_bucket" in line:
            continue
        k, _, v = line.rstrip().rpartition(" ")
        name, _, labels = k.partition("{")
        lab = ",".join(x for x in labels.rstrip("}").split(",")
                       if x and not x.startswith(("engine=", "model_name=")))
        try:
            m[f"{name}{{{lab}}}"] = m.get(f"{name}{{{lab}}}", 0.0) + float(v)
        except ValueError:
            pass
    return m


def delta(d):
    a, b = prom(f"{d}/metrics-before.prom"), prom(f"{d}/metrics-after.prom")
    return {k: b[k] - a.get(k, 0.0) for k in b}


def pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def rows(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [r for r in csv.DictReader(f) if r["successful"] == "True"]


def arm(d, system):
    dm = delta(d)
    g = lambda k: dm.get(k, 0.0)  # noqa: E731
    q, w = rows(f"{d}/query_round.csv"), rows(f"{d}/warmup_round.csv")
    qt = [float(r["ttft"]) for r in q]
    wt = [float(r["ttft"]) for r in w]
    q_time = max((float(r["request_end"]) for r in q), default=None)
    w_time = max((float(r["request_end"]) for r in w), default=None)
    load = g("vllm:kv_offload_load_bytes_total{}")
    store = g("vllm:kv_offload_store_bytes_total{}")
    eq = g("vllm:external_prefix_cache_queries_total{}")
    pt = g("vllm:prompt_tokens_total{}")
    ssd_read = ssd_write = None
    t_ssd_r = t_ssd_w = None
    if system == "certus":
        fin = None
        for line in open(f"{d}/certus-server.log", errors="replace"):
            if "FINAL tier-events" in line:
                fin = line
        if fin:
            m = re.search(r"promotions\[->memory (\d+), ->gpu (\d+)\]", fin)
            pm, pg = int(m.group(1)), int(m.group(2))
            ssd_read = load * pm / pg if pg else 0.0
    elif system == "cputier":
        ssd_read = g('vllm:kv_offload_tiering_read_bytes_total{tier="1:fs"}')
        ssd_write = g('vllm:kv_offload_tiering_write_bytes_total{tier="1:fs"}')
        t_ssd_r = g('vllm:kv_offload_tiering_read_time_total{tier="1:fs"}')
        t_ssd_w = g('vllm:kv_offload_tiering_write_time_total{tier="1:fs"}')
    else:
        ssd_read = 0.0
    gen = g("vllm:generation_tokens_total{}")
    return {
        "q_n": len(qt), "w_n": len(wt),
        "q50": pct(qt, 50), "q90": pct(qt, 90), "q95": pct(qt, 95), "q99": pct(qt, 99),
        "qmean": sum(qt) / len(qt) if qt else None, "qsum": sum(qt),
        "w50": pct(wt, 50), "w99": pct(wt, 99), "wsum": sum(wt),
        "q_time": q_time, "w_time": w_time,
        "gen_tps": gen / (q_time + w_time) if q_time and w_time else None,
        "load_gb": load / 1e9, "store_gb": store / 1e9,
        "ssd_read_gb": None if ssd_read is None else ssd_read / 1e9,
        "ssd_write_gb": None if ssd_write is None else ssd_write / 1e9,
        "hit": g("vllm:external_prefix_cache_hits_total{}") / eq if eq else None,
        "recompute": g('vllm:prompt_tokens_by_source_total{source="local_compute"}') / pt if pt else None,
        "ext_share": g('vllm:prompt_tokens_by_source_total{source="external_kv_transfer"}') / pt if pt else None,
        "preempt": g("vllm:num_preemptions_total{}"),
        "t_load": g("vllm:kv_offload_load_time_total{}"),
        "t_store": g("vllm:kv_offload_store_time_total{}"),
        "t_ssd_r": t_ssd_r, "t_ssd_w": t_ssd_w,
    }


def fmt(v, nd=3):
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def main():
    root = sys.argv[1]
    arms = {}
    for d in sorted(glob.glob(os.path.join(root, "pass*", "*"))):
        m = re.match(r"pass(\d+)/(\w+)$", os.path.relpath(d, root))
        if not m or m.group(2) not in SYSTEMS:
            continue
        env = open(f"{d}/arm.env").read() if os.path.exists(f"{d}/arm.env") else ""
        if "RC=0" not in env:
            continue
        arms.setdefault(m.group(2), []).append((int(m.group(1)), arm(d, m.group(2))))
    systems = [s for s in SYSTEMS if s in arms]
    env0 = dict(l.split("=", 1) for l in open(glob.glob(f"{root}/pass*/*/arm.env")[0]).read().splitlines() if "=" in l)

    print(f"# {env0.get('MODEL')}, {env0.get('TIER_GB')} GB DRAM tier, long-doc-qa {env0.get('NUM_DOCUMENTS')} docs x "
          f"{env0.get('DOCUMENT_LENGTH')} tokens\n")
    print(f"Repeat {env0.get('REPEAT_COUNT')}x ({env0.get('REPEAT_MODE')}, seed {env0.get('SHUFFLE_SEED')}), "
          f"output {env0.get('OUTPUT_LEN')} tokens, {env0.get('INFLIGHT')} in flight (max_num_seqs), "
          f"max_model_len {env0.get('MAX_MODEL_LEN')}, {env0.get('DTYPE')}. vLLM 0.30 with the kvload-HOL scheduler fix "
          f"(md5 {env0.get('SCHED_MD5', '?')[:8]}… verified per arm). Certus: 4 NVMe ({env0.get('DEVICE_PCIS')}); "
          f"cputier fs tier on a 4-NVMe RAID0. Arms: {', '.join(f'{LABEL[s]} x{len(arms[s])}' for s in systems)}.\n")
    print("Query round = every doc re-asked REPEAT_COUNT times in shuffled order after one cold warmup pass; "
          "its TTFT is the KV-reload path (GPU prefix cache, DRAM tier, SSD tier or recompute).\n")

    metrics = [
        ("Query TTFT p50 (s)", "q50", 3, True), ("Query TTFT p90 (s)", "q90", 3, True),
        ("Query TTFT p95 (s)", "q95", 3, True), ("Query TTFT p99 (s)", "q99", 3, True),
        ("Query TTFT mean (s)", "qmean", 3, True),
        ("Total query TTFT (s)", "qsum", 1, True),
        ("Query round time (s)", "q_time", 1, True),
        ("Warmup TTFT p50 / p99 (s)", ("w50", "w99"), 3, False),
        ("Warmup round time (s)", "w_time", 1, False),
        ("Gen tok/s (both rounds)", "gen_tps", 1, False),
        ("KV loaded to GPU (GB)", "load_gb", 1, False),
        ("KV read from SSD (GB)", "ssd_read_gb", 1, False),
        ("KV stored (GB)", "store_gb", 1, False),
        ("Tier hit rate", "hit", 3, False),
        ("Prompt tokens recomputed", "recompute", 3, False),
        ("Preemptions", "preempt", 0, False),
    ]

    def mean(s, k):
        xs = [a[k] for _, a in arms[s] if a[k] is not None]
        return sum(xs) / len(xs) if xs else None

    print("## Pass means\n")
    others = [s for s in systems if s != "certus"]
    hdr = ["Metric"] + [LABEL[s] for s in systems] + [f"{LABEL[s]} / Certus" for s in others if "certus" in systems]
    print("| " + " | ".join(hdr) + " |")
    print("|" + "---|" * len(hdr))
    for label, k, nd, ratio in metrics:
        if isinstance(k, tuple):
            cells = [" / ".join(fmt(mean(s, kk), nd) for kk in k) for s in systems]
            rat = ["" for s in others if "certus" in systems]
        else:
            vals = {s: mean(s, k) for s in systems}
            cells = [fmt(vals[s], nd) for s in systems]
            rat = []
            if "certus" in systems:
                for s in others:
                    rat.append(fmt(vals[s] / vals["certus"], 2) if ratio and vals["certus"] and vals[s] is not None else "")
        print("| " + " | ".join([label] + cells + rat) + " |")

    print("\n## Per arm, query round\n")
    print("| System | Pass | TTFT p50 / p90 / p95 / p99 (s) | Query round (s) | Tier hit | Recomputed | SSD read GB |")
    print("|---|---|---|---|---|---|---|")
    for s in systems:
        for p, a in sorted(arms[s], key=lambda x: x[0]):
            print(f"| {s} | {p} | {fmt(a['q50'])} / {fmt(a['q90'])} / {fmt(a['q95'])} / {fmt(a['q99'])} | "
                  f"{fmt(a['q_time'], 1)} | {fmt(a['hit'])} | {fmt(a['recompute'])} | {fmt(a['ssd_read_gb'], 1)} |")

    print("\n## KV transfer time per arm (summed over jobs; upper bound on GPU waiting)\n")
    print("| System | Pass | KV loads to GPU (s) | KV stores from GPU (s) | SSD -> DRAM reads (s) | DRAM -> SSD writes (s) |")
    print("|---|---|---|---|---|---|")
    for s in systems:
        for p, a in sorted(arms[s], key=lambda x: x[0]):
            print(f"| {s} | {p} | {fmt(a['t_load'], 1)} | {fmt(a['t_store'], 1)} | "
                  f"{fmt(a['t_ssd_r'], 1) if s == 'cputier' else ('(in loads)' if s == 'certus' else '–')} | "
                  f"{fmt(a['t_ssd_w'], 1) if s == 'cputier' else ('(in stores)' if s == 'certus' else '–')} |")


if __name__ == "__main__":
    main()
