# SPDX-License-Identifier: Apache-2.0
"""vLLM 0.35: the manager's step-end interface.

At vLLM 3b3ffc977c2a the scheduler calls ``commit_hits(keys, req_context)`` after the
prefix lookups, for the keys a load will read, and ``on_step_end(StepEndContext)``
for finished transfers, in place of ``touch``, ``complete_load``, ``complete_store``,
``take_events`` and ``has_pending_work`` (``vllm/v1/kv_offload/base.py``,
``offloading/scheduler.py``). These tests run the manager against fakes of those
types (conftest, 0.35).
"""

from __future__ import annotations

import importlib
import os

import pytest

import conftest
from certus_shmq_connector import compat
from certus_shmq_connector.manager import ShmqCertusOffloadingManager
from certus_shmq_connector.mediums import ns_key
from certus_shmq_connector.ring import REASON_REMOVED

from test_manager import FakeRing, _calls_of


@pytest.fixture
def v035(monkeypatch):
    """Fakes and compat for 0.35; the 0.20 baseline is restored afterwards."""
    monkeypatch.delenv("CERTUS_VLLM_VERSION", raising=False)
    conftest.build_fake_vllm((0, 35))
    reloaded = importlib.reload(compat)
    assert reloaded.VERSION == (0, 35)
    yield importlib.import_module("vllm.v1.kv_offload.base")
    os.environ.pop("CERTUS_VLLM_VERSION", None)
    conftest.build_fake_vllm((0, 20))
    importlib.reload(compat)


def _key(i: int) -> bytes:
    return bytes([i]) * 36


def _u64(mgr, key) -> int:
    from certus_shmq_connector.manager import _key_to_u64

    return _key_to_u64(key)


def _source():
    from vllm.v1.metrics.cache_hit_source import CacheHitSource

    return CacheHitSource.EXTERNAL_UNSPECIFIED


# ── commit_hits ──


@pytest.mark.parametrize("ttl_us", [None, "0"])
def test_commit_hits_touches_the_committed_keys_and_maps_them(v035, monkeypatch, ttl_us):
    # The TouchCheck 0.21-0.30 sent from touch() refreshes both server pools; on
    # 0.35 commit_hits is where it is sent, once, for exactly the committed keys.
    if ttl_us is None:
        monkeypatch.delenv("CERTUS_LOOKUP_CACHE_TTL_US", raising=False)
    else:
        monkeypatch.setenv("CERTUS_LOOKUP_CACHE_TTL_US", ttl_us)
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
    keys = [_key(1), _key(2), _key(3)]
    for k in keys:
        ring.exists[_u64(mgr, k)] = True
    got = mgr.commit_hits(keys, None)
    assert got == {k: _source() for k in keys}
    touches = _calls_of(ring, "touch")
    assert touches == [([_u64(mgr, k) for k in keys], False)]


@pytest.mark.parametrize("ttl_us", [None, "0"])
def test_commit_hits_refuses_a_set_with_an_evicted_key(v035, monkeypatch, ttl_us):
    # A key evicted since its lookup makes the set uncommittable: None makes vLLM
    # recompute rather than reach a load whose Pin fails.
    if ttl_us is None:
        monkeypatch.delenv("CERTUS_LOOKUP_CACHE_TTL_US", raising=False)
    else:
        monkeypatch.setenv("CERTUS_LOOKUP_CACHE_TTL_US", ttl_us)
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
    keys = [_key(1), _key(2)]
    ring.exists[_u64(mgr, keys[0])] = True
    assert mgr.commit_hits(keys, None) is None
    assert _calls_of(ring, "touch"), "the TouchCheck is sent even when the set is refused"


def test_commit_hits_needs_every_tp_shard(v035, monkeypatch):
    monkeypatch.setenv("CERTUS_LOOKUP_CACHE_TTL_US", "0")
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096, world_size=2)
    key = _key(4)
    k = _u64(mgr, key)
    ring.exists[ns_key(k, 0, 2)] = True
    assert mgr.commit_hits([key], None) is None
    ring.exists[ns_key(k, 1, 2)] = True
    assert mgr.commit_hits([key], None) == {key: _source()}


def test_an_empty_commit_releases_nothing_and_sends_nothing(v035):
    # vLLM's release: certus pins at prepare_load, so there is nothing to release.
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
    assert mgr.commit_hits((), None) is None
    assert ring.calls == []


# ── option 4: the request's whole prefix, as 0.30's touch ──


class _ReqContext:
    """0.35's ReqContext as the scheduler's subclass answers get_prefix_keys:
    every chunk key of the request so far, in order."""

    def __init__(self, keys):
        self.req_id = "r1"
        self._keys = list(keys)

    def get_prefix_keys(self, end_token):
        assert end_token is None
        return list(self._keys)


def test_commit_hits_also_refreshes_the_gpu_served_prefix(v035, monkeypatch):
    # 0.30 touched every key of the request; 0.35 commits only the keys a load
    # reads, so the prefix the GPU serves is added to the same TouchCheck.
    monkeypatch.delenv("CERTUS_LOOKUP_CACHE_TTL_US", raising=False)
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
    prefix, loaded = [_key(30), _key(31)], [_key(32), _key(33)]
    for k in loaded:
        ring.exists[_u64(mgr, k)] = True
    ctx = _ReqContext(prefix + loaded)
    # The prefix is not in certus at all here: only the committed keys decide.
    assert mgr.commit_hits(loaded, ctx) == {k: _source() for k in loaded}
    assert _calls_of(ring, "touch") == [([_u64(mgr, k) for k in loaded + prefix], False)]


def test_prepare_store_touches_the_offered_and_the_requests_other_keys(v035):
    # As 0.30's _build_store_jobs touched every key of the request on each storing
    # step: the existence check is a TouchCheck over the offered keys and the rest.
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
    prefix, new = [_key(40), _key(41)], [_key(42)]
    mgr.prepare_store(new, _ReqContext(prefix + new), trigger="ON_COMPUTE")
    assert _calls_of(ring, "touch") == [([_u64(mgr, k) for k in new + prefix], False)]
    assert _calls_of(ring, "check_states") == []
    names = [n for n, _ in ring.calls]
    assert names.index("touch") < names.index("reserve")


def test_a_reoffered_gpu_served_prefix_is_touched_not_restored(v035):
    # What vLLM 0.35 does for a request whose prefix the GPU serves: it offers
    # every key, the prefix already in certus. The offer refreshes the prefix
    # (a plain Check would refresh only the dispatch map), and only the new
    # key is reserved.
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
    prefix, new = [_key(60), _key(61), _key(62)], [_key(63)]
    for k in prefix:
        ring.exists[_u64(mgr, k)] = True
    out = mgr.prepare_store(prefix + new, _ReqContext(prefix + new), trigger="ON_COMPUTE")
    assert _calls_of(ring, "touch") == [([_u64(mgr, k) for k in prefix + new], False)]
    assert [e[0] for e in _calls_of(ring, "reserve")[0]] == [_u64(mgr, new[0])]
    assert out.keys_to_store == new


def test_without_prefix_keys_nothing_extra_is_sent(v035):
    # Older contexts (and None) have no get_prefix_keys: no refresh is added.
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
    mgr.prepare_store([_key(50)], object(), trigger="ON_COMPUTE")
    assert _calls_of(ring, "touch") == []
    assert _calls_of(ring, "check_states") == [[_u64(mgr, _key(50))]]


# ── on_step_end ──


def test_on_step_end_completes_loads_and_stores(v035):
    base = v035
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096, events_enabled=True)
    loaded, stored, failed = _key(10), _key(11), _key(12)
    for k in (loaded, stored, failed):
        mgr.prepare_store([k], None, trigger="ON_COMPUTE")
    ring.calls.clear()
    result = mgr.on_step_end(base.StepEndContext(transfers=(
        base.CompletedTransfer(keys=[loaded], req_context=None, trigger=None),
        base.CompletedTransfer(keys=[stored], req_context=None, trigger="ON_COMPUTE"),
        base.CompletedTransfer(keys=[failed], req_context=None, trigger="ON_COMPUTE", success=False),
    )))
    assert _calls_of(ring, "unpin") == [[_u64(mgr, loaded)]]
    assert _calls_of(ring, "commit_store") == [[_u64(mgr, stored)]]
    assert _calls_of(ring, "abort_store") == [[_u64(mgr, failed)]]
    assert isinstance(result, base.StepResult)
    assert result.pending is False and result.stats is None
    assert [(e.keys, e.removed) for e in result.events] == [([stored], False)]


def test_on_step_end_reports_stores_before_removals(v035):
    base = v035
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096, events_enabled=True)
    key = _key(20)
    mgr.prepare_store([key], None, trigger="ON_COMPUTE")
    ring.events = [(_u64(mgr, key), REASON_REMOVED)]
    result = mgr.on_step_end(base.StepEndContext(transfers=(
        base.CompletedTransfer(keys=[key], req_context=None, trigger="ON_COMPUTE"),
    )))
    assert [(e.keys, e.removed) for e in result.events] == [([key], False), ([key], True)]
    # A step with no report still drains, and finds nothing new.
    assert mgr.on_step_end(base.StepEndContext()).events == []


def test_on_schedule_end_asks_for_no_steps(v035):
    mgr = ShmqCertusOffloadingManager(FakeRing(), block_size_bytes=4096)
    assert mgr.on_schedule_end(None) is False


# ── capabilities ──


def test_0_35_is_supported_with_the_step_end_interface():
    assert (0, 35) in compat.SUPPORTED_VERSIONS
    assert compat.caps_for((0, 35)).manager_step_end is True
    assert compat.caps_for((0, 34)).manager_step_end is False
    # touch is still not called by the scheduler; commit_hits sends its TouchCheck.
    assert compat.caps_for((0, 35)).manager_touch_called is False
