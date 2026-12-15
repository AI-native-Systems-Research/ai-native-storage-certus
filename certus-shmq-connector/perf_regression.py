#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Performance regression comparator for the certus-shmq connector.

Parses the client logs written by ``run_multiturn_shmq_certus.py`` (via
``run-bench.sh``) for a REFERENCE and a CANDIDATE, takes the median of each
metric over the runs on each side, and fails if the candidate is worse than the
reference by more than a per-metric tolerance.

Driven by ``perf-regression.sh`` (which runs the A/B on one node); usable on its
own against any saved logs:

    python3 perf_regression.py --ref ref-1.log ref-2.log --cand cand-1.log cand-2.log \
        --out-dir results/

Exit status: 0 = no regression, 1 = regression, 2 = a log could not be parsed
(failed/incomplete run), so a broken run is never mistaken for a pass.

Stdlib only: runs on the host, outside the vLLM container.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path

# ── Metric definitions ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    unit: str
    higher_is_better: bool
    # Gate: max tolerated relative worsening (0.05 = 5%), or None = report only.
    tolerance: float | None
    # Tolerance is in absolute units (e.g. percentage points) instead of relative.
    absolute: bool = False


# Defaults are starting points; calibrate from the run-to-run spread on the
# target node (perf-regression.sh prints the spread of each side) and override
# with --tolerance KEY=VALUE.
METRICS: tuple[Metric, ...] = (
    Metric("output_tok_per_s", "Output throughput", "tok/s", True, 0.05),
    Metric("gen_per_s", "Generations/s", "gen/s", True, None),
    Metric("ttft_mean_s", "TTFT mean", "s", False, 0.10),
    Metric("ttft_p90_s", "TTFT p90 (bucket-interpolated)", "s", False, None),
    # TTFT minus queue time: prefill and first decode step after the scheduler
    # admits the request (vLLM records SCHEDULED after an async KV load lands, so
    # load wait is in queue time). In a batched replay the queue dominates mean
    # TTFT and hides changes here.
    Metric("ttft_after_sched_mean_s", "TTFT after scheduling (TTFT - queue)", "s", False, 0.15),
    Metric("itl_mean_s", "Inter-token latency mean", "s", False, 0.10),
    Metric("e2e_mean_s", "Request latency mean", "s", False, None),
    Metric("hit_rate_pct", "Certus prefix-cache hit rate", "%", True, 3.0, absolute=True),
    Metric("load_mb_per_gen", "Certus load per generation", "MB", True, None),
    Metric("store_mb_per_gen", "Certus store per generation", "MB", True, None),
    Metric("preemptions", "Preemptions", "", False, None),
    # Same workload check: with greedy sampling both sides replay the same
    # conversations, so total prompt tokens should match closely.
    Metric("prompt_tokens", "Prompt tokens (workload check)", "", False, None),
)
METRICS_BY_KEY = {m.key: m for m in METRICS}


class LogParseError(ValueError):
    """The log is missing the lines a completed run always prints."""


# ── Log parsing ───────────────────────────────────────────────────────────────

_DONE_RE = re.compile(
    r"^\[run\] DONE rounds=(?P<rounds>\d+) generations=(?P<gens>\d+) "
    r"elapsed=(?P<elapsed>[0-9.]+)s"
)
_PROM_ROUND_RE = re.compile(r"^\[prom\] round (?P<round>\d+): (?P<body>.*)$")
_HISTJSON_PREFIX = "[prom] histjson "
_SAMPLING_RE = re.compile(r"^\[run\] sampling: (?P<settings>.*)$")


def parse_sampling(text: str) -> str | None:
    """The run's '[run] sampling: ...' settings (temperature, seed, ...), or None
    for a log from a driver that does not print them."""
    for line in text.splitlines():
        if m := _SAMPLING_RE.match(line.strip()):
            return m.group("settings").strip()
    return None
_KV_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=([0-9.eE+-]+)")


def hist_quantile(hist: dict, q: float) -> float:
    """Quantile from a Prometheus cumulative-bucket histogram.

    Linear interpolation inside the bucket holding the q-th observation (the
    same approach as PromQL's histogram_quantile). The result is only as fine as
    the bucket edges; that is why p90 is report-only by default.
    """
    count = hist["count"]
    if count <= 0:
        return math.nan
    rank = q * count
    prev_le, prev_cum = 0.0, 0
    for le_str, cum in hist["buckets"].items():
        le = math.inf if le_str == "+Inf" else float(le_str)
        if cum >= rank:
            if math.isinf(le):
                return prev_le  # beyond the last finite edge: report the edge
            if cum == prev_cum:
                return le
            return prev_le + (le - prev_le) * (rank - prev_cum) / (cum - prev_cum)
        prev_le, prev_cum = le, cum
    return prev_le


def parse_log(text: str) -> dict[str, float]:
    """Extract the metrics of one completed run from its client log."""
    done = None
    # The driver prints each round's counter DELTA (bare and *_total names alike),
    # so whole-run values are the sum over rounds.
    totals: dict[str, float] | None = None
    hists: dict | None = None
    for line in text.splitlines():
        line = line.strip()
        if m := _DONE_RE.match(line):
            done = m
        elif m := _PROM_ROUND_RE.match(line):
            totals = totals if totals is not None else {}
            for k, v in _KV_RE.findall(m.group("body")):
                totals[k] = totals.get(k, 0.0) + float(v)
        elif line.startswith(_HISTJSON_PREFIX):
            hists = json.loads(line[len(_HISTJSON_PREFIX):])

    missing = [
        name
        for name, val in (("'[run] DONE'", done), ("'[prom] round N'", totals), ("'[prom] histjson'", hists))
        if val is None
    ]
    if missing:
        raise LogParseError(f"incomplete run log: missing {', '.join(missing)} line(s)")
    assert done is not None and totals is not None and hists is not None

    def counter(name: str) -> float:
        # Prefer the *_total sample; fall back to the bare name.
        for key in (f"{name}_total", name):
            if key in totals:
                return totals[key]
        raise LogParseError(f"prom round lines have no '{name}' counter")

    def hist(name: str) -> dict:
        try:
            return hists[f"vllm:{name}"]
        except KeyError:
            raise LogParseError(f"histjson has no 'vllm:{name}' histogram") from None

    elapsed = float(done.group("elapsed"))
    gens = int(done.group("gens"))
    if elapsed <= 0 or gens <= 0:
        raise LogParseError(f"degenerate run: generations={gens} elapsed={elapsed}s")

    ttft, itl, e2e = hist("time_to_first_token_seconds"), hist("inter_token_latency_seconds"), hist("e2e_request_latency_seconds")
    queue = hist("request_queue_time_seconds")
    queries = counter("external_prefix_cache_queries")
    mb = 1024 * 1024
    return {
        "rounds": int(done.group("rounds")),
        "generations": gens,
        "elapsed_s": elapsed,
        "output_tok_per_s": counter("generation_tokens") / elapsed,
        "gen_per_s": gens / elapsed,
        "ttft_mean_s": ttft["sum"] / ttft["count"],
        "ttft_p90_s": hist_quantile(ttft, 0.90),
        "ttft_after_sched_mean_s": ttft["sum"] / ttft["count"] - queue["sum"] / queue["count"],
        "itl_mean_s": itl["sum"] / itl["count"],
        "e2e_mean_s": e2e["sum"] / e2e["count"],
        "hit_rate_pct": 100.0 * counter("external_prefix_cache_hits") / queries if queries else 0.0,
        "load_mb_per_gen": counter("kv_offload_load_bytes") / gens / mb,
        "store_mb_per_gen": counter("kv_offload_store_bytes") / gens / mb,
        "preemptions": counter("num_preemptions"),
        "prompt_tokens": counter("prompt_tokens"),
    }


# ── Comparison ────────────────────────────────────────────────────────────────


@dataclass
class Row:
    metric: Metric
    ref: float
    cand: float
    ref_spread: float  # (max-min)/median across runs, relative; abs for absolute metrics
    cand_spread: float
    change: float  # signed: relative for relative metrics, absolute otherwise
    worsening: float  # >0 = candidate worse, in the tolerance's units
    regressed: bool

    @property
    def status(self) -> str:
        if self.metric.tolerance is None:
            return "info"
        return "REGRESSED" if self.regressed else "ok"


def _spread(values: list[float], absolute: bool) -> float:
    if len(values) < 2:
        return 0.0
    lo, hi = min(values), max(values)
    if absolute:
        return hi - lo
    med = statistics.median(values)
    return (hi - lo) / abs(med) if med else 0.0


def compare(ref_runs: list[dict], cand_runs: list[dict], tolerances: dict[str, float | None] | None = None) -> list[Row]:
    if not ref_runs or not cand_runs:
        raise ValueError("need at least one run on each side")
    tolerances = tolerances or {}
    rows = []
    for metric in METRICS:
        tol = tolerances.get(metric.key, metric.tolerance)
        metric = Metric(metric.key, metric.label, metric.unit, metric.higher_is_better, tol, metric.absolute)
        rv = [r[metric.key] for r in ref_runs]
        cv = [r[metric.key] for r in cand_runs]
        ref, cand = statistics.median(rv), statistics.median(cv)
        if metric.absolute:
            change = cand - ref
        else:
            change = (cand - ref) / abs(ref) if ref else (0.0 if cand == ref else math.inf)
        worsening = -change if metric.higher_is_better else change
        regressed = tol is not None and worsening > tol
        rows.append(Row(metric, ref, cand, _spread(rv, metric.absolute), _spread(cv, metric.absolute), change, worsening, regressed))
    return rows


# ── Reporting ─────────────────────────────────────────────────────────────────


def _fmt(v: float) -> str:
    if math.isnan(v) or math.isinf(v):
        return str(v)
    if abs(v) >= 100:
        return f"{v:,.0f}"
    if abs(v) >= 1:
        return f"{v:.2f}"
    return f"{v:.4f}"


def _fmt_change(row: Row) -> str:
    if row.metric.absolute:
        return f"{row.change:+.2f} pts"
    return f"{100 * row.change:+.1f}%"


def _fmt_tol(m: Metric) -> str:
    if m.tolerance is None:
        return "-"
    return f"{m.tolerance:.2f} pts" if m.absolute else f"{100 * m.tolerance:.0f}%"


def _fmt_spread(v: float, m: Metric) -> str:
    return f"{v:.2f} pts" if m.absolute else f"{100 * v:.1f}%"


def render_markdown(rows: list[Row], ref_label: str, cand_label: str, n_ref: int, n_cand: int,
                    sampling: str | None = None) -> str:
    regressed = [r for r in rows if r.regressed]
    verdict = "FAIL: performance regression" if regressed else "PASS: no performance regression"
    lines = [
        f"# Connector performance regression: {verdict}",
        "",
        f"- Reference: `{ref_label}` ({n_ref} run{'s' * (n_ref != 1)})",
        f"- Candidate: `{cand_label}` ({n_cand} run{'s' * (n_cand != 1)})",
        f"- Sampling (all runs): `{sampling}`" if sampling else
        "- Sampling: **not recorded in the logs** (older driver); the sides may have replayed different conversations",
        "- Values are medians over runs. Spread = (max - min) / median across a side's runs.",
        "",
        "| Metric | Reference | Candidate | Change | Tolerance | Ref spread | Cand spread | Status |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        unit = f" {r.metric.unit}" if r.metric.unit else ""
        lines.append(
            f"| {r.metric.label} | {_fmt(r.ref)}{unit} | {_fmt(r.cand)}{unit} | {_fmt_change(r)} | "
            f"{_fmt_tol(r.metric)} | {_fmt_spread(r.ref_spread, r.metric)} | "
            f"{_fmt_spread(r.cand_spread, r.metric)} | {r.status} |"
        )
    noisy = [
        r for r in rows
        if r.metric.tolerance is not None and max(r.ref_spread, r.cand_spread) > r.metric.tolerance
    ]
    if noisy:
        lines += [
            "",
            "**Warning:** run-to-run spread exceeds the tolerance for: "
            + ", ".join(r.metric.label for r in noisy)
            + ". The verdict for those metrics is unreliable; add runs (RUNS=) or widen the tolerance.",
        ]
    return "\n".join(lines) + "\n"


def _parse_tolerances(items: list[str]) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for item in items:
        key, sep, val = item.partition("=")
        if not sep or key not in METRICS_BY_KEY:
            raise SystemExit(f"--tolerance expects KEY=VALUE with KEY in {sorted(METRICS_BY_KEY)}; got {item!r}")
        out[key] = None if val.lower() in ("none", "off", "-") else float(val)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ref", nargs="+", required=True, type=Path, help="reference run client logs")
    ap.add_argument("--cand", nargs="+", required=True, type=Path, help="candidate run client logs")
    ap.add_argument("--ref-label", default="reference")
    ap.add_argument("--cand-label", default="candidate")
    ap.add_argument("--tolerance", action="append", default=[], metavar="KEY=VALUE",
                    help="override a gate, e.g. output_tok_per_s=0.08, ttft_p90_s=0.2, itl_mean_s=none")
    ap.add_argument("--out-dir", type=Path, help="write summary.md and summary.json here")
    args = ap.parse_args(argv)
    tolerances = _parse_tolerances(args.tolerance)

    sides: dict[str, list[dict]] = {}
    sampling: dict[Path, str | None] = {}
    for side, paths in (("ref", args.ref), ("cand", args.cand)):
        runs = []
        for p in paths:
            try:
                text = p.read_text(errors="replace")
                runs.append(parse_log(text))
            except (OSError, LogParseError, json.JSONDecodeError) as e:
                print(f"error: {p}: {e}", file=sys.stderr)
                return 2
            sampling[p] = parse_sampling(text)
        sides[side] = runs

    # The replay appends each reply to the next prompt, so runs sampled
    # differently replay different conversations: refuse to compare them.
    recorded = {s for s in sampling.values() if s is not None}
    if len(recorded) > 1:
        print("error: runs used different sampling settings; they did not replay the same workload:",
              file=sys.stderr)
        for p, s in sampling.items():
            print(f"  {p}: {s or '(not recorded)'}", file=sys.stderr)
        return 2
    if None in sampling.values():
        print("warning: some logs do not record their sampling settings: "
              + ", ".join(str(p) for p, s in sampling.items() if s is None), file=sys.stderr)
    common_sampling = recorded.pop() if recorded and None not in sampling.values() else None

    rows = compare(sides["ref"], sides["cand"], tolerances)
    md = render_markdown(rows, args.ref_label, args.cand_label, len(sides["ref"]), len(sides["cand"]),
                         common_sampling)
    print(md, end="")
    regressed = any(r.regressed for r in rows)
    if args.out_dir:
        args.out_dir.mkdir(parents=True, exist_ok=True)
        (args.out_dir / "summary.md").write_text(md)
        (args.out_dir / "summary.json").write_text(json.dumps({
            "verdict": "fail" if regressed else "pass",
            "sampling": common_sampling,
            "reference": {"label": args.ref_label, "logs": [str(p) for p in args.ref], "runs": sides["ref"]},
            "candidate": {"label": args.cand_label, "logs": [str(p) for p in args.cand], "runs": sides["cand"]},
            "metrics": [
                {"key": r.metric.key, "label": r.metric.label, "unit": r.metric.unit,
                 "higher_is_better": r.metric.higher_is_better, "tolerance": r.metric.tolerance,
                 "absolute": r.metric.absolute, "reference": r.ref, "candidate": r.cand,
                 "change": r.change, "ref_spread": r.ref_spread, "cand_spread": r.cand_spread,
                 "status": r.status}
                for r in rows
            ],
        }, indent=2) + "\n")
    return 1 if regressed else 0


if __name__ == "__main__":
    sys.exit(main())
