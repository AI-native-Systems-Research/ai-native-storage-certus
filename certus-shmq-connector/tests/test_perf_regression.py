# SPDX-License-Identifier: Apache-2.0
"""Unit tests for perf_regression.py (the A/B performance gate's comparator)."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import perf_regression as pr  # noqa: E402

TTFT_EDGES = ["0.25", "0.5", "1.0", "2.5", "5.0", "7.5", "10.0", "20.0", "40.0", "+Inf"]


def make_log(
    *,
    elapsed: float = 100.0,
    gens: int = 600,
    gen_tokens: int = 15000,
    hits: int = 75000,
    queries: int = 95000,
    load_bytes: int = 10 * 2**30,
    store_bytes: int = 2 * 2**30,
    preemptions: int = 10,
    ttft_sum: float = 3600.0,
    itl_sum: float = 2550.0,
    itl_count: int = 85000,
    e2e_sum: float = 6600.0,
    queue_sum: float = 3300.0,
    ttft_cum: list[int] | None = None,
    noise: str = "",
    sampling: str | None = "temperature=0.0 top_p=0.95 max_tokens=150 seed=1234",
) -> str:
    ttft_cum = ttft_cum or [30, 120, 260, 370, 430, 560, 570, 600, 600, 600]
    hists = {
        "vllm:time_to_first_token_seconds": {
            "count": gens, "sum": ttft_sum, "buckets": dict(zip(TTFT_EDGES, ttft_cum)),
        },
        "vllm:inter_token_latency_seconds": {
            "count": itl_count, "sum": itl_sum, "buckets": {"0.05": itl_count, "+Inf": itl_count},
        },
        "vllm:e2e_request_latency_seconds": {
            "count": gens, "sum": e2e_sum, "buckets": {"10.0": gens, "+Inf": gens},
        },
        "vllm:request_queue_time_seconds": {
            "count": gens, "sum": queue_sum, "buckets": {"10.0": gens, "+Inf": gens},
        },
    }

    # The driver prints per-round DELTAS (bare and *_total names alike); split
    # each whole-run total across two rounds so parse_log must sum them.
    def round_line(n, frac):
        vals = {
            "external_prefix_cache_hits": hits, "external_prefix_cache_queries": queries,
            "generation_tokens": gen_tokens, "kv_offload_load_bytes": load_bytes,
            "kv_offload_store_bytes": store_bytes, "num_preemptions": preemptions,
            "prompt_tokens": queries,
        }
        parts = []
        for k, v in vals.items():
            d = round(v * frac) if frac < 1 else v - round(v * 0.25)
            parts += [f"{k}={d}", f"{k}_total={d}"]
        return f"[prom] round {n}: " + " ".join(parts) + " request_success_total=100"

    early, last = round_line(1, 0.25), round_line(6, 1)
    return "\n".join([
        "[run-bench] image=abc gpu=0",
        "[run] model=NousResearch/Meta-Llama-3-8B-Instruct",
        f"[run] sampling: {sampling}" if sampling is not None else "",
        noise,
        early,
        "[run] round 1: 100 prompts in 8.0s  (100 convs still alive)",
        last,
        "[prom] hist time_to_first_token_seconds: n=600 mean=6.0s p50=5.000s",
        "[prom] histjson " + json.dumps(hists),
        f"[run] DONE rounds=6 generations={gens} elapsed={elapsed}s ({gens / elapsed if elapsed else 0:.1f} gen/s)",
        "(MainProcess pid=1) INFO [shutdown] MPClient: complete",
    ]) + "\n"


# ── parse_log ────────────────────────────────────────────────────────────────


def test_parse_log_extracts_metrics_from_last_round():
    m = pr.parse_log(make_log())
    assert m["rounds"] == 6 and m["generations"] == 600
    assert m["output_tok_per_s"] == pytest.approx(150.0)
    assert m["gen_per_s"] == pytest.approx(6.0)
    assert m["ttft_mean_s"] == pytest.approx(6.0)
    assert m["itl_mean_s"] == pytest.approx(0.03)
    assert m["e2e_mean_s"] == pytest.approx(11.0)
    assert m["hit_rate_pct"] == pytest.approx(100 * 75000 / 95000)
    assert m["load_mb_per_gen"] == pytest.approx(10 * 1024 / 600)
    assert m["preemptions"] == 10


def test_parse_log_sums_per_round_deltas():
    # Only the last round's deltas would give 75% of every counter.
    m = pr.parse_log(make_log(gen_tokens=20000, hits=80000, queries=100000))
    assert m["output_tok_per_s"] == pytest.approx(200.0)
    assert m["hit_rate_pct"] == pytest.approx(80.0)


def test_parse_log_ttft_after_scheduling_subtracts_queue():
    m = pr.parse_log(make_log(ttft_sum=3600.0, queue_sum=3300.0))  # 6.0 s - 5.5 s
    assert m["ttft_after_sched_mean_s"] == pytest.approx(0.5)


def test_parse_log_ignores_progress_bar_and_vllm_noise():
    noisy = "Processed prompts: 3%|▎ | 3/100 [00:04<02:12] [prom] round 9: generation_tokens_total=1"
    assert pr.parse_log(make_log(noise=noisy))["output_tok_per_s"] == pytest.approx(150.0)


@pytest.mark.parametrize("drop", ["[run] DONE", "[prom] round 6", "[prom] histjson"])
def test_parse_log_rejects_incomplete_run(drop):
    text = "\n".join(line for line in make_log().splitlines() if not line.startswith(drop))
    if drop == "[prom] round 6":  # also drop round 1, else it would be used as the last round
        text = "\n".join(line for line in text.splitlines() if not line.startswith("[prom] round"))
    with pytest.raises(pr.LogParseError):
        pr.parse_log(text)


def test_parse_log_rejects_engine_init_failure():
    text = "Traceback (most recent call last):\nRuntimeError: Engine core initialization failed.\n"
    with pytest.raises(pr.LogParseError, match="incomplete run log"):
        pr.parse_log(text)


def test_parse_log_rejects_degenerate_run():
    with pytest.raises(pr.LogParseError, match="degenerate"):
        pr.parse_log(make_log(elapsed=0.0))


# ── hist_quantile ────────────────────────────────────────────────────────────


def test_hist_quantile_interpolates_within_bucket():
    h = {"count": 100, "buckets": {"1.0": 50, "2.0": 100, "+Inf": 100}}
    assert pr.hist_quantile(h, 0.5) == pytest.approx(1.0)
    assert pr.hist_quantile(h, 0.75) == pytest.approx(1.5)
    assert pr.hist_quantile(h, 0.25) == pytest.approx(0.5)


def test_hist_quantile_beyond_last_finite_edge_returns_edge():
    h = {"count": 10, "buckets": {"1.0": 5, "+Inf": 10}}
    assert pr.hist_quantile(h, 0.9) == 1.0


def test_hist_quantile_empty_is_nan():
    assert math.isnan(pr.hist_quantile({"count": 0, "buckets": {}}, 0.9))


# ── compare ──────────────────────────────────────────────────────────────────


def runs(**kw):
    return [pr.parse_log(make_log(**kw))]


def status(rows, key):
    return next(r for r in rows if r.metric.key == key).status


def test_identical_runs_pass():
    rows = pr.compare(runs(), runs())
    assert not any(r.regressed for r in rows)


def test_throughput_drop_beyond_tolerance_regresses():
    # 6% fewer output tokens in the same time -> 6% throughput drop > 5% gate.
    rows = pr.compare(runs(), runs(gen_tokens=14100))
    assert status(rows, "output_tok_per_s") == "REGRESSED"


def test_throughput_drop_within_tolerance_passes():
    rows = pr.compare(runs(), runs(gen_tokens=14400))  # -4%
    assert status(rows, "output_tok_per_s") == "ok"


def test_throughput_gain_never_regresses():
    rows = pr.compare(runs(), runs(gen_tokens=30000))
    assert status(rows, "output_tok_per_s") == "ok"


def test_latency_increase_regresses_and_decrease_passes():
    assert status(pr.compare(runs(), runs(ttft_sum=4000.0)), "ttft_mean_s") == "REGRESSED"  # +11%
    assert status(pr.compare(runs(), runs(ttft_sum=1000.0)), "ttft_mean_s") == "ok"
    assert status(pr.compare(runs(), runs(itl_sum=2850.0)), "itl_mean_s") == "REGRESSED"  # +11.8%


def test_ttft_after_scheduling_gate_catches_what_mean_ttft_hides():
    # Queue unchanged at 5.5 s; post-schedule TTFT 0.36 s -> 0.58 s (+61%),
    # mean TTFT only +3.7% (the vLLM 0.30 -> 0.35 case).
    ref = runs(ttft_sum=600 * 5.86, queue_sum=600 * 5.5)
    cand = runs(ttft_sum=600 * 6.08, queue_sum=600 * 5.5)
    rows = pr.compare(ref, cand)
    assert status(rows, "ttft_mean_s") == "ok"
    assert status(rows, "ttft_after_sched_mean_s") == "REGRESSED"


def test_hit_rate_gate_is_absolute_points():
    ref = runs(hits=76000, queries=95000)  # 80.0%
    assert status(pr.compare(ref, runs(hits=73625, queries=95000)), "hit_rate_pct") == "ok"  # -2.5 pts
    assert status(pr.compare(ref, runs(hits=72200, queries=95000)), "hit_rate_pct") == "REGRESSED"  # -4 pts


def test_report_only_metrics_never_regress():
    rows = pr.compare(runs(), runs(preemptions=1000, e2e_sum=60000.0))
    assert status(rows, "preemptions") == "info" and status(rows, "e2e_mean_s") == "info"
    assert not any(r.regressed for r in rows)


def test_median_resists_one_outlier_run():
    ref = runs() * 3
    cand = runs() + runs() + runs(gen_tokens=5000)  # one bad run out of three
    assert status(pr.compare(ref, cand), "output_tok_per_s") == "ok"


def test_tolerance_override_and_disable():
    cand = runs(gen_tokens=14100)  # -6%
    assert status(pr.compare(runs(), cand, {"output_tok_per_s": 0.08}), "output_tok_per_s") == "ok"
    assert status(pr.compare(runs(), cand, {"output_tok_per_s": None}), "output_tok_per_s") == "info"
    assert status(pr.compare(runs(), runs(), {"ttft_p90_s": 0.2}), "ttft_p90_s") == "ok"


def test_compare_requires_runs_on_both_sides():
    with pytest.raises(ValueError):
        pr.compare([], runs())


# ── report + CLI ─────────────────────────────────────────────────────────────


def test_markdown_warns_when_spread_exceeds_tolerance():
    ref = runs() + runs(gen_tokens=12000)  # 20% spread on throughput
    md = pr.render_markdown(pr.compare(ref, runs()), "ref", "cand", 2, 1)
    assert "Warning" in md and "Output throughput" in md.split("Warning")[1]


def write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def test_main_pass_writes_summaries(tmp_path, capsys):
    ref = write(tmp_path, "ref.log", make_log())
    cand = write(tmp_path, "cand.log", make_log())
    rc = pr.main(["--ref", ref, "--cand", cand, "--out-dir", str(tmp_path / "out")])
    assert rc == 0
    assert "PASS" in capsys.readouterr().out
    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    assert summary["verdict"] == "pass" and len(summary["candidate"]["runs"]) == 1
    assert (tmp_path / "out" / "summary.md").read_text().startswith("# Connector performance regression: PASS")


def test_main_regression_exits_1(tmp_path):
    ref = write(tmp_path, "ref.log", make_log())
    cand = write(tmp_path, "cand.log", make_log(gen_tokens=10000))
    assert pr.main(["--ref", ref, "--cand", cand]) == 1


def test_main_broken_run_exits_2_not_pass(tmp_path, capsys):
    ref = write(tmp_path, "ref.log", make_log())
    cand = write(tmp_path, "cand.log", "RuntimeError: Engine core initialization failed.\n")
    assert pr.main(["--ref", ref, "--cand", cand]) == 2
    assert "incomplete run log" in capsys.readouterr().err


def test_main_rejects_unknown_tolerance_key(tmp_path):
    log = write(tmp_path, "r.log", make_log())
    with pytest.raises(SystemExit):
        pr.main(["--ref", log, "--cand", log, "--tolerance", "bogus=1"])


# ── sampling consistency ─────────────────────────────────────────────────────


def test_parse_sampling_reads_the_settings_line():
    assert pr.parse_sampling(make_log()) == "temperature=0.0 top_p=0.95 max_tokens=150 seed=1234"
    assert pr.parse_sampling(make_log(sampling=None)) is None


def test_main_refuses_runs_with_different_sampling(tmp_path, capsys):
    ref = write(tmp_path, "ref.log", make_log())
    cand = write(tmp_path, "cand.log", make_log(sampling="temperature=0.7 top_p=0.95 max_tokens=150 seed=None"))
    assert pr.main(["--ref", ref, "--cand", cand]) == 2
    assert "different sampling settings" in capsys.readouterr().err


def test_main_reports_sampling_and_warns_when_missing(tmp_path, capsys):
    ref = write(tmp_path, "ref.log", make_log())
    cand = write(tmp_path, "cand.log", make_log())
    assert pr.main(["--ref", ref, "--cand", cand, "--out-dir", str(tmp_path / "o")]) == 0
    assert "Sampling (all runs): `temperature=0.0" in capsys.readouterr().out
    assert json.loads((tmp_path / "o" / "summary.json").read_text())["sampling"].startswith("temperature=0.0")
    old = write(tmp_path, "old.log", make_log(sampling=None))
    assert pr.main(["--ref", old, "--cand", cand]) == 0
    captured = capsys.readouterr()
    assert "do not record their sampling" in captured.err and "not recorded in the logs" in captured.out


# ── shared driver sampling defaults (benchmarks/kv-offload-replay/run_multiturn_common.py) ──

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "benchmarks" / "kv-offload-replay"))
import run_multiturn_common as common  # noqa: E402


class _SP:
    def __init__(self, **kw):
        self.kw = kw


@pytest.mark.parametrize("env, temperature, seed", [
    ({}, 0.0, 1234),
    ({"TEMPERATURE": "", "SEED": ""}, 0.0, 1234),  # forwarded-but-unset
    ({"TEMPERATURE": "0.7", "SEED": "42"}, 0.7, 42),
    ({"SEED": "none"}, 0.0, None),
])
def test_driver_sampling_defaults_are_greedy_and_seeded(monkeypatch, env, temperature, seed):
    monkeypatch.delenv("TEMPERATURE", raising=False)
    monkeypatch.delenv("SEED", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    sp = common.make_sampling_params(_SP, 150)
    assert sp.kw == {"temperature": temperature, "top_p": 0.95, "max_tokens": 150, "seed": seed}
    assert common.apply_engine_seed({}) == ({} if seed is None else {"seed": seed})
