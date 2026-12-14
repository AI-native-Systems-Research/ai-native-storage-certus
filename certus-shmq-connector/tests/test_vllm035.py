# SPDX-License-Identifier: Apache-2.0
"""vLLM 0.35: prepare/complete_store take a required keyword-only ``trigger``
(StoreTrigger); with an LHBNC layout the worker registers one canonical tensor per
layer and attention head; the corrected thresholds of the 0.31-0.34 deltas.

``tests/real_vllm_check.py`` runs the same paths against vLLM's own classes.
"""

from __future__ import annotations

import random

import numpy as np
import pytest

from certus_shmq_connector import compat
from certus_shmq_connector.manager import ShmqCertusOffloadingManager
from certus_shmq_connector.mediums import BlockLocation, CertusLoadStoreSpec

from test_manager import FakeRing, _calls_of, _gpu_spec
from test_vllm034 import _device_pointers, _regions, _run, _worker


# ── capability matrix ──


def test_0_35_is_supported():
    assert (0, 35) in compat.SUPPORTED_VERSIONS
    assert "0.35" in compat.render_matrix()


@pytest.mark.parametrize(
    "version, expected",
    [((0, 30), False), ((0, 34), False), ((0, 35), True)],
)
def test_store_trigger_kwarg_from_0_35(version, expected):
    assert compat.caps_for(version).store_trigger_kwarg is expected


@pytest.mark.parametrize(
    "version, expected",
    [((0, 30), False), ((0, 32), False), ((0, 33), True), ((0, 34), True), ((0, 35), True)],
)
def test_submit_load_expedited_from_0_33(version, expected):
    assert compat.caps_for(version).submit_load_expedited is expected


def test_0_35_carries_the_0_26_to_0_34_capabilities():
    c34, c35 = compat.caps_for((0, 34)), compat.caps_for((0, 35))
    for name in compat.FEATURES:
        if name != "store_trigger_kwarg":
            assert getattr(c35, name) == getattr(c34, name), name


# ── the manager: the 0.35 scheduler's store calls ──


class _Trigger:
    """Stands in for vLLM 0.35's StoreTrigger members."""

    ON_COMPUTE = "ON_COMPUTE"
    ON_HANDOFF = "ON_HANDOFF"


@pytest.mark.parametrize("trigger", [_Trigger.ON_COMPUTE, _Trigger.ON_HANDOFF])
def test_store_with_trigger_commits_as_without(trigger):
    keys = [bytes([i]) * 36 for i in (1, 2)]
    rings = []
    for kw in ({}, {"trigger": trigger}):
        ring = FakeRing()
        mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
        out = mgr.prepare_store(keys, None, **kw)
        assert out.keys_to_store == keys
        mgr.complete_store(keys, None, **kw, success=True)
        rings.append(ring.calls)
    assert rings[0] == rings[1]


def test_failed_store_with_trigger_aborts():
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
    key = b"\x07" * 36
    mgr.prepare_store([key], None, trigger=_Trigger.ON_COMPUTE)
    # 0.35's call: complete_store(keys, req_context, trigger=..., success=...)
    mgr.complete_store([key], None, trigger=_Trigger.ON_COMPUTE, success=False)
    assert _calls_of(ring, "abort_store") and not _calls_of(ring, "commit_store")


def test_trigger_is_keyword_only():
    mgr = ShmqCertusOffloadingManager(FakeRing(), block_size_bytes=4096)
    with pytest.raises(TypeError):
        mgr.prepare_store([b"\x01" * 36], None, _Trigger.ON_COMPUTE)


# ── LHBNC: one canonical tensor per layer and head ──


def _lhbnc_tensors(layers=3, heads=4, num_blocks=50, row=256, base=0x7F0000000000):
    """(data_ptr, stride) per canonical tensor as vLLM 0.35's offloading worker
    registers an LHBNC cache: per layer one storage; per head a (num_blocks, row)
    view at head * num_blocks * row, so the heads' rows sit back to back."""
    out = []
    for layer in range(layers):
        layer_base = base + layer * (1 << 30)
        for h in range(heads):
            out.append((layer_base + h * num_blocks * row, row))
    return out


def test_per_head_tensors_recover_block_ids_up_to_the_last_block():
    tensors = _lhbnc_tensors()
    # The last block of a head's view lies just below the next head's base.
    ids = [49, 0, 17, 48]
    dp = _device_pointers([ids], [tensors], [3])
    assert compat.gpu_blocks_from_device_pointers(dp, list(reversed(tensors))) == (ids, 3)


@pytest.mark.parametrize("op", ["store", "load"])
def test_per_head_device_pointers_reach_the_ring_as_the_gpu_spec_does(op):
    tensors = _lhbnc_tensors(layers=2, heads=2)
    ids = [3, 49, 7]
    cspec = CertusLoadStoreSpec([BlockLocation(key=10 * (k + 1)) for k in range(len(ids))])
    ring = FakeRing()
    w, ex = _worker(ring, _regions(*tensors), list(tensors))
    calls = []
    for job, gpu in enumerate((_gpu_spec(ids), _device_pointers([ids], [tensors], [0])), 1):
        before = len(ring.calls)
        if op == "store":
            _run(w, job, lambda: w.submit_store(job, gpu, cspec))
        else:
            _run(w, job, lambda: w.submit_load(job, cspec, gpu, expedited=True))
        calls.append([c for c in ring.calls[before:] if c[0] != "abort_store"])
    ex.shutdown()
    assert calls[0] and calls[0] == calls[1]


# ── the vectorized adapter matches the per-pointer rule ──


def _reference(device_ptrs, tensor_bases):
    """The adapter's rule, one pointer at a time (the 0.34 PR's implementation)."""
    counts = list(device_ptrs.group_block_counts)
    (group,) = [i for i, c in enumerate(counts) if c]
    n = counts[group]
    refs = list(device_ptrs.group_data_ref_counts)
    off = sum(c * r for c, r in zip(counts[:group], refs[:group]))
    ptrs = [int(p) for p in device_ptrs.ptrs[off: off + n * refs[group]]]
    ids = None
    for r in range(refs[group]):
        chunk = ptrs[r * n:(r + 1) * n]
        base, stride = max((b, s) for b, s in tensor_bases if b <= chunk[0])
        these = [(p - base) // stride for p in chunk]
        assert all((p - base) % stride == 0 for p in chunk)
        assert ids is None or these == ids
        ids = these
    return ids, int(device_ptrs.block_indices[group])


@pytest.mark.parametrize("seed", range(20))
def test_vectorized_adapter_matches_the_reference(seed):
    rnd = random.Random(seed)
    layers, heads = rnd.randint(1, 4), rnd.choice([1, 2, 8])
    num_blocks, row = rnd.randint(8, 200), rnd.choice([64, 4096, 65536])
    tensors = _lhbnc_tensors(layers, heads, num_blocks, row)
    ids = [rnd.randrange(num_blocks) for _ in range(rnd.randint(1, 40))]
    groups = [[], ids] if rnd.random() < 0.3 else [ids]
    refs = [[tensors[0]], tensors] if len(groups) == 2 else [tensors]
    first = rnd.randrange(16)
    dp = _device_pointers(groups, refs, [0] * (len(groups) - 1) + [first])
    shuffled = tensors[:]
    rnd.shuffle(shuffled)
    got = compat.gpu_blocks_from_device_pointers(dp, shuffled)
    assert got == _reference(dp, tensors) == (ids, first)
    assert all(type(b) is int for b in got[0])


def test_addresses_above_int64_max_are_handled():
    big = (0x8000000000000000, 4096)
    dp = _device_pointers([[2, 0, 5]], [[big]], [0])
    assert compat.gpu_blocks_from_device_pointers(dp, [big]) == ([2, 0, 5], 0)


def test_pointer_below_its_data_refs_first_pointer_is_refused():
    # data_ref 0's first pointer picks T; a later pointer below T's base is no row of it.
    t0, t1 = (0x10000, 0x100), (0x20000, 0x100)
    dp = _device_pointers([[1, 2]], [[t1]], [0])
    dp.ptrs[1] = np.uint64(t0[0] + 0x100)
    with pytest.raises(ValueError, match="not a block row"):
        compat.gpu_blocks_from_device_pointers(dp, [t0, t1])


def test_no_tensor_bases_is_refused():
    dp = _device_pointers([[1]], [[(0x10000, 0x100)]], [0])
    with pytest.raises(ValueError, match="below every KV tensor"):
        compat.gpu_blocks_from_device_pointers(dp, [])
