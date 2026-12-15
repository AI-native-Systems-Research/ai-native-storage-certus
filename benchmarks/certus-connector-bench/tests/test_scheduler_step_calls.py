# SPDX-License-Identifier: Apache-2.0
"""--mode scheduler-step drives the connector call for call as vLLM 0.30's offloading connector
does. These tests record every connector call it makes (manager, worker, ring) against a fake
connector whose jobs finish on a fixed get_finished() poll, and compare the sequence with one
recorded before the per-request connector calls were moved into functions shared with
--mode serving (golden/scheduler_step_calls.json). No server, GPU or vLLM.

Regenerate the golden file only for an intended behaviour change:
    CERTUS_REGEN_GOLDEN=1 python -m pytest tests/test_scheduler_step_calls.py
"""
import json
import os
from types import SimpleNamespace

import pytest

import bench_connector_lifecycle as b

GOLDEN = os.path.join(os.path.dirname(__file__), "golden", "scheduler_step_calls.json")


class _Rec:
    """The call log; keys are named by order of first appearance (k0, k1, ...)."""

    def __init__(self):
        self.calls = []
        self.names = {}

    def k(self, key):
        return self.names.setdefault(bytes(key), f"k{len(self.names)}")

    def ks(self, keys):
        return [self.k(x) for x in keys]

    def add(self, *call):
        self.calls.append(list(call))


class _Ring:
    def __init__(self, rec):
        self.rec = rec

    def flush_to_ssd(self):
        self.rec.add("flush_to_ssd")

    def remove(self, int_keys):
        self.rec.add("remove", len(int_keys))


class _Manager:
    """Stores succeed; lookup hits what was stored."""

    def __init__(self, rec):
        self.rec, self.stored = rec, set()
        self._ring = _Ring(rec)
        self._world_size = 1

    def lookup(self, key):
        hit = bytes(key) in self.stored
        self.rec.add("lookup", self.rec.k(key), hit)
        return hit

    def touch(self, keys):
        self.rec.add("touch", self.rec.ks(keys))

    def prepare_load(self, keys):
        self.rec.add("prepare_load", self.rec.ks(keys))
        return SimpleNamespace(keys=list(keys))

    def complete_load(self, keys):
        self.rec.add("complete_load", self.rec.ks(keys))

    def prepare_store(self, keys):
        new = [x for x in keys if bytes(x) not in self.stored]
        self.rec.add("prepare_store", self.rec.ks(keys), self.rec.ks(new))
        return SimpleNamespace(keys_to_store=new, store_spec=SimpleNamespace(keys=new))

    def complete_store(self, keys, success=True):
        self.rec.add("complete_store", self.rec.ks(keys), bool(success))
        if success:
            self.stored.update(bytes(x) for x in keys)

    def take_events(self):
        self.rec.add("take_events")
        return []


class _Worker:
    """A job finishes on the ``polls``-th get_finished() call after its submission."""

    def __init__(self, rec, polls=2):
        self.rec, self.polls = rec, polls
        self.left = {}

    def submit_load(self, job_id, spec, gpu_spec):
        self.rec.add("submit_load", job_id, list(gpu_spec.block_ids))
        self.left[job_id] = self.polls
        return True

    def submit_store(self, job_id, gpu_spec, spec):
        self.rec.add("submit_store", job_id, list(gpu_spec.block_ids))
        self.left[job_id] = self.polls
        return True

    def get_finished(self):
        done = []
        for j in list(self.left):
            self.left[j] -= 1
            if self.left[j] <= 0:
                del self.left[j]
                done.append(j)
        self.rec.add("get_finished", done)
        return [SimpleNamespace(job_id=j, success=True, transfer_time=0.0) for j in done]


CASES = {
    "shared-lookup-first-inflight4": dict(lookup_order=b.LOOKUP_FIRST, prefix_sharing="shared",
                                          inflight=4),
    "shared-touch-first-inflight1": dict(lookup_order=b.TOUCH_FIRST, prefix_sharing="shared",
                                         inflight=1),
    "private-lookup-first-inflight2": dict(lookup_order=b.LOOKUP_FIRST, prefix_sharing="private",
                                           inflight=2),
}


class _Clock:
    """A deterministic stand-in for the module's ``time``: every perf_counter() call advances
    10 us, sleeps advance nothing, so the run's steps depend on its call count only."""

    def __init__(self):
        self.t = 1000.0

    def perf_counter(self):
        self.t += 1e-5
        return self.t

    monotonic = perf_counter

    def sleep(self, s):
        pass

    def strftime(self, fmt):
        return "2026-01-01T00:00:00"


def _record(case, monkeypatch) -> dict:
    monkeypatch.setattr(b, "time", _Clock())
    rec = _Rec()
    m, w = _Manager(rec), _Worker(rec)
    r = b.bench_scheduler_step(m, w, m._ring, 8, 4096, 0.02, requests_per_step=4,
                               step_us=0.0, num_sessions=6, num_blocks=32, **CASES[case])
    return {"calls": rec.calls, "total_blocks": r.total_blocks, "counts": r.counts}


def test_scheduler_step_call_sequence_is_unchanged(monkeypatch):
    got = {case: _record(case, monkeypatch) for case in CASES}
    if os.environ.get("CERTUS_REGEN_GOLDEN"):
        os.makedirs(os.path.dirname(GOLDEN), exist_ok=True)
        with open(GOLDEN, "w") as f:
            json.dump(got, f, separators=(",", ":"))
        pytest.skip("golden file regenerated")
    with open(GOLDEN) as f:
        want = json.load(f)
    for case in CASES:
        g, w = got[case], want[case]
        assert g["total_blocks"] == w["total_blocks"], case
        assert g["counts"] == w["counts"], case
        assert len(g["calls"]) == len(w["calls"]), case
        for i, (a, e) in enumerate(zip(g["calls"], w["calls"])):
            assert a == e, f"{case}: call {i} differs: {a} != {e}"


def test_scheduler_step_exercises_loads_stores_and_misses(monkeypatch):
    """The recorded cases cover what the shared functions do: lookups that stop at a miss,
    loads, stores, prefix hits."""
    for case in CASES:
        rec = _record(case, monkeypatch)["calls"]
        kinds = [c[0] for c in rec]
        assert {"lookup", "touch", "prepare_load", "submit_load", "complete_load",
                "prepare_store", "submit_store", "complete_store"} <= set(kinds), case
        assert any(c[0] == "lookup" and c[2] is False for c in rec), case
        assert kinds.count("submit_load") >= 5, case
