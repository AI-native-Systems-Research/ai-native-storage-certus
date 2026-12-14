# SPDX-License-Identifier: Apache-2.0
"""vLLM 0.34: the worker's GPU side arrives as DevicePointers; prepare/complete_store
take a ``trigger`` keyword; the scheduler no longer calls touch.

``_device_pointers`` builds DevicePointers as vLLM 0.34 does
(``vllm/v1/kv_offload/pointer_utils.py`` ``resolve_device_pointers`` at 0fda86a35419):
for each group, for each data_ref, for each block, ``base + block_id * row_stride``.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
import pytest

from certus_shmq_connector import compat
from certus_shmq_connector.gpu import KvCacheIpc
from certus_shmq_connector.manager import ShmqCertusOffloadingManager
from certus_shmq_connector.mediums import BlockLocation, CertusLoadStoreSpec

from test_manager import FakeRing, _calls_of, _gpu_spec


@dataclass
class DevicePointers:
    """vLLM 0.34's DevicePointers (vllm/v1/kv_offload/base.py), field for field."""

    ptrs: np.ndarray
    sizes: np.ndarray
    group_block_counts: tuple
    group_data_ref_counts: tuple
    block_indices: tuple


def _device_pointers(groups, tensors, block_indices):
    """``groups``: per group, its block ids; ``tensors``: per group, the
    (data_ptr, row_stride) of each of its data_refs."""
    ptrs, sizes = [], []
    for block_ids, refs in zip(groups, tensors):
        for base, stride in refs:
            for b in block_ids:
                ptrs.append(base + b * stride)
                sizes.append(stride)
    return DevicePointers(
        ptrs=np.array(ptrs, dtype=np.uint64),
        sizes=np.array(sizes, dtype=np.uint64),
        group_block_counts=tuple(len(g) for g in groups),
        group_data_ref_counts=tuple(len(r) for r in tensors),
        block_indices=tuple(block_indices),
    )


# ── capability matrix ──


@pytest.mark.parametrize(
    "version, expected",
    [((0, 26), False), ((0, 30), False), ((0, 33), False), ((0, 34), True),
     ((0, 35), True)],
)
def test_device_pointers_submit_from_0_34(version, expected):
    assert compat.caps_for(version).device_pointers_submit is expected


@pytest.mark.parametrize(
    "version, expected",
    [((0, 20), True), ((0, 30), True), ((0, 31), False), ((0, 33), False),
     ((0, 34), False), ((0, 35), False)],
)
def test_scheduler_stops_calling_touch_at_0_31(version, expected):
    # vLLM 0.31's scheduler no longer calls touch (PR #51787); 0.34 drops it from
    # the base.
    assert compat.caps_for(version).manager_touch_called is expected


# ── gpu_blocks_from_device_pointers ──

T0 = (0x7F0000000000, 4096)
T1 = (0x7F8000000000, 4096)


def test_single_tensor_recovers_block_ids_in_order():
    dp = _device_pointers([[9, 3, 5]], [[T0]], [0])
    assert compat.gpu_blocks_from_device_pointers(dp, [T0]) == ([9, 3, 5], 0)


def test_per_layer_tensors_give_the_same_ids():
    # One block spans every data_ref (a split, per-layer layout): two tensors.
    dp = _device_pointers([[4, 2]], [[T0, T1]], [6])
    assert compat.gpu_blocks_from_device_pointers(dp, [T1, T0]) == ([4, 2], 6)


def test_first_block_index_is_the_groups_logical_offset():
    dp = _device_pointers([[1, 2]], [[T0]], [7])
    assert compat.gpu_blocks_from_device_pointers(dp, [T0])[1] == 7


def test_empty_groups_are_skipped():
    dp = _device_pointers([[], [8]], [[T1], [T0]], [0, 2])
    assert compat.gpu_blocks_from_device_pointers(dp, [T0, T1]) == ([8], 2)


def test_two_nonempty_groups_are_refused():
    dp = _device_pointers([[1], [2]], [[T0], [T1]], [0, 0])
    with pytest.raises(ValueError, match="one KV cache group"):
        compat.gpu_blocks_from_device_pointers(dp, [T0, T1])


def test_pointer_off_a_block_row_is_refused():
    dp = _device_pointers([[1]], [[T0]], [0])
    dp.ptrs[0] += 8
    with pytest.raises(ValueError, match="not a block row"):
        compat.gpu_blocks_from_device_pointers(dp, [T0])


def test_data_refs_disagreeing_on_blocks_are_refused():
    dp = _device_pointers([[1, 2]], [[T0, T1]], [0])
    dp.ptrs[2] = T1[0] + 5 * T1[1]  # data_ref 1's first block: 5, not 1
    with pytest.raises(ValueError, match="other blocks"):
        compat.gpu_blocks_from_device_pointers(dp, [T0, T1])


def test_pointer_below_every_tensor_is_refused():
    dp = _device_pointers([[1]], [[(T0[0] - 4096 * 100, 4096)]], [0])
    with pytest.raises(ValueError, match="below every KV tensor"):
        compat.gpu_blocks_from_device_pointers(dp, [T0])


def test_device_pointers_are_told_from_a_gpu_spec():
    assert compat.is_device_pointers(_device_pointers([[1]], [[T0]], [0]))
    assert not compat.is_device_pointers(_gpu_spec([1]))


# ── the worker: the same ring calls from DevicePointers as from a GPU spec ──


def _worker(ring, regions, tensor_bases, blocks_per_chunk=1):
    from certus_shmq_connector.handler import worker_class

    ex = ThreadPoolExecutor(max_workers=1)
    w = worker_class()(ring, regions, block_size_bytes=sum(r.stride_bytes for r in regions),
                       executor=ex, blocks_per_chunk=blocks_per_chunk,
                       tensor_bases=tensor_bases)
    return w, ex


def _regions(*tensors):
    return [KvCacheIpc(handle_bytes=bytes([65 + i]) * 64, gpu_device_id=0,
                       stride_bytes=stride, base_delta=16 * i)
            for i, (_, stride) in enumerate(tensors)]


def _run(w, job, submit):
    assert submit() is True
    w.wait({job})
    (res,) = w.get_finished()
    assert res.job_id == job and res.success


@pytest.mark.parametrize("op", ["store", "load"])
@pytest.mark.parametrize("blocks_per_chunk, ids, first", [(1, [3, 7], 0), (2, [5, 6, 9], 1)])
def test_device_pointers_reach_the_ring_as_the_gpu_spec_does(op, blocks_per_chunk, ids, first):
    tensors = (T0, T1)
    n_keys = (len(ids) + first + blocks_per_chunk - 1) // blocks_per_chunk
    cspec = CertusLoadStoreSpec([BlockLocation(key=10 * (k + 1)) for k in range(n_keys)])
    # One worker sends both, so a load that skips blocks uses the same scratch buffer.
    ring = FakeRing()
    w, ex = _worker(ring, _regions(*tensors), list(tensors), blocks_per_chunk)
    calls = []
    for job, gpu in enumerate((_gpu_spec(ids, first),
                               _device_pointers([ids], [list(tensors)], [first])), start=1):
        before = len(ring.calls)
        if op == "store":
            _run(w, job, lambda: w.submit_store(job, gpu, cspec))
        else:
            _run(w, job, lambda: w.submit_load(job, cspec, gpu, expedited=True))
        calls.append([c for c in ring.calls[before:] if c[0] != "abort_store"])
    ex.shutdown()
    assert calls[0] and calls[0] == calls[1]


def test_device_pointers_without_tensor_bases_fail_loudly():
    ring = FakeRing()
    w, ex = _worker(ring, _regions(T0), tensor_bases=None)
    cspec = CertusLoadStoreSpec([BlockLocation(key=1)])
    with pytest.raises(RuntimeError, match="base addresses"):
        w.submit_store(1, _device_pointers([[1]], [[T0]], [0]), cspec)
    ex.shutdown()


# ── the manager: StoreTrigger ──


def test_prepare_and_complete_store_accept_a_trigger():
    ring = FakeRing()
    mgr = ShmqCertusOffloadingManager(ring, block_size_bytes=4096)
    key = b"\x05" * 36
    out = mgr.prepare_store([key], None, trigger="ON_SCHEDULE")
    assert out is not None and out.keys_to_store
    mgr.complete_store([key], None, trigger="ON_SCHEDULE", success=True)
    assert _calls_of(ring, "commit_store")
