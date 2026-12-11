# SPDX-License-Identifier: Apache-2.0
"""--mode serving: the model of vLLM 0.30's scheduler (serving_sched.py), its load generation
(serving_trace.py) and statistics, against a fake connector on a virtual clock (no server, GPU
or vLLM; deterministic), plus the benchmark's wiring of it to the step loop.

    cd benchmarks/certus-connector-bench && python -m pytest tests -q
"""
import json

import pytest

import serving_sched as ss
import serving_trace as st
from serving_fakes import (FakeConnector, ListWorkload, VirtualClock, chunks_of, keys_for,
                           request, run)

B = ss.BLOCK_TOKENS


# ── step time ──

def test_step_model_counts_tokens_and_attention_pairs():
    m = ss.StepModel(fixed_s=0.01, per_token_s=1e-5, per_token_ctx_s=1e-9)
    assert m([]) == 0.0 and m([(5, 0)]) == 0.0
    # 100 tokens at positions 1000..1099: 100 x (1000 + 50) attention pairs
    assert m([(1000, 100)]) == pytest.approx(0.01 + 100e-5 + 100 * 1050 * 1e-9)
    # two requests in one step: one fixed cost, tokens and pairs add
    assert m([(0, 10), (0, 10)]) == pytest.approx(0.01 + 20e-5 + 2 * 10 * 5 * 1e-9)
    # a decode token at position s attends s + 1/2 (the formula's n(s + n/2) at n = 1)
    assert m([(4000, 1)]) == pytest.approx(0.01 + 1e-5 + 4000.5e-9)


def test_chunked_prefill_sums_to_the_per_request_formula():
    """A prompt computed in chunks of the budget: the chunks' attention pairs add up to
    (P^2 - (P - C)^2) / 2, the formula serving_calibrate.py fits."""
    sched, _c, steps, _st = run([request(0, 20000)], model=ss.StepModel(fixed_s=0.1))
    ch = chunks_of(steps, 0)
    assert ch == [(0, 8192), (8192, 8192), (16384, 3616)]
    pairs = sum(n * (s + n / 2) for s, n in ch)
    assert pairs == pytest.approx(20000 ** 2 / 2)


# ── admission ──

def test_token_budget_is_shared_first_come_first_served():
    r0, r1 = request(0, 6000), request(1, 6000)
    _s, _c, steps, _st = run([r0, r1])
    # one step: r0 whole, r1's first 2192; the next: r1's rest
    assert steps[0][2] == [(0, 0, 6000), (1, 0, 2192)]
    assert steps[1][2] == [(1, 2192, 3808)]
    assert r0.t_first == pytest.approx(0.1) and r1.t_first == pytest.approx(0.2)


def test_running_requests_are_scheduled_before_waiting_ones():
    """A request mid-prefill keeps its chunk ahead of a newer request."""
    sched, _c, steps, _st = run([request(0, 12000), request(1, 4000, t=0.05)])
    # step 1: r0 8192; step 2: r0's rest (3808) first, then r1 (4000) in the same budget
    assert steps[0][2] == [(0, 0, 8192)]
    assert steps[1][2] == [(0, 8192, 3808), (1, 0, 4000)]


def test_admission_waits_for_free_gpu_kv_blocks():
    """Pool of 10 blocks, prompts of 8 blocks: the whole prompt must fit
    (full_sequence_must_fit), so the second request waits for the first to finish and free
    its blocks (at once: they stay cached, evictable), even though the budget has room."""
    cfg = ss.SchedulerConfig(num_gpu_blocks=10)
    r0, r1 = request(0, 8 * B), request(1, 8 * B)
    sched, _c, steps, _st = run([r0, r1], cfg=cfg)
    assert steps[0][2] == [(0, 0, 8 * B)]
    assert steps[1][2] == [(1, 0, 8 * B)]
    assert sched.pool.evictions >= 6       # r1 took r0's cached blocks


def test_head_of_line_blocks_later_requests_that_would_fit():
    """vLLM's waiting loop stops at the first request that does not fit; it does not skip."""
    cfg = ss.SchedulerConfig(num_gpu_blocks=12)
    sched, _c, steps, _st = run([request(0, 8 * B), request(1, 8 * B), request(2, 2 * B)],
                                cfg=cfg)
    assert [c[0] for c in steps[0][2]] == [0]       # r2 would fit, but r1 is ahead
    assert [c[0] for c in steps[1][2]] == [1, 2]


def test_max_num_seqs_limits_running_requests():
    cfg = ss.SchedulerConfig(max_num_seqs=2)
    sched, _c, steps, _st = run([request(i, 100) for i in range(3)], cfg=cfg)
    assert [c[0] for c in steps[0][2]] == [0, 1]
    assert [c[0] for c in steps[1][2]] == [2]


# ── prefix caching and loads ──

def test_local_prefix_hit_needs_no_load_and_only_the_rest_is_looked_up():
    """Turn 2 of a conversation after turn 1 finished: its blocks are still in the GPU prefix
    cache, so it computes only its new blocks and the connector looks up only past them."""
    k = keys_for("conv", 20)
    r1 = request(0, 10 * B, keys=k[:10])
    r2 = request(1, 20 * B, keys=k[:20], t=1.0)
    sched, conn, steps, _st = run([r1, r2])
    assert r2.local_hit_tokens == 10 * B and r2.ext_hit_tokens == 0
    assert chunks_of(steps, 1) == [(10 * B, 10 * B)]
    lookups = [c for c in conn.calls if c[0] == "lookup"]
    assert lookups[-1][1] == 10                # keys 10..19 only
    assert not conn.loads


def test_local_hit_never_covers_the_last_prompt_token():
    """At most num_tokens - 1 tokens hit the GPU prefix cache, in vLLM's 16-token GPU blocks:
    an identical prompt recomputes its last 16 tokens, and the connector looks nothing up
    (less than one 64-token chunk is left)."""
    k = keys_for("same", 4)
    r1, r2 = request(0, 4 * B, keys=k), request(1, 4 * B, keys=k, t=1.0)
    _s, conn, steps, _st = run([r1, r2])
    assert r2.local_hit_tokens == 4 * B - 16 and r2.ext_hit_tokens == 0
    assert chunks_of(steps, 1) == [(4 * B - 16, 16)]
    assert [c for c in conn.calls if c[0] == "lookup"][-1] == ("lookup", 0, 0)


def test_external_hit_is_one_load_and_the_request_waits_for_it():
    """Blocks only in the tier: one load job (lookup to the first miss), the request waits
    in WAITING_FOR_REMOTE_KVS, then computes the rest. vLLM's queue time includes the load;
    prefill time starts when the request is scheduled after it."""
    k = keys_for("conv", 30)
    r = request(0, 30 * B, keys=k)
    sched, conn, steps, _st = run([r], conn_kw={"stored": k[:20], "load_s": 0.5})
    assert conn.loads == [(0.0, r, 20)]
    assert r.ext_hit_tokens == 20 * B and r.local_hit_tokens == 0
    assert chunks_of(steps, 0) == [(20 * B, 10 * B)]
    assert r.t_load_reaped >= 0.5 and r.t_scheduled >= r.t_load_reaped
    assert r.t_scheduled - r.t_queued >= 0.5          # queue includes the load
    assert r.t_first - r.t_scheduled == pytest.approx(0.1)   # one step of 0.1 s


def test_fully_loaded_prompt_recomputes_its_last_token():
    k = keys_for("conv", 10)
    r = request(0, 10 * B, keys=k)
    _s, _c, steps, _st = run([r], conn_kw={"stored": k, "load_s": 0.01})
    assert r.ext_hit_tokens == 10 * B
    assert chunks_of(steps, 0) == [(10 * B - 1, 1)]


def test_load_completion_is_seen_at_step_granularity():
    """A load that finishes mid-step is reaped by that step's one get_finished() poll at its
    end, and the request is scheduled in the next step: the load's wait rounds up."""
    a = request(0, 4000)                            # a step of 0.1 s runs meanwhile
    k = keys_for("b", 10)
    b_ = request(1, 10 * B, keys=k, t=0.0)
    sched, conn, steps, _st = run([a, b_], conn_kw={"stored": k[:5], "load_s": 0.03})
    # b's load was submitted in step 1 (t=0) and finished at 0.03, but steps last 0.1 s
    assert b_.t_load_submit == 0.0
    assert b_.t_load_reaped == pytest.approx(0.1)
    assert b_.t_scheduled == pytest.approx(0.1)     # the next step's start


def test_a_request_whose_hit_is_being_loaded_waits_for_that_load():
    """vLLM delays a request whose hit chunks another request is loading; it then finds them
    in the GPU prefix cache instead of loading them twice."""
    k = keys_for("shared", 10)
    r1 = request(0, 10 * B, keys=k)
    r2 = request(1, 10 * B, keys=k)
    sched, conn, steps, _st = run([r1, r2], conn_kw={"stored": k, "load_s": 0.2})
    assert len(conn.loads) == 1
    assert r2.lookup_retries >= 1
    assert r2.ext_hit_tokens == 0 and r2.local_hit_tokens == 10 * B - 16


def test_async_load_admission_reserves_in_flight_prefills():
    """An async-load admission must fit the free blocks minus what in-flight prefills still
    need: with 20 blocks, a 12-block prefill in flight (8 blocks to go) leaves room for a
    load of 12 only after it finishes."""
    cfg = ss.SchedulerConfig(num_gpu_blocks=20, max_num_batched_tokens=4 * B)
    k = keys_for("b", 12)
    a = request(0, 12 * B)
    b_ = request(1, 12 * B, keys=k, t=0.01)
    sched, conn, steps, _st = run([a, b_], cfg=cfg, conn_kw={"stored": k[:6], "load_s": 0.01})
    # a: 3 chunks of 4 blocks; b's load is not admitted while a still reserves blocks
    assert conn.loads[0][0] >= steps[2][0]


def test_stock_scheduler_deadlocks_where_the_certus_fix_does_not():
    """The vLLM 0.30 wedge (PR #600): the queue head is an async load that does not fit
    because finished loads behind it still count as reserved; they are never promoted.
    The certus fix schedules finished loads first."""
    def scenario(fix):
        cfg = ss.SchedulerConfig(num_gpu_blocks=30, certus_fix=fix)
        ka, kb, kh = keys_for("a", 12), keys_for("b", 12), keys_for("h", 20)
        stored = ka[:11] + kb[:11] + kh[:19]
        a = request(0, 12 * B, keys=ka)
        b_ = request(1, 12 * B, keys=kb)
        h = request(2, 20 * B, keys=kh, t=0.0005)
        clock = VirtualClock()
        conn = FakeConnector(clock, stored=stored, load_s=0.05)
        sched = ss.Scheduler(cfg, conn)
        for r in (a, b_):
            sched.add_request(r, 0.0)
        out = sched.schedule(0.0)                 # a and b start loading
        sched.finish_step(out, [], 0.0)
        sched.add_request(h, 0.001)
        # put h at the head of the queue, as an earlier-arrived request would be
        sched.skipped.appendleft(sched.waiting.popleft())
        clock.t = 0.06
        sched.finish_step(ss.StepOutput(), conn.reap(), 0.06)
        progressed = 0
        for i in range(5):
            out = sched.schedule(0.06 + i * 0.01)
            progressed += out.num_tokens
            sched.finish_step(out, conn.reap(), 0.06 + i * 0.01)
        return progressed
    assert scenario(False) == 0
    assert scenario(True) > 0


# ── decode, stores, preemption ──

def test_one_output_token_finishes_at_the_first_token_more_decode():
    r1 = request(0, 1000, out=1)
    _s, _c, steps1, _st = run([r1])
    r3 = request(0, 1000, out=3)
    _s, _c, steps3, _st = run([r3])
    assert r1.t_first == r1.t_done == pytest.approx(0.1)
    assert r3.t_first == pytest.approx(0.1)
    assert chunks_of(steps3, 0) == [(0, 1000), (1000, 1), (1001, 1)]
    assert r3.t_done == pytest.approx(0.3)


def test_new_blocks_are_stored_in_the_step_and_submitted_in_the_next():
    """Each step stores the full blocks it computes (prepare_store in the step, submit at the
    start of the next); blocks loaded from the tier are not stored again; a finished
    request's blocks are freed at once (its stores are fenced)."""
    k = keys_for("conv", 300)
    r = request(0, 300 * B, keys=k)               # 19,200 tokens: 3 chunks
    sched, conn, steps, _st = run([r], conn_kw={"stored": k[:100], "load_s": 0.01,
                                                 "store_s": 0.5})
    stores = [(t, len(keys)) for t, _r, keys in conn.store_jobs]
    # after the load: chunks of 8192 from token 6400: blocks 100..227, 228..299 (3616 + ...)
    assert sum(n for _t, n in stores) == 200
    assert [n for _t, n in stores] == [128, 72]
    calls = [c[0] for c in conn.calls]
    first_store = calls.index("prepare_store")
    assert "submit_store" not in calls[:first_store]
    assert r.t_done is not None
    assert sched.pool.num_free == sched.pool.num_blocks and not sched.pool.fences


def test_decode_blocks_are_stored_too():
    k = keys_for("d", 1)
    r = request(0, B, keys=k, out=B + 1)          # prompt 1 block, decode fills another
    sched, conn, _steps, _st = run([r])
    stored = [len(keys) for _t, _r, keys in conn.store_jobs]
    assert sum(stored) == 2


def test_a_running_request_that_needs_a_block_preempts_the_last_one():
    cfg = ss.SchedulerConfig(num_gpu_blocks=4)
    r0 = request(0, 2 * B - 1, out=10)            # each grows into a third block
    r1 = request(1, 2 * B - 1, out=10)
    sched, _c, steps, _st = run([r0, r1], cfg=cfg)
    assert sched.num_preemptions >= 1
    assert r0.t_done is not None and r1.t_done is not None


# ── load generation ──

def _convs(n_conv=3, turns=3, blocks_per_turn=2):
    out = []
    for c in range(n_conv):
        ts = []
        for t in range(turns):
            n = blocks_per_turn * (t + 1)
            ts.append(st.Turn(t=10.0 * t, num_prompt=n * B, num_output=5,
                              hash_ids=list(range(n)), api_time=1.0, think_time=2.0 + t))
        out.append(st.Conversation(cid=f"c{c}", turns=ts))
    return out


def test_keys_chain_within_a_conversation_and_differ_across():
    f = st.RequestFactory(b"salt")
    cv = _convs(2)
    a1 = f.make(cv[0], 0, 0.0).make_keys()
    a2 = f.make(cv[0], 1, 0.0).make_keys()
    b1 = f.make(cv[1], 0, 0.0).make_keys()
    assert a2[:len(a1)] == a1 and len(a2) == 4
    assert not set(a1) & set(b1)
    assert all(len(k) == 36 for k in a1)
    # a diverging hash id breaks the chain from there on
    d = st.block_keys(b"salt", "c0", [0, 9], 2)
    assert d[0] == a1[0] and d[1] != a1[1]


def test_closed_loop_keeps_n_streams_each_sending_its_turns_in_order():
    clock = VirtualClock()
    convs = _convs(n_conv=5, turns=3)
    f = st.RequestFactory(b"s")
    wl = st.ClosedLoop(convs, f, streams=2, wrap=False)
    conn = FakeConnector(clock)
    sched = ss.Scheduler(ss.SchedulerConfig(), conn)
    inflight = []

    def on_step(out, done, t0, t1):
        live = [r for r in f.made if r.t_done is None or r.t_done > t1]
        inflight.append(len([r for r in live if r.t_arrival <= t0]))

    ss.run_engine(sched, wl, ss.StepModel(fixed_s=0.1), clock, t_end_arrivals=1e9,
                  idle_s=1e-3, on_step=on_step)
    assert max(inflight) <= 2
    assert len(f.made) == 15 and all(r.t_done is not None for r in f.made)
    by_conv = {}
    for r in f.made:
        by_conv.setdefault(r.conv, []).append(r)
    for rs in by_conv.values():
        assert [r.turn for r in rs] == [0, 1, 2]
        for a, b_ in zip(rs, rs[1:]):
            assert b_.t_arrival >= a.t_done and b_.stream == a.stream
    # later turns hit their earlier turns' blocks in the GPU prefix cache
    assert sum(r.local_hit_tokens for r in f.made) > 0


@pytest.mark.parametrize("gap,want", [("none", 0.0), ("think", 3.0), ("idle", 9.0)])
def test_closed_loop_gaps(gap, want):
    f = st.RequestFactory(b"s")
    wl = st.ClosedLoop(_convs(1), f, streams=1, gap=gap, wrap=False)
    r0 = wl.start(0.0)[0]
    r0.t_done = 5.0
    r1 = wl.finished([r0], 5.0)[0]
    assert r1.t_arrival == pytest.approx(5.0 + want)
    capped = st.ClosedLoop(_convs(1), f, streams=1, gap=gap, gap_cap_s=1.0, wrap=False)
    r0 = capped.start(0.0)[0]
    assert capped.finished([r0], 5.0)[0].t_arrival == pytest.approx(5.0 + min(want, 1.0))


def test_open_loop_and_trace_times_arrivals():
    f = st.RequestFactory(b"s")
    reqs = st.OpenLoop(_convs(4), f, rate=10.0, seed=1, sessions=2, t_end=100.0).start(0.0)
    assert 900 <= len(reqs) <= 1100
    assert all(a.t_arrival <= b_.t_arrival for a, b_ in zip(reqs, reqs[1:]))
    tt = st.TraceTimes(_convs(2), f, speed=2.0).start(100.0)
    assert sorted(r.t_arrival for r in tt) == [100.0, 100.0, 105.0, 105.0, 110.0, 110.0]


def test_pre_engine_delay_and_output_tokens():
    f = st.RequestFactory(b"s", output_tokens="trace", pre_engine_s=0.5)
    r = f.make(_convs(1)[0], 0, 1.0)
    assert r.t_ready == 1.5 and r.max_tokens == 5
    assert st.RequestFactory(b"s", output_tokens="3").make(_convs(1)[0], 0, 0.0).max_tokens == 3


def test_trace_loaders(tmp_path):
    nested = tmp_path / "n.jsonl"
    nested.write_text(json.dumps({"id": "A", "block_size": 64, "requests": [
        {"t": 0.0, "in": 128, "out": 3, "hash_ids": [1, 2], "api_time": 1.0, "type": "s"},
        {"t": 5.0, "type": "subagent", "requests": [
            {"t": 6.0, "in": 64, "out": 1, "hash_ids": [7], "api_time": 0.5, "type": "s"}]},
        {"t": 9.0, "in": 300000, "out": 1, "hash_ids": [1], "api_time": 1.0, "type": "s"},
    ]}) + "\n")
    c = st.load_trace(str(nested), max_context=262144)
    assert len(c) == 1 and [t.num_prompt for t in c[0].turns] == [128, 64]
    c = st.load_trace(str(nested), include_subagents=False)
    assert [t.num_prompt for t in c[0].turns] == [128, 300000]
    flat = tmp_path / "f.jsonl"
    flat.write_text("\n".join(json.dumps(d) for d in [
        {"timestamp": 0, "input_length": 128, "output_length": 2, "hash_ids": [1, 2], "session_id": "x"},
        {"timestamp": 1000, "input_length": 64, "output_length": 2, "hash_ids": [5]},
        {"timestamp": 2000, "input_length": 192, "output_length": 2, "hash_ids": [1, 2, 3], "session_id": "x"},
    ]) + "\n")
    c = st.load_trace(str(flat))
    assert [len(x.turns) for x in c] == [2, 1] and c[0].turns[1].t == 2.0


# ── the benchmark's wiring (real step loop, fake manager and worker, real time) ──

import bench_connector_lifecycle as b  # noqa: E402
import serving_calibrate as cal  # noqa: E402
from test_scheduler_step_calls import _Manager, _Rec, _Worker  # noqa: E402


def _trace(tmp_path, convs=3, turns=3, blocks=4):
    p = tmp_path / "trace.jsonl"
    with open(p, "w") as f:
        for c in range(convs):
            reqs = [{"t": 2.0 * t, "in": blocks * (t + 1) * B, "out": 2,
                     "hash_ids": list(range(blocks * (t + 1))), "api_time": 0.5, "type": "s"}
                    for t in range(turns)]
            f.write(json.dumps({"id": f"conv{c}", "block_size": 64, "requests": reqs}) + "\n")
    return str(p)


def _resolve(argv, mode="serving"):
    parser = b.build_parser()
    return b.resolve_args(parser, ["--mode", mode] + argv, mode=mode)


def _bench(tmp_path, extra=(), duration="0.6"):
    args = _resolve(["--trace", _trace(tmp_path), "--min-duration", duration, "--streams", "2",
                     "--replay", "simple",
                     "--block-bytes", "4096", "--pieces-per-block", "1",
                     "--step-fixed-ms", "20", "--step-us-per-token", "0",
                     "--step-ns-per-token-ctx", "0", "--pre-engine-ms", "5", *extra])
    rec = _Rec()
    m, w = _Manager(rec), _Worker(rec, polls=1)
    rows = b.bench_serving(m, w, m._ring, args.block_bytes, args=args, world_size=1)
    return args, rows, rec


def test_bench_serving_drives_the_connector_and_reports(tmp_path):
    args, (req, jobs), rec = _bench(tmp_path)
    c = req.counts
    kinds = [x[0] for x in rec.calls]
    assert {"lookup", "touch", "prepare_store", "submit_store", "get_finished",
            "complete_store"} <= set(kinds)
    assert c["requests"] >= 5 and c["requests_measured"] >= 5
    # each request: 5 ms before the engine, then at least one 20 ms step
    assert c["pre_engine_mean_ms"] >= 5.0 and c["ttft_p50_ms"] >= 25.0
    assert c["ttft_p50_ms"] <= c["ttft_p90_ms"] <= c["ttft_p99_ms"]
    assert 0 < c["computed_pct"] <= 100 and c["local_hit_pct"] > 0   # later turns hit turn 1
    assert c["steps"] >= c["busy_steps"] > 0 and c["step_gpu_mean_ms"] == pytest.approx(20.0)
    assert jobs.counts["store_jobs"] >= 1
    # every stored key was removed from the server at the end
    assert kinds[-1] == "remove" or "remove" in kinds


def test_bench_serving_loads_from_the_tier_when_the_gpu_cache_is_small(tmp_path):
    """A GPU pool too small to keep a conversation between its turns: later turns load
    their earlier turns' blocks from the tier (one load per request)."""
    args, (req, jobs), rec = _bench(tmp_path, ["--gpu-kv-tokens", str(16 * B),
                                               "--streams", "3"], duration="1.0")
    kinds = [x[0] for x in rec.calls]
    assert "submit_load" in kinds and "complete_load" in kinds
    assert req.counts["ext_hit_pct"] > 0 and jobs.counts["load_jobs"] >= 1


def test_serving_output_round_trips_through_the_comparison(tmp_path):
    args, rows, _rec = _bench(tmp_path)
    data = b._results_to_structured(rows, b.run_params(args, [0]))
    out = tmp_path / "bench.yaml"
    b.write_output(str(out), data)
    counts = cal._read_yaml_counts(str(out))
    assert counts["ttft_p50_ms"] == rows[0].counts["ttft_p50_ms"]
    assert counts["requests_per_s"] == rows[0].counts["requests_per_s"]


def test_counts_are_exported_only_for_serving_rows(tmp_path):
    plain = b.BenchResult(label="Load", total_blocks=1, total_bytes=1, wall_seconds=1.0, phases={})
    plain.counts["x"] = 1
    _args, (req, _jobs), _rec = _bench(tmp_path, duration="0.3")
    data = b._results_to_structured([plain, req], {"mode": "serving"})
    assert "counts" not in data["results"][0]
    assert data["results"][1]["counts"]["requests"] >= 1
    out = tmp_path / "r.csv"
    b.write_output(str(out), data)
    header = out.read_text().splitlines()[0].split(",")
    assert "count_ttft_p50_ms" in header and "counts" not in header


def test_serving_phase_percentiles_match_the_counts(tmp_path):
    t = b.NearestRankTiming("ttft", [x / 1e3 for x in range(1, 101)])
    assert round(t.p50_us) == 50_000 and round(t.p99_us) == 99_000
    _args, (req, _jobs), _rec = _bench(tmp_path, duration="0.4")
    assert round(req.phases["ttft"].p99_us / 1e3, 1) == req.counts["ttft_p99_ms"]


def test_percentiles_are_nearest_rank():
    ten = list(range(1, 11))
    assert b._pct(ten, 0.5) == 5
    assert b._pct(ten, 0.9) == 9
    assert b._pct(ten, 0.99) == 10
    assert b._pct(list(range(1, 101)), 0.99) == 99
    assert b._pct([7.0], 0.5) == 7.0 and b._pct([], 0.9) == 0.0
    assert cal.pct(list(range(1, 101)), 0.99) == 99


def test_statistics_cohorts():
    """Rates count what happened in the window; latencies follow the requests that arrived
    in it to completion, even past the window's end."""
    def r(rid, t_arr, t_first, prompt=640, ext=0, local=0, load=None):
        q = ss.Request(rid=rid, keys=[], num_prompt=prompt, max_tokens=1, t_arrival=t_arr)
        q.t_queued, q.t_first, q.t_done = t_arr + 0.1, t_first, t_first
        q.t_scheduled = None if t_first is None else t_first - 0.2
        q.ext_hit_tokens, q.local_hit_tokens = ext, local
        if load:
            q.t_load_submit, q.t_load_reaped, q.load_transfer_s = load
        return q
    reqs = [r(0, 0.5, 1.5),                    # arrived before the window: rate only
            r(1, 1.0, 2.0, ext=320, load=(1.1, 1.6, 0.4)),
            r(2, 2.5, 4.0, local=64),          # first token after the window: latency only
            r(3, 3.5, None)]                   # never finished: neither
    # (t_start, wall, gpu, tokens, KV usage): a busy step across the window's start (half
    # in), an idle one, a busy one across its end (a quarter in)
    steps = [(0.9, 0.2, 0.2, 100, 0.5), (1.5, 1.0, 0.0, 0, 1.0), (2.9, 0.4, 0.4, 10, 0.0)]
    reaped = [(1.6, "load", 5), (2.9, "store", 2), (3.5, "load", 9)]
    c, ph = b.serving_stats(reqs, steps, reaped, t_measure=1.0, t_end=3.0, block_bytes=1e9)
    assert c["requests"] == 2 and c["requests_per_s"] == 1.0          # rids 0 and 1
    assert c["requests_measured"] == 2                                # rids 1 and 2
    assert sorted(ph["ttft"]) == pytest.approx([1.0, 1.5])
    assert c["ext_hit_pct"] == 25.0 and c["local_hit_pct"] == 5.0 and c["computed_pct"] == 70.0
    assert ph["load"] == pytest.approx([0.5]) and ph["load_reap_lag"] == pytest.approx([0.1])
    assert c["load_gbs"] == pytest.approx(2.5) and c["store_gbs"] == pytest.approx(1.0)
    # usage holds from a step's start to the next one's: 0.5 over 1.0-1.5, 1.0 over 1.5-2.9,
    # 0.0 over 2.9-3.0
    assert c["kv_usage_mean"] == pytest.approx((0.5 * 0.5 + 1.4 * 1.0) / 2.0)
    assert c["gpu_busy"] == pytest.approx((0.1 + 0.1) / 2.0)          # clipped GPU time
    assert c["steps"] == 2 and c["busy_steps"] == 1                   # started in the window


@pytest.mark.parametrize("flag", ["--min-duration=0", "--min-duration=nan", "--streams=0",
                                  "--output-tokens=0", "--output-tokens=x", "--arrival-rate=-1",
                                  "--serve-warmup-s=-1", "--pre-engine-ms=nan", "--verify",
                                  "--gpu-kv-tokens=10", "--trace-speed=0", "--step-fixed-ms=-1"])
def test_bad_serving_flags_are_refused(flag, tmp_path):
    with pytest.raises(SystemExit):
        _resolve(["--trace", _trace(tmp_path), flag])


def test_serving_needs_a_trace_and_takes_the_run_model_defaults(tmp_path):
    with pytest.raises(SystemExit):
        _resolve([])
    a = _resolve(["--trace", _trace(tmp_path)])
    assert a.block_bytes == 57344 * 64 and a.pieces_per_block == 28
    assert a.step_fixed_ms == b.SERVING_STEP_FIXED_MS and a.pre_engine_ms == b.SERVING_PRE_ENGINE_MS
    assert b.gpu_blocks(a) == 359952 // 64
    assert b.gpu_blocks(_resolve(["--trace", _trace(tmp_path), "--gpu-kv-alias-blocks", "100"])) == 100
    p = b.run_params(a, [0])
    assert p["streams"] == 4 and p["gpu_kv_tokens"] == 359952 and p["output_tokens"] == "1"
    for old in ("--compute-ms", "--serve-sessions", "--request-blocks", "--serve-store-blocks"):
        with pytest.raises(SystemExit):
            _resolve(["--trace", _trace(tmp_path), old, "1"])


def test_run_params_record_contention_pacing():
    c = _resolve(["--store-interval-ms", "13"], mode="contention")
    assert b.run_params(c, [0])["store_interval_ms"] == 13


@pytest.mark.parametrize("flag", ["--store-interval-ms=-1", "--store-interval-ms=nan"])
def test_bad_store_interval_is_refused(flag):
    with pytest.raises(SystemExit):
        _resolve([flag], mode="contention")


def test_requests_per_s_counts_completions_not_first_tokens():
    """With decode, a request whose first token is in the window but whose last is not does
    not count as completed in it (aiperf's request throughput counts completions)."""
    def r(rid, first, done):
        q = ss.Request(rid=rid, keys=[], num_prompt=64, max_tokens=5, t_arrival=1.0)
        q.t_queued, q.t_scheduled, q.t_first, q.t_done = 1.0, 1.0, first, done
        return q
    c, _ph = b.serving_stats([r(0, 1.5, 2.0), r(1, 1.5, 4.0)], [], [], t_measure=1.0,
                             t_end=3.0, block_bytes=1)
    assert c["requests"] == 1 and c["requests_measured"] == 2


def test_engine_counts_idle_steps_and_samples_usage_during_the_step():
    """Steps that only poll loads are steps too; KV usage is what the step's forward holds
    (sampled after scheduling, before the step's requests finish and free)."""
    k = keys_for("c", 4)
    _s, _c, _steps, est = run([request(0, 4 * B, keys=k)],
                              conn_kw={"stored": k[:3], "load_s": 0.05},
                              cfg=ss.SchedulerConfig(num_gpu_blocks=4))
    idle = [x for x in est.step_samples if x[3] == 0]
    busy = [x for x in est.step_samples if x[3] > 0]
    assert len(idle) >= 10 and len(busy) == 1
    assert busy[0][4] == 1.0          # all 4 blocks held while it computes


def test_store_allocation_failure_is_retried():
    """prepare_store None (the tier could not allocate): vLLM does not advance past those
    blocks; the next step offers them again."""
    r = request(0, 12000)              # two chunks
    _s, conn, _steps, _st = run([r], conn_kw={"store_fail": 1})
    stored = sum(len(keys) for _t, _r, keys in conn.store_jobs)
    assert stored == 12000 // B        # every full block got stored in the end
    assert conn.calls.index(("prepare_store_failed", 0, 128)) < \
        [i for i, c in enumerate(conn.calls) if c[0] == "prepare_store"][0]


def test_reallocating_a_block_a_store_still_reads_flushes_that_store():
    """A finished request's blocks are free at once, but a store job still reading one of them
    is fenced: when the block is allocated again, the step first waits for that store."""
    cfg = ss.SchedulerConfig(num_gpu_blocks=8)
    r0 = request(0, 8 * B)
    r1 = request(1, 8 * B)
    sched, conn, steps, est = run([r0, r1], cfg=cfg, conn_kw={"store_s": 0.5})
    assert est.flushes == 1 and conn.flushed[0][1] == 1
    # r1 started right after r0 (no wait for the store to finish on its own) but its step
    # waited for the 0.5 s store before computing
    assert chunks_of(steps, 1) == [(0, 8 * B)]
    assert r1.t_first == pytest.approx(r1.t_scheduled + 0.5 + 0.1, abs=1e-6)
    assert not sched.pool.fences


def test_preemption_flushes_the_victims_stores():
    cfg = ss.SchedulerConfig(num_gpu_blocks=4)
    r0 = request(0, 2 * B - 1, out=10)
    r1 = request(1, 2 * B - 1, out=10)
    sched, conn, _steps, est = run([r0, r1], cfg=cfg, conn_kw={"store_s": 0.2})
    assert sched.num_preemptions >= 1 and est.flushes >= 1
    assert r0.t_done is not None and r1.t_done is not None


def test_nested_traces_must_have_64_token_blocks(tmp_path):
    p = tmp_path / "t.jsonl"
    p.write_text(json.dumps({"id": "A", "block_size": 16, "requests": [
        {"t": 0.0, "in": 64, "out": 1, "hash_ids": [1, 2, 3, 4], "type": "s"}]}) + "\n")
    with pytest.raises(ValueError):
        st.load_trace(str(p))


def test_calibration_fit_is_exact_nonnegative_least_squares():
    """The NNLS fit is the best non-negative fit (here the true model has no per-token term,
    and an unconstrained fit of noisy data would make one negative)."""
    import random
    rng = random.Random(3)
    S = []
    for _ in range(60):
        P = rng.randint(1000, 200000)
        C = rng.randint(1, min(P, 30000))
        T = 0.08 * -(-C // 8192) + 2.7e-9 * (P * P - (P - C) ** 2) / 2 + rng.gauss(0, 0.002)
        S.append({"P": P, "C": C, "T": T, "gap_prev": 1e9})
    X = [cal.features(s) for s in S]
    y = [s["T"] for s in S]
    coef = cal.nnls(X, y)
    assert min(coef) >= 0
    assert coef[0] == pytest.approx(0.08, rel=0.1) and coef[2] == pytest.approx(2.7e-9, rel=0.05)
    # no non-negative coefficient vector on a grid around it does better
    best = cal._sse(coef, X, y)
    for da in (-0.01, 0.01):
        for db in (0.0, 1e-7):
            for dc in (-1e-11, 1e-11):
                alt = [max(0.0, coef[0] + da), max(0.0, coef[1] + db), max(0.0, coef[2] + dc)]
                assert cal._sse(alt, X, y) >= best - 1e-12
    coef2, kept, iso = cal.fit(S)
    assert len(kept) == len(iso) == 60 and coef2 == pytest.approx(coef, rel=1e-6, abs=1e-12)


# ── aiperf replay ──

def _aiperf_trace(tmp_path, n_sessions=1):
    def q(t, ids, api=1.0, inn=None, model="m"):
        return {"t": t, "in": inn or 64 * len(ids), "out": 9, "hash_ids": ids, "api_time": api,
                "type": "s", "model": model}
    lines = []
    for s_ in range(n_sessions):
        reqs = [q(0.0, [1, 2]),                       # main 0
                q(5.0, [1, 2, 3, 4]),                 # main 1: continues (prefix >= half)
                q(6.0, [77]),                         # aux: shares nothing
                {"t": 7.0, "type": "subagent", "agent_id": "g", "requests": [
                    q(7.0, [9]), q(8.5, [9, 10])]},   # sa chain: 2 turns
                q(20.0, [1, 2, 3, 4, 5, 6]),          # main 2: after the group (joins it)
                q(30.0, [1, 2, 3, 4, 5, 6, 7], inn=300000),   # over the cut: stops here
                q(40.0, [1, 2, 3, 4, 5, 6, 7, 8])]
        lines.append(json.dumps({"id": f"s{s_}", "block_size": 64, "requests": reqs}))
    p = tmp_path / "aiperf.jsonl"
    p.write_text("\n".join(lines) + "\n")
    return str(p)


def _complete(wl, reqs, t):
    for r in reqs:
        r.t_first = r.t_done = t
    out = wl.first_tokens(reqs, t)
    return out + wl.finished(reqs, t)


def test_aiperf_sessions_are_cut_and_split_into_chains(tmp_path):
    sess = st.load_aiperf_sessions(_aiperf_trace(tmp_path))
    assert len(sess) == 1
    s0 = sess[0]
    assert [r.num_prompt for r in s0.top] == [128, 256, 64, 384]      # cut before 300000
    assert len(s0.groups) == 1 and len(s0.groups[0][1]) == 2
    chains, ov = st.decompose_chains(s0.top)
    assert chains == [[0, 1, 3], [2]] and ov == [None, None]
    # a request overlapping its chain's last request in time starts an overlap chain
    class R:
        def __init__(self, t, ids, api=10.0):
            self.t, self.hash_ids, self.api_time, self.model = t, ids, api, "m"
    chains, ov = st.decompose_chains([R(0, [1, 2]), R(1, [1, 2, 3])])
    assert chains == [[0], [1]] and ov == [None, 0]


def test_aiperf_replay_readiness_and_dispatch(tmp_path):
    """One slot: within a chain the recorded idle gap (t_k - t_(k-1) - api_(k-1)) after the
    predecessor ends; child chains (aux, the subagent group) when their parent's request
    before them ends, children before main turns; the main turn after the group waits for
    the group and then goes without delay."""
    wl = st.AiperfReplay(st.load_aiperf_sessions(_aiperf_trace(tmp_path)), st.RequestFactory(b"x"), 1)
    sent = wl.start(0.0)
    assert [(r.num_prompt, r.t_arrival) for r in sent] == [(128, 0.0)]
    sent = _complete(wl, sent, 1.0)
    # main 1: ready 1 + (5 - 0 - 1) = 5; the slot waits for it (no other session)
    assert [(r.num_prompt, r.t_arrival) for r in sent] == [(256, 5.0)]
    sent = _complete(wl, sent, 6.0)
    # aux and the group's first turn are ready at 6 (children: no delay); main 2 must wait
    assert [(r.num_prompt, r.stream) for r in sent] == [(64, 1)]
    sent = _complete(wl, sent, 7.0)
    assert [(r.num_prompt, r.t_arrival) for r in sent] == [(64, 7.0)]    # group turn 0
    sent = _complete(wl, sent, 8.0)
    # group turn 1: 8 + (8.5 - 7 - 1) = 8.5
    assert [(r.num_prompt, r.t_arrival) for r in sent] == [(128, 8.5)]
    sent = _complete(wl, sent, 9.0)
    # main 2 joins the group: ready when it ended, no recorded gap (20 - 5 - 1 = 14 s ignored)
    assert [(r.num_prompt, r.t_arrival, r.stream) for r in sent] == [(384, 9.0, 0)]
    assert _complete(wl, sent, 10.0) == []
    assert wl.exhausted(10.0)


def test_aiperf_replay_starts_a_session_only_when_nothing_is_ready(tmp_path):
    wl = st.AiperfReplay(st.load_aiperf_sessions(_aiperf_trace(tmp_path, n_sessions=3)),
                         st.RequestFactory(b"x"), 2)
    sent = wl.start(0.0)
    assert [r.conv for r in sent] == [0, 1] and wl.started == 2
    # session 0's main 0 ends at 1: its next turn is ready only at 5, so session 2 starts
    sent = _complete(wl, sent[:1], 1.0)
    assert [r.conv for r in sent] == [2] and wl.started == 3


def test_aiperf_replay_through_the_engine_keeps_the_slots(tmp_path):
    """Run on the engine: never more than N requests sent and not yet at their first token;
    every request of the session is sent once."""
    clock = VirtualClock()
    f = st.RequestFactory(b"x", output_tokens="1")
    wl = st.AiperfReplay(st.load_aiperf_sessions(_aiperf_trace(tmp_path, n_sessions=4)), f, 2)
    sched = ss.Scheduler(ss.SchedulerConfig(), FakeConnector(clock))
    peak = []

    def on_step(out, done, t0, t1):
        peak.append(sum(1 for r in f.made if r.t_arrival <= t0 and (r.t_first is None or r.t_first > t0)))

    ss.run_engine(sched, wl, ss.StepModel(fixed_s=0.1), clock, t_end_arrivals=1e9, on_step=on_step)
    assert max(peak) <= 2
    assert len(f.made) == 4 * 6 and all(r.t_done is not None for r in f.made)


# ── review 2 ──

def test_a_store_that_fails_in_the_last_step_is_retried_once_after_the_finish():
    """vLLM walks finished requests once more in the next step's store jobs."""
    r = request(0, 2 * B)
    _s, conn, _steps, _st = run([r], conn_kw={"store_fail": 1})
    assert ("prepare_store_failed", 0, 2) in conn.calls
    assert sum(len(k) for _t, _r, k in conn.store_jobs) == 2
    r2 = request(0, 2 * B)
    _s, conn, _steps, _st = run([r2], conn_kw={"store_fail": 2})   # fails again: dropped
    assert sum(len(k) for _t, _r, k in conn.store_jobs) == 0


def test_a_flush_submits_only_the_flushed_stores():
    """A flush submits the named jobs early; the step's other stores go after the step."""
    cfg = ss.SchedulerConfig(num_gpu_blocks=8)
    r0, r1 = request(0, 8 * B), request(1, 8 * B)
    _s, conn, _steps, est = run([r0, r1], cfg=cfg, conn_kw={"store_s": 0.5})
    i = conn.calls.index(("flush", 1))
    # r1's own store (prepared in the flush step) is submitted after the flush, not in it
    assert ("submit_store", 0, 8) in conn.calls[:i + 1]
    later = [c for c in conn.calls[i + 1:] if c[0] == "submit_store"]
    assert ("submit_store", 1, 8) in later


def test_fences_cover_only_the_blocks_a_store_reads():
    """Blocks the tier already holds are not read by the store job: reusing them waits for
    nothing."""
    cfg = ss.SchedulerConfig(num_gpu_blocks=8)
    k = keys_for("c", 8)
    r0 = request(0, 8 * B, keys=k)
    r1 = request(1, 8 * B)
    # the tier holds r0's first 7 blocks: r0 loads them, computes and stores only block 7
    _s, conn, steps, est = run([r0, r1], cfg=cfg, conn_kw={"stored": k[:7], "store_s": 0.5,
                                                            "load_s": 0.01})
    assert [len(x) for _t, _r, x in conn.store_jobs][0] == 1
    # r1 reuses all 8 blocks; only the one block the store reads is fenced: one flush
    assert est.flushes == 1


def test_requests_left_at_the_grace_deadline_are_cancelled():
    clock = VirtualClock()
    conn = FakeConnector(clock)
    sched = ss.Scheduler(ss.SchedulerConfig(max_num_batched_tokens=64), conn)
    reqs = [request(i, 64 * 64) for i in range(3)]      # 64 steps each of 0.1 s
    st_ = ss.run_engine(sched, ListWorkload(reqs), ss.StepModel(fixed_s=0.1), clock,
                        t_end_arrivals=1.0, t_cancel=8.0)
    assert reqs[0].t_first is not None and reqs[1].t_first is None
    assert sched.cancelled == 2 and clock.t < 9.0
    c, _ph = b.serving_stats(reqs, st_.step_samples, [], t_measure=0.0, t_end=1.0, block_bytes=1)
    assert c["requests_measured"] == 1


def test_duplicate_blocks_stay_cached():
    """Two requests compute the same block at once: vLLM caches both; when one is evicted
    the other still hits."""
    pool = ss.BlockPool(4)
    a, bb = pool.allocate(2)
    pool.cache(a, b"k")
    pool.cache(bb, b"k")
    pool.release([a, bb])                # free queue: 2, 3, bb, a (a request's tail first)
    assert pool.prefix_hit([b"k"], 1) == [a]
    pool.allocate(3)                     # takes 2, 3 and bb: one copy evicted
    assert pool.prefix_hit([b"k"], 1) == [a] and pool.evictions == 1


def test_step_model_can_include_the_host_work():
    """--step-model-includes-host: the step lasts the model's time, host work inside it."""
    class SlowConn(FakeConnector):
        def lookup(self, lookup_keys, touch_keys):
            self.clock.t += 0.03
            return super().lookup(lookup_keys, touch_keys)
    for inc, want in ((False, 0.13), (True, 0.1)):
        clock = VirtualClock()
        sched = ss.Scheduler(ss.SchedulerConfig(), SlowConn(clock))
        r = request(0, 100)
        ss.run_engine(sched, ListWorkload([r]), ss.StepModel(fixed_s=0.1), clock,
                      t_end_arrivals=1.0, host_in_model=inc)
        assert r.t_first == pytest.approx(want)


def test_the_grace_deadline_is_a_hard_cutoff():
    """A step that ends after the deadline does not complete its requests for the
    measurement, and requests sent but not yet seen by the engine count as cancelled."""
    clock = VirtualClock()
    sched = ss.Scheduler(ss.SchedulerConfig(), FakeConnector(clock))
    r = request(0, 100)
    est = ss.run_engine(sched, ListWorkload([r]), ss.StepModel(fixed_s=2.0), clock,
                        t_end_arrivals=0.5, t_cancel=1.0)
    c, _ph = b.serving_stats([r], est.step_samples, [], t_measure=0.0, t_end=0.5,
                             block_bytes=1, t_cancel=1.0)
    assert r.t_done is None and r.status == ss.CANCELLED and sched.cancelled == 1
    assert clock.t == pytest.approx(1.0, abs=0.01) and c["requests_measured"] == 0
    clock = VirtualClock()
    sched = ss.Scheduler(ss.SchedulerConfig(), FakeConnector(clock))
    late = request(1, 100)
    late.t_ready = 5.0                     # sent at 0, reaches the engine after the deadline
    ss.run_engine(sched, ListWorkload([late]), ss.StepModel(fixed_s=0.1), clock,
                  t_end_arrivals=1.0, t_cancel=2.0)
    assert sched.cancelled == 1 and clock.t < 3.0 and late.t_first is None


def test_a_request_cancelled_after_its_first_token_is_not_measured():
    clock = VirtualClock()
    sched = ss.Scheduler(ss.SchedulerConfig(), FakeConnector(clock))
    r = request(0, 100, out=50)
    est = ss.run_engine(sched, ListWorkload([r]), ss.StepModel(fixed_s=0.1), clock,
                        t_end_arrivals=1.0, t_cancel=1.0)
    assert r.t_first is not None and r.t_done is None
    c, _ph = b.serving_stats([r], est.step_samples, [], t_measure=0.0, t_end=1.0,
                             block_bytes=1, t_cancel=1.0)
    assert c["requests_measured"] == 0


def test_gpu_time_is_recorded_from_its_start_even_after_an_oversleep():
    class Oversleep(VirtualClock):
        def sleep_until(self, t):
            self.t = max(self.t, t + 0.5)
    clock = Oversleep()
    sched = ss.Scheduler(ss.SchedulerConfig(), FakeConnector(clock))
    est = ss.run_engine(sched, ListWorkload([request(0, 100)]), ss.StepModel(fixed_s=1.0), clock,
                        t_end_arrivals=1.0)
    busy = [x for x in est.step_samples if x[3] > 0][0]
    assert busy[5] == 0.0 and busy[2] == pytest.approx(1.0) and busy[1] == pytest.approx(1.5)
