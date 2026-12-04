#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Calibrate and validate ``bench_connector_lifecycle.py --mode serving`` against a real
vLLM run (offline: reads the run's files, needs no server or GPU, stdlib only).

The run directory is an aiperf CC-weka sweep (e.g. ccweka-lowconc-intervals-<stamp>/) with,
per arm, ``<N>streams/<N>streams/<backend>-<timing>/`` holding ``aiperf/profile_export.jsonl``
(one record per request), ``aiperf/profile_export_aiperf.json``,
``aiperf/server_metrics_export.json`` (vLLM's Prometheus histograms over the profiling
phase) and ``kvio.csv`` (vLLM's cumulative counters every 2 s).

    serving_calibrate.py fit RUN_DIR [--arm 4:certus ...] [--json params.json]
        Fit the step-time model (StepModel in serving_sched.py) and report its error.
    serving_calibrate.py reference RUN_DIR [--backend certus]
        The real reference per arm: TTFT p50/p90/p99/mean, queue, prefill, pre-engine
        time, external/local hit %, computed %, requests/s, KV usage, load/store GB/s.
    serving_calibrate.py compare BENCH.yaml RUN_DIR --streams N [--backend certus]
        The benchmark's --output YAML (--mode serving) beside the real arm.

How the step-time model is fitted. vLLM records each request's prefill time (first
scheduled after its load to its first token) and computed tokens only as histograms, but
kvio.csv samples the cumulative sums every 2 s. Aligned with aiperf's per-request end
times (the offset that best matches each window's prompt-token delta to the prompt tokens
of the requests that ended in it), a window in which exactly one request ended, with
exactly its prompt tokens, gives that request's prompt P, computed tokens C and prefill
time T. Its prefill ran C tokens in ceil(C / 8192) chunks over context positions P-C..P, so

    T = a * ceil(C / B) + b * C + c * (P^2 - (P - C)^2) / 2

(a per step, b per computed token, c per (token, context token) pair: StepModel's
fixed_s, per_token_s, per_token_ctx_s). Requests that shared a step with another
request's chunk take longer than this; the fit drops samples whose residual is above
3 x the median absolute residual (iterated) and reports the error of what remains and of
all samples. Only requests whose previous request ended before their prefill began are
used (a request co-running with an earlier one is the commonest contamination).
"""

from __future__ import annotations

import argparse
import bisect
import csv
import glob
import json
import math
import os
import statistics
import sys

BATCH = 8192


# ── reading a run ──────────────────────────────────────────────────────────

def arms(run_dir: str) -> list[tuple[int, str, str]]:
    """(streams, backend, path) per arm directory, sorted."""
    out = []
    for p in glob.glob(os.path.join(run_dir, "*streams", "*streams", "*-*")):
        if not os.path.isdir(os.path.join(p, "aiperf")):
            continue
        n = int(os.path.basename(os.path.dirname(p))[:-len("streams")])
        out.append((n, os.path.basename(p).split("-")[0], p))
    return sorted(out)


def find_arm(run_dir: str, streams: int, backend: str) -> str:
    for n, b, p in arms(run_dir):
        if n == streams and b == backend:
            return p
    sys.exit(f"no {backend} arm at {streams} streams under {run_dir}")


def read_requests(arm: str) -> list[dict]:
    """aiperf's per-request records of the profiling phase that completed."""
    out = []
    with open(os.path.join(arm, "aiperf", "profile_export.jsonl")) as f:
        for line in f:
            o = json.loads(line)
            md, mt = o["metadata"], o["metrics"]
            if md.get("benchmark_phase", "profiling") != "profiling" or md.get("was_cancelled"):
                continue
            if "time_to_first_token" not in mt or "usage_prompt_tokens" not in mt:
                continue
            out.append({"start": md["request_start_ns"] / 1e9, "end": md["request_end_ns"] / 1e9,
                        "ttft": mt["time_to_first_token"]["value"] / 1e3,
                        "prompt": int(mt["usage_prompt_tokens"]["value"]),
                        "conv": md.get("conversation_id"), "turn": md.get("turn_index")})
    out.sort(key=lambda r: r["end"])
    return out


def read_metrics(arm: str) -> dict:
    with open(os.path.join(arm, "aiperf", "server_metrics_export.json")) as f:
        return json.load(f)["metrics"]


def _series(metrics, name, **labels):
    m = metrics.get("vllm:" + name)
    if not m:
        return None
    for s in m["series"]:
        if all(s.get("labels", {}).get(k) == v for k, v in labels.items()):
            return s["stats"]
    return None


def read_kvio(arm: str) -> tuple[list[float], dict]:
    with open(os.path.join(arm, "kvio.csv")) as f:
        rows = list(csv.DictReader(f))
    wall = [float(r["wall_s"]) for r in rows]
    cols = {c: [float(r[c]) for r in rows] for c in rows[0] if c != "wall_s"}
    return wall, cols


def pct(samples, q: float) -> float:
    """Nearest rank: the smallest value with at least q of the samples at or below it."""
    if not samples:
        return 0.0
    s = sorted(samples)
    return s[min(max(math.ceil(q * len(s)) - 1, 0), len(s) - 1)]


# ── alignment and samples ──────────────────────────────────────────────────

def _window_index(wall, t):
    return bisect.bisect_left(wall, t)


def align(reqs, wall, cols) -> tuple[float, float]:
    """Offset (s) to add to (request end - first request end) to get kvio's wall_s, and the
    share of prompt tokens left unmatched at that offset."""
    t0 = reqs[0]["end"]
    dp = [0.0] + [cols["prompt_tok"][i] - cols["prompt_tok"][i - 1] for i in range(1, len(wall))]
    total = cols["prompt_tok"][-1] or 1.0

    def err(off):
        sums = [0.0] * len(wall)
        for r in reqs:
            i = _window_index(wall, r["end"] - t0 + off)
            if 0 < i < len(wall):
                sums[i] += r["prompt"]
        return sum(abs(a - b) for a, b in zip(dp[1:], sums[1:]))

    # kvio's poller starts before the profiling phase: search -60..600 s, then refine.
    best = min(((err(o / 10), o / 10) for o in range(-600, 6000)), key=lambda x: x[0])
    fine = min(((err(best[1] + o / 1000), best[1] + o / 1000) for o in range(-150, 151)),
               key=lambda x: x[0])
    return fine[1], fine[0] / (2 * total)


def single_samples(arm: str) -> tuple[list[dict], dict]:
    reqs = read_requests(arm)
    wall, cols = read_kvio(arm)
    off, unmatched = align(reqs, wall, cols)
    t0 = reqs[0]["end"]
    by: dict = {}
    for r in reqs:
        by.setdefault(_window_index(wall, r["end"] - t0 + off), []).append(r)
    out = []
    prev_end = {id(r): (reqs[i - 1]["end"] if i else -1e18) for i, r in enumerate(reqs)}
    for i, lst in by.items():
        if len(lst) != 1 or not 0 < i < len(wall):
            continue
        r = lst[0]
        d = {c: cols[c][i] - cols[c][i - 1] for c in
             ("prompt_tok", "computed_tok", "prefill_sum_s", "ext_hit_tok", "local_hit_tok")}
        if d["prompt_tok"] != r["prompt"] or d["computed_tok"] <= 0 or d["prefill_sum_s"] <= 0:
            continue
        out.append({"P": r["prompt"], "C": d["computed_tok"], "T": d["prefill_sum_s"],
                    "ext": d["ext_hit_tok"], "local": d["local_hit_tok"],
                    "gap_prev": r["end"] - prev_end[id(r)], "ttft": r["ttft"]})
    return out, {"offset_s": off, "unmatched_tokens": unmatched, "requests": len(reqs)}


# ── the fit ────────────────────────────────────────────────────────────────

def features(s) -> list[float]:
    P, C = s["P"], s["C"]
    return [math.ceil(C / BATCH), C, (P * P - (P - C) ** 2) / 2.0]


def lstsq(X, y):
    """Ordinary least squares by the normal equations, columns scaled to unit RMS first (the
    features differ by ten orders of magnitude)."""
    n = len(X[0])
    scale = [math.sqrt(sum(r[j] ** 2 for r in X) / len(X)) or 1.0 for j in range(n)]
    Xs = [[r[j] / scale[j] for j in range(n)] for r in X]
    M = [[sum(r[i] * r[j] for r in Xs) for j in range(n)] + [sum(r[i] * v for r, v in zip(Xs, y))]
         for i in range(n)]
    for i in range(n):
        p = max(range(i, n), key=lambda r: abs(M[r][i]))
        M[i], M[p] = M[p], M[i]
        if abs(M[i][i]) < 1e-12:
            raise ValueError("singular fit")
        for r in range(n):
            if r != i:
                f = M[r][i] / M[i][i]
                M[r] = [a - f * b for a, b in zip(M[r], M[i])]
    return [M[i][n] / M[i][i] / scale[i] for i in range(n)]


def _sse(coef, X, y) -> float:
    return sum((v - sum(c * x for c, x in zip(coef, r))) ** 2 for r, v in zip(X, y))


def nnls(X, y):
    """Least squares with every coefficient >= 0 (a negative cost per step or per token is
    not physical), exactly: the best of the unconstrained fits on every subset of the
    columns whose coefficients are all >= 0 (2^3 subsets here; the NNLS optimum is one of
    them, the unconstrained fit on its active set)."""
    n = len(X[0])
    best = (_sse([0.0] * n, X, y), [0.0] * n)
    for mask in range(1, 1 << n):
        cols = [j for j in range(n) if mask >> j & 1]
        try:
            c = lstsq([[r[j] for j in cols] for r in X], y)
        except ValueError:
            continue
        if min(c) < 0:
            continue
        full = [0.0] * n
        for j, v in zip(cols, c):
            full[j] = v
        e = _sse(full, X, y)
        if e < best[0]:
            best = (e, full)
    return best[1]


def predict(coef, s) -> float:
    return sum(c * x for c, x in zip(coef, features(s)))


def error_report(coef, S) -> dict:
    if not S:
        return {}
    res = [s["T"] - predict(coef, s) for s in S]
    y = [s["T"] for s in S]
    ym = statistics.mean(y)
    rel = [abs(r) / v for r, v in zip(res, y)]
    ss = sum((v - ym) ** 2 for v in y) or 1.0
    return {"n": len(S), "r2": 1 - sum(r * r for r in res) / ss,
            "mae_s": statistics.mean(abs(r) for r in res), "mean_T_s": ym,
            "bias_of_sum": sum(res) / sum(y),
            "median_rel": pct(rel, 0.5), "p90_rel": pct(rel, 0.9)}


def fit(samples, trim: float = 3.0, iters: int = 5):
    S = [s for s in samples if s["gap_prev"] > s["T"] + 0.05]
    keep = S
    coef = nnls([features(s) for s in keep], [s["T"] for s in keep])
    for _ in range(iters):
        res = [s["T"] - predict(coef, s) for s in S]
        mad = statistics.median(abs(r) for r in res) or 1e-9
        keep2 = [s for s, r in zip(S, res) if r <= trim * mad]
        if len(keep2) == len(keep):
            break
        keep = keep2
        coef = nnls([features(s) for s in keep], [s["T"] for s in keep])
    return coef, keep, S


def cmd_fit(a) -> None:
    sel = arms(a.run_dir)
    if a.arm:
        want = {(int(x.split(":")[0]), x.split(":")[1]) for x in a.arm}
        sel = [t for t in sel if (t[0], t[1]) in want]
    pooled, per_arm = [], {}
    for n, b, p in sel:
        S, info = single_samples(p)
        per_arm[(n, b)] = (S, info)
        pooled += S
        print(f"  {n:>3} streams {b:8s}: {info['requests']} requests, {len(S)} single-completion "
              f"windows, kvio offset {info['offset_s']:.3f} s, "
              f"{100 * info['unmatched_tokens']:.1f}% prompt tokens unmatched")
    coef, kept, iso = fit(pooled)
    print(f"\nStep model (pooled, {len(kept)} of {len(iso)} isolated samples kept, "
          f"{len(pooled)} single windows):")
    print(f"  fixed per step   a = {coef[0] * 1e3:.2f} ms   (--step-fixed-ms)")
    print(f"  per token        b = {coef[1] * 1e6:.3f} us   (--step-us-per-token)")
    print(f"  per token x ctx  c = {coef[2] * 1e9:.4f} ns   (--step-ns-per-token-ctx)")
    for name, S in (("kept", kept), ("isolated, all", iso), ("every single window", pooled)):
        e = error_report(coef, S)
        if e:
            print(f"  error on {name:22s} n={e['n']:4d}  R2={e['r2']:.3f}  MAE={e['mae_s']:.3f} s "
                  f"(mean T {e['mean_T_s']:.3f} s)  bias of sum={100 * e['bias_of_sum']:+.1f}%  "
                  f"|rel| p50={100 * e['median_rel']:.0f}% p90={100 * e['p90_rel']:.0f}%")
    print("\nPer arm (same coefficients):")
    for (n, b), (S, _info) in per_arm.items():
        e = error_report(coef, [s for s in S if s["gap_prev"] > s["T"] + 0.05])
        if e:
            print(f"  {n:>3} {b:8s} n={e['n']:4d} R2={e['r2']:.3f} bias={100 * e['bias_of_sum']:+.1f}% "
                  f"|rel| p50={100 * e['median_rel']:.0f}% p90={100 * e['p90_rel']:.0f}%")
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"step_fixed_ms": coef[0] * 1e3, "step_us_per_token": coef[1] * 1e6,
                       "step_ns_per_token_ctx": coef[2] * 1e9,
                       "error_kept": error_report(coef, kept),
                       "error_isolated": error_report(coef, iso)}, f, indent=1)
        print(f"\nwritten {a.json}")


# ── the real reference ─────────────────────────────────────────────────────

def reference(arm: str) -> dict:
    reqs = read_requests(arm)
    m = read_metrics(arm)
    with open(os.path.join(arm, "aiperf", "profile_export_aiperf.json")) as f:
        agg = json.load(f)
    ttft = [r["ttft"] for r in reqs]
    q = _series(m, "request_queue_time_seconds") or {}
    pf = _series(m, "request_prefill_time_seconds") or {}
    e2e = _series(m, "e2e_request_latency_seconds") or {}
    src = {k: (_series(m, "prompt_tokens_by_source", source=k) or {}).get("total", 0.0)
           for k in ("external_kv_transfer", "local_cache_hit", "local_compute")}
    prompt = sum(src.values()) or 1.0
    n = q.get("count", 0) or 1
    dur = agg.get("benchmark_duration", {}).get("avg") or 1.0
    window = float((agg.get("input_config", {}).get("phases") or [{}])[0].get("duration") or dur)
    kv = _series(m, "kv_cache_usage_perc") or {}
    # load/store GB/s over the same window as the benchmark's (bytes moved in it), from
    # kvio.csv's cumulative counters aligned to the requests; without kvio, the totals of
    # the profiling phase over its duration
    lb = (_series(m, "kv_offload_load_bytes") or {}).get("total", 0.0)
    sb = (_series(m, "kv_offload_store_bytes") or {}).get("total", 0.0)
    gb_window = dur
    if os.path.exists(os.path.join(arm, "kvio.csv")):
        wall, cols = read_kvio(arm)
        by_end = sorted(reqs, key=lambda r: r["end"])
        off, _unmatched = align(by_end, wall, cols)
        t_k = lambda t: t - by_end[0]["end"] + off          # noqa: E731

        def at(col, t):
            i = bisect.bisect_left(wall, t)
            if i <= 0:
                return cols[col][0]
            if i >= len(wall):
                return cols[col][-1]
            f = (t - wall[i - 1]) / (wall[i] - wall[i - 1])
            return cols[col][i - 1] + f * (cols[col][i] - cols[col][i - 1])
        t_a, t_b = t_k(min(r["start"] for r in reqs)), t_k(min(r["start"] for r in reqs) + window)
        lb, sb = at("load_bytes", t_b) - at("load_bytes", t_a), at("store_bytes", t_b) - at("store_bytes", t_a)
        gb_window = window
    # requests completed in the window, over it (the benchmark's definition); aiperf's own
    # request_throughput divides by the run plus its grace period (3,720 s)
    t0 = min(r["start"] for r in reqs)
    done_in = sum(1 for r in reqs if r["end"] <= t0 + window)
    return {
        "requests": done_in,
        "requests_per_s": done_in / window,
        "aiperf_requests_per_s": agg.get("request_throughput", {}).get("avg", 0.0),
        "ttft_p50_ms": pct(ttft, 0.5) * 1e3, "ttft_p90_ms": pct(ttft, 0.9) * 1e3,
        "ttft_p99_ms": pct(ttft, 0.99) * 1e3, "ttft_mean_ms": statistics.mean(ttft) * 1e3,
        "queue_mean_ms": q.get("sum", 0) / n * 1e3, "prefill_mean_ms": pf.get("sum", 0) / n * 1e3,
        "pre_engine_mean_ms": (e2e.get("sum", 0) - q.get("sum", 0) - pf.get("sum", 0)) / n * 1e3,
        "ext_hit_pct": 100 * src["external_kv_transfer"] / prompt,
        "local_hit_pct": 100 * src["local_cache_hit"] / prompt,
        "computed_pct": 100 * src["local_compute"] / prompt,
        "mean_prompt_tokens": prompt / n,
        "kv_usage_mean": kv.get("avg", 0.0),
        "load_gbs": lb / gb_window / 1e9, "store_gbs": sb / gb_window / 1e9,
        "duration_s": dur,
    }


REF_ROWS = [("requests/s", "requests_per_s", "{:.3f}"), ("TTFT p50 (s)", "ttft_p50_ms", "s"),
            ("TTFT p90 (s)", "ttft_p90_ms", "s"), ("TTFT p99 (s)", "ttft_p99_ms", "s"),
            ("TTFT mean (s)", "ttft_mean_ms", "s"), ("queue mean (s)", "queue_mean_ms", "s"),
            ("prefill mean (s)", "prefill_mean_ms", "s"),
            ("pre-engine mean (s)", "pre_engine_mean_ms", "s"),
            ("external hit %", "ext_hit_pct", "{:.1f}"), ("local hit %", "local_hit_pct", "{:.1f}"),
            ("computed %", "computed_pct", "{:.1f}"), ("mean prompt (tok)", "mean_prompt_tokens", "{:.0f}"),
            ("GPU KV usage mean", "kv_usage_mean", "{:.3f}"), ("load GB/s", "load_gbs", "{:.2f}"),
            ("store GB/s", "store_gbs", "{:.2f}"), ("requests", "requests", "{:.0f}")]


def _fmt(fmt, v):
    if v is None:
        return "-"
    return f"{v / 1e3:.2f}" if fmt == "s" else fmt.format(v)


def cmd_reference(a) -> None:
    sel = [t for t in arms(a.run_dir) if a.backend in (None, t[1])]
    refs = [(n, b, reference(p)) for n, b, p in sel]
    print("| metric | " + " | ".join(f"{n} {b}" for n, b, _ in refs) + " |")
    print("|---|" + "---|" * len(refs))
    for label, key, fmt in REF_ROWS:
        print(f"| {label} | " + " | ".join(_fmt(fmt, r[key]) for _n, _b, r in refs) + " |")
    if a.json:
        with open(a.json, "w") as f:
            json.dump([{"streams": n, "backend": b, **r} for n, b, r in refs], f, indent=1)


# ── model vs real ──────────────────────────────────────────────────────────

def _read_yaml_counts(path: str) -> dict:
    """The serving request row's counts from the benchmark's --output YAML (the subset of
    YAML dump_yaml writes: nested mappings, lists of mappings, scalars)."""
    with open(path) as f:
        lines = f.read().splitlines()
    rows, cur, in_counts, counts_indent = [], None, False, 0
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        ind = len(ln) - len(ln.lstrip())
        if s.startswith("- ") and ("label:" in s or "name:" in s):
            cur = {"label": s.split(":", 1)[1].strip().strip('"'), "counts": {}}
            rows.append(cur)
            in_counts = False
            continue
        if cur is None:
            continue
        if s == "counts:":
            in_counts, counts_indent = True, ind
            continue
        if in_counts and ind > counts_indent and ":" in s:
            k, v = s.split(":", 1)
            v = v.strip().strip('"')
            try:
                cur["counts"][k.strip()] = float(v)
            except ValueError:
                cur["counts"][k.strip()] = v
        elif in_counts and ind <= counts_indent:
            in_counts = False
    for r in rows:
        if r["label"].startswith("Serving Requests"):
            return r["counts"]
    sys.exit(f"{path}: no 'Serving Requests' row with counts")


def cmd_compare(a) -> None:
    ref = reference(find_arm(a.run_dir, a.streams, a.backend))
    c = _read_yaml_counts(a.bench_yaml)
    print(f"model ({a.bench_yaml}) vs real ({a.backend}, {a.streams} streams)")
    print(f"| metric | model | real | model/real |")
    print("|---|---|---|---|")
    for label, key, fmt in REF_ROWS:
        mv, rv = c.get(key), ref.get(key)
        ratio = (f"{mv / rv:.2f}" if isinstance(mv, float) and rv else "-")
        print(f"| {label} | {_fmt(fmt, mv) if isinstance(mv, float) else '-'} | {_fmt(fmt, rv)} | {ratio} |")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fit")
    f.add_argument("run_dir")
    f.add_argument("--arm", action="append", default=[], help="N:backend (default: every arm)")
    f.add_argument("--json", default=None)
    r = sub.add_parser("reference")
    r.add_argument("run_dir")
    r.add_argument("--backend", default="certus")
    r.add_argument("--json", default=None)
    c = sub.add_parser("compare")
    c.add_argument("bench_yaml")
    c.add_argument("run_dir")
    c.add_argument("--streams", type=int, required=True)
    c.add_argument("--backend", default="certus")
    a = ap.parse_args(argv)
    {"fit": cmd_fit, "reference": cmd_reference, "compare": cmd_compare}[a.cmd](a)


if __name__ == "__main__":
    main()
