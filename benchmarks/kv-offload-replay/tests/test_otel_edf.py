"""Host-side tests for the EDF scheduler (otel_edf + run_otel_async ADMIT_ORDER=edf).

No vLLM or GPU: run_otel is driven with a fake engine whose generate() sleeps
in proportion to max_tokens. Run with:

    python3 -m pytest benchmarks/kv-offload-replay/tests/test_otel_edf.py
    python3 benchmarks/kv-offload-replay/tests/test_otel_edf.py   # no pytest
"""

import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import otel_edf  # noqa: E402
import run_otel_async  # noqa: E402

TICK = 0.002  # fake seconds of generation per max_token


class _Out:
    def __init__(self, n, finished):
        self.finished = finished
        self.outputs = [type("O", (), {"text": "r" * n, "token_ids": [0] * n})()]


class FakeEngine:
    def __init__(self):
        self.running = 0
        self.max_running = 0
        self.dispatch_order = []  # request ids in dispatch order

    async def generate(self, prompt, sp, rid):
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        self.dispatch_order.append(rid)
        await asyncio.sleep(sp.max_tokens * TICK)
        # Like vLLM, the request is finished in the engine once its final
        # output is produced (the caller breaks out without closing us).
        self.running -= 1
        yield _Out(sp.max_tokens, True)


class SP:
    def __init__(self):
        self.max_tokens = 1
        self.extra_args = None

    def clone(self):
        c = SP()
        c.max_tokens = self.max_tokens
        return c


def _run(convs, n_slots, releases, deadlines, duration_s=None, max_gap_s=None,
         time_scale=1.0):
    eng = FakeEngine()
    res = asyncio.run(run_otel_async.run_otel(
        eng, convs, SP(), prompt_budget=10**9, context_cap=None,
        n_tokens=len, time_scale=time_scale, active_sessions=n_slots,
        admit_order="edf", max_gap_s=max_gap_s,
        edf={"releases": releases, "deadlines": deadlines,
             "duration_s": duration_s}))
    return eng, res


def test_release_schedule_is_seeded_and_bounded():
    a = otel_edf.make_release_schedule(50, 2.0, seed=3, horizon_s=5.0)
    b = otel_edf.make_release_schedule(50, 2.0, seed=3, horizon_s=5.0)
    assert a == b
    assert a == sorted(a) and all(t <= 5.0 for t, _ in a)
    assert len({i for _, i in a}) == len(a)
    assert otel_edf.make_release_schedule(50, 2.0, seed=4) != \
        otel_edf.make_release_schedule(50, 2.0, seed=3)


def test_deadline_caps_and_scales_gaps_but_not_service():
    conv = [("a", 1, 0.0), ("b", 1, 1000.0)]
    assert otel_edf.conv_deadline(0.0, conv, [2.0, 2.0], slack=1.0,
                                  time_scale=0.5, max_gap_s=100) == 4.0 + 50.0
    assert otel_edf.conv_deadline(0.0, conv, [2.0, 2.0], slack=1.0,
                                  time_scale=0.0, max_gap_s=100) == 4.0


def test_slots_bound_concurrency_and_follow_deadline_order():
    # 6 one-turn conversations all released at t=0, one slot. Dispatch order
    # must be ascending deadline, not index order.
    convs = [[("x", 10, 0.0)] for _ in range(6)]
    deadlines = {0: 60, 1: 10, 2: 50, 3: 20, 4: 40, 5: 30}
    releases = [(0.0, i) for i in range(6)]
    eng, res = _run(convs, 1, releases, deadlines)
    assert eng.max_running == 1
    first = eng.dispatch_order[0]  # first acquire is granted immediately
    rest = [int(r.split(":")[0]) for r in eng.dispatch_order[1:]]
    assert rest == sorted(rest, key=lambda c: deadlines[c])
    assert first.startswith("0:")
    assert all(m["finished"] is not None for m in res["edf"]["convs"])


def test_think_time_releases_the_slot():
    # Two convs, one slot: conv 0 thinks for a long gap between its turns, so
    # conv 1 must run while conv 0 sleeps (slot released at each turn).
    convs = [[("a", 5, 0.0), ("b", 5, 0.2)], [("c", 5, 0.0), ("d", 5, 0.0)]]
    eng, res = _run(convs, 1, [(0.0, 0), (0.0, 1)], {0: 1, 1: 2})
    order = eng.dispatch_order
    assert order.index("1:0") < order.index("0:1")
    assert eng.max_running == 1


def test_duration_stops_run_promptly():
    # Long think times; the duration cap must end the run long before the
    # recorded schedule would.
    convs = [[("a", 5, 0.0), ("b", 5, 30.0), ("c", 5, 30.0)] for _ in range(4)]
    rel = [(0.0, i) for i in range(4)]
    t0 = time.perf_counter()
    eng, res = _run(convs, 2, rel, {i: 100 + i for i in range(4)},
                    duration_s=0.3)
    assert time.perf_counter() - t0 < 2.0
    e = res["edf"]
    assert e["stopped_by_duration"]
    assert all(m["finished"] is None for m in e["convs"])
    assert len(e["turns"]) == 4  # every first turn ran, nothing after


def test_max_gap_caps_sleep():
    convs = [[("a", 1, 0.0), ("b", 1, 100.0)]]
    t0 = time.perf_counter()
    _run(convs, 1, [(0.0, 0)], {0: 1}, max_gap_s=0.05)
    assert time.perf_counter() - t0 < 1.0


def test_summarize_miss_accounting():
    convs = [
        {"c": 0, "release": 0, "deadline": 10, "n_turns": 1, "turns_done": 1, "finished": 5},
        {"c": 1, "release": 0, "deadline": 10, "n_turns": 1, "turns_done": 1, "finished": 15},
        {"c": 2, "release": 0, "deadline": 20, "n_turns": 2, "turns_done": 1, "finished": None},
        {"c": 3, "release": 0, "deadline": 99, "n_turns": 2, "turns_done": 1, "finished": None},
    ]
    m = otel_edf.summarize([], convs, run_end_s=30)["conversations"]
    assert (m["finished_on_time"], m["finished_late"],
            m["unfinished_deadline_passed"], m["unfinished_censored"]) == (1, 1, 1, 1)
    assert abs(m["miss_rate"] - 2 / 3) < 1e-9


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
