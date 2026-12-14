#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check the connector against a REAL vLLM source tree, without a GPU or a vLLM install.

    python tests/real_vllm_check.py <vllm-checkout> <version>     # e.g. ~/vllm 0.35.0

The unit tests run the connector against fakes (``conftest.py``); this script runs it
against vLLM's own ``vllm.v1.kv_offload`` classes: the base classes it subclasses (so
a new abstract method or a changed signature shows up), the dataclasses it builds and
returns (``ReqContext``, ``PrepareStoreOutput``, ``OffloadingEvent``, ...), a real
``OffloadingConfig`` handed to the spec, and, on 0.34+, ``DevicePointers`` built by
vLLM's own ``pointer_utils.resolve_device_pointers`` from CPU tensors laid out the way
the offloading worker registers them (one per layer for LBHNC; one per layer and
head for 0.35's LHBNC). The worker must send the ring the same calls from those
pointers as from the equivalent ``GPULoadStoreSpec``.

Needs torch (the CPU build is enough), numpy, msgspec (0.31+ ``kv_hints``) and pytest
(``FakeRing`` comes from ``test_manager.py``). Only ``vllm/v1/kv_offload`` and what it
imports are read from the checkout: a namespace-only ``vllm`` package is registered so
``vllm/__init__.py`` (engine, envs, ...) never runs, and ``vllm.config`` /
``vllm.v1.kv_cache_interface`` are stubbed when they cannot be imported. A sparse
checkout of a tag is enough, e.g.

    git -C vllm worktree add --no-checkout /tmp/v035 v0.35.0
    git -C /tmp/v035 sparse-checkout set --no-cone 'vllm/v1/kv_offload/' \\
        'vllm/v1/kv_hints/' 'vllm/v1/metrics/' 'vllm/utils/' \\
        'vllm/distributed/kv_transfer/kv_connector/v1/offloading/' \\
        '/vllm/distributed/kv_transfer/kv_connector/v1/offloading_connector.py' \\
        '/vllm/v1/kv_cache_layout.py' && git -C /tmp/v035 checkout v0.35.0

The last three paths are what ``compat``'s capability probes read (the
offloading scheduler's source and the KV-layout module); without them the probe
check reports a false disagreement.

Blocks-per-chunk > 1 allocates GPU scratch through libcudart; those cases are
skipped when it cannot be loaded. Exits non-zero if any check fails.
"""

from __future__ import annotations

import dataclasses
import inspect
import os
import sys
import types
import typing
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))

_results: list[tuple[str, str, str]] = []


def _check(name: str, fn) -> None:
    try:
        out = fn()
        _results.append(("SKIP" if out == "skip" else "PASS", name, ""))
    except Exception as e:  # noqa: BLE001 - report every failure, keep going
        _results.append(("FAIL", name, f"{type(e).__name__}: {e}"))


def _install_vllm(src: str, version: str):
    pkg = types.ModuleType("vllm")
    pkg.__path__ = [os.path.join(src, "vllm")]
    pkg.__version__ = version
    sys.modules["vllm"] = pkg
    import importlib

    try:  # <= 0.26's base imports it; it pulls in vllm.envs and the engine's deps
        importlib.import_module("vllm.logger")
    except Exception:  # noqa: BLE001
        import logging

        stub = types.ModuleType("vllm.logger")
        stub.init_logger = logging.getLogger
        sys.modules["vllm.logger"] = stub
    base = importlib.import_module("vllm.v1.kv_offload.base")
    for modname, attr in (("vllm.config", "VllmConfig"),
                          ("vllm.v1.kv_cache_interface", "KVCacheConfig")):
        try:
            importlib.import_module(modname)
        except Exception:  # noqa: BLE001 - heavy module; the connector only names it
            stub = types.ModuleType(modname)
            setattr(stub, attr, object)
            sys.modules[modname] = stub
    try:
        pointer_utils = importlib.import_module("vllm.v1.kv_offload.pointer_utils")
    except ImportError:
        pointer_utils = None  # <= 0.33
    return base, pointer_utils


def _build(cls, overrides: dict):
    """A ``cls`` dataclass instance: ``overrides`` by field name, defaults where the
    class has them, otherwise a plain value of the annotated type (recursing into
    dataclasses and tuples of them). Field sets differ per vLLM version."""
    hints = typing.get_type_hints(cls)
    kw = {}
    for f in dataclasses.fields(cls):
        if not f.init:
            continue
        if f.name in overrides:
            kw[f.name] = overrides[f.name]
        elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            kw[f.name] = _value_of(hints.get(f.name), overrides)
    return cls(**kw)


def _value_of(t, overrides):
    origin = typing.get_origin(t)
    if dataclasses.is_dataclass(t):
        return _build(t, overrides)
    if origin is tuple:
        args = typing.get_args(t)
        return (_value_of(args[0], overrides),) if args else ()
    if origin in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(t) if a is not type(None)]
        return None if len(args) != len(typing.get_args(t)) else _value_of(args[0], overrides)
    if t is bool:
        return False
    if t is int:
        return 1
    if t is float:
        return 0.0
    if t is str:
        return "certus-check"
    return {}  # Mapping / dict / Any


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    src, version = sys.argv[1], sys.argv[2].lstrip("v")
    major, minor = (int(x) for x in version.split(".")[:2])
    base, pointer_utils = _install_vllm(src, version)

    sys.path[:0] = [os.path.dirname(HERE), HERE]
    import numpy as np
    import torch

    from certus_shmq_connector import compat, handler, manager as mgr_mod
    from certus_shmq_connector.gpu import KvCacheIpc
    from certus_shmq_connector.mediums import BlockLocation, CertusLoadStoreSpec
    from test_manager import FakeRing

    StoreTrigger = getattr(base, "StoreTrigger", None)
    ctx = base.ReqContext(req_id="r1", kv_transfer_params={"session_id": "s1"})
    keys = [bytes([i]) * 36 for i in (1, 2, 3)]

    # ── version detection and the import ladder ──
    def detection():
        assert compat.VERSION == (major, minor), compat.VERSION
        assert compat.VERSION in compat.SUPPORTED_VERSIONS, "not a supported version"

    def ladder():
        syms = compat._load_vllm_symbols()
        for name in ("LoadStoreSpec", "OffloadingEvent", "OffloadingManager",
                     "PrepareStoreOutput", "GPULoadStoreSpec", "OffloadingSpec",
                     "TransferResult"):
            assert syms[name] is getattr(base, name), f"{name} resolved elsewhere"

    # The capability probes must read this release's real interface the way the
    # version table describes it; a disagreement is a wrong probe or a wrong table row.
    def probes():
        probed = compat.probe_caps()
        table = compat.caps_for((major, minor))
        unanswered = sorted(n for n in compat.PROBES if probed[n] is None)
        assert not unanswered, f"probes could not answer: {unanswered}"
        wrong = {n: (probed[n], getattr(table, n)) for n in compat.PROBES
                 if probed[n] != getattr(table, n)}
        assert not wrong, f"probe != table (probed, table): {wrong}"
        caps = compat.detect_caps((major, minor), probe=True)
        assert caps == table, "detect_caps differs from the table on a matching release"
        assert all(compat.CAPS_SOURCE[n] == "probe" for n in compat.PROBES)

    _check("version detected and supported", detection)
    _check("import ladder resolves vLLM's own classes", ladder)
    _check(f"capability probes agree with the version table ({len(compat.PROBES)} probed)", probes)

    # ── manager ──
    def manager_class():
        cls = mgr_mod.ShmqCertusOffloadingManager
        assert issubclass(cls, base.OffloadingManager)
        assert not inspect.isabstract(cls), sorted(cls.__abstractmethods__)

    def manager_lifecycle():
        ring = FakeRing()
        m = mgr_mod.ShmqCertusOffloadingManager(ring, block_size_bytes=4096,
                                                events_enabled=True)
        with getattr(m, "lock", None) or _null():  # 0.33+: callers hold it
            rctx = m.on_new_request(ctx)
            assert isinstance(rctx, base.RequestOffloadingContext), type(rctx)
            res = m.lookup(keys[0], ctx)
            assert isinstance(res, base.LookupResult), type(res)
            # The scheduler's calls, as each version makes them.
            kw = {"trigger": StoreTrigger.ON_COMPUTE} if StoreTrigger else {}
            out = m.prepare_store(keys, ctx, **kw)
            assert isinstance(out, base.PrepareStoreOutput), type(out)
            assert out.keys_to_store == keys, out.keys_to_store
            if hasattr(out, "keys_to_retry"):
                assert out.keys_to_retry == [], out.keys_to_retry
            m.complete_store(keys, ctx, **kw, success=True)
            events = list(m.take_events())
            assert events and all(isinstance(e, base.OffloadingEvent) for e in events)
            if hasattr(base, "Medium"):
                assert all(isinstance(e.medium, base.Medium) for e in events)
            spec = m.prepare_load(keys[:1], ctx)
            assert isinstance(spec, base.LoadStoreSpec)
            m.complete_load(keys[:1], ctx)
            if StoreTrigger:
                out = m.prepare_store(keys[:1] + [b"\x09" * 36], ctx,
                                      trigger=StoreTrigger.ON_HANDOFF)
                m.complete_store(out.keys_to_store, ctx,
                                 trigger=StoreTrigger.ON_HANDOFF, success=False)
            m.on_request_finished(ctx)

    _check("manager subclasses OffloadingManager, no abstract method left", manager_class)
    _check("manager lifecycle with vLLM's ReqContext / StoreTrigger / dataclasses",
           manager_lifecycle)

    # ── worker ──
    worker_cls = handler.worker_class()

    def worker_class():
        assert issubclass(worker_cls, base.OffloadingWorker)
        assert not inspect.isabstract(worker_cls), sorted(worker_cls.__abstractmethods__)
        sig = inspect.signature(worker_cls.submit_load)
        sig.bind(None, 1, object(), object(), expedited=True)  # the 0.33+ sync-load call
        if hasattr(base.OffloadingWorker, "is_ready"):  # 0.35 async_init hooks
            assert worker_cls.is_ready is base.OffloadingWorker.is_ready
            assert worker_cls.start_deferred_setup is base.OffloadingWorker.start_deferred_setup

    _check("worker subclasses OffloadingWorker, accepts expedited", worker_class)

    def kv_caches(layout: str, num_layers=4, num_heads=2, num_blocks=64, page=512):
        """CanonicalKVCaches shaped as offloading/worker.py registers them: one
        (num_blocks, page) int8 tensor per layer, or (LHBNC, 0.35) per layer and head
        of page // num_heads rows set on the layer's storage."""
        tensors, refs, keep = [], [], []
        for _ in range(num_layers):
            if layout == "LHBNC":
                storage = torch.zeros(num_blocks * page, dtype=torch.int8)
                keep.append(storage)
                row = page // num_heads
                for h in range(num_heads):
                    t = torch.tensor([], dtype=torch.int8).set_(
                        storage.untyped_storage(), h * num_blocks * row,
                        (num_blocks, row), (row, 1))
                    tensors.append(base.CanonicalKVCacheTensor(tensor=t, page_size_bytes=row))
                    refs.append(base.CanonicalKVCacheRef(tensor_idx=len(tensors) - 1,
                                                         page_size_bytes=row))
            else:
                t = torch.zeros((num_blocks, page), dtype=torch.int8)
                tensors.append(base.CanonicalKVCacheTensor(tensor=t, page_size_bytes=page))
                refs.append(base.CanonicalKVCacheRef(tensor_idx=len(tensors) - 1,
                                                     page_size_bytes=page))
        return base.CanonicalKVCaches(tensors=tensors, group_data_refs=[refs]), keep

    def cudart_loads() -> bool:
        import ctypes

        try:
            ctypes.CDLL("libcudart.so")
            return True
        except OSError:
            return False

    def transfers(layout: str, bpc: int):
        def run():
            if bpc > 1 and not cudart_loads():
                return "skip"
            kv, _keep = kv_caches(layout)
            regions = compat.extract_gpu_ptrs(kv)
            ipcs = [KvCacheIpc(handle_bytes=bytes([65 + i % 26]) * 64, gpu_device_id=0,
                               stride_bytes=stride, base_delta=0)
                    for i, (_, stride) in enumerate(regions)]
            ring = FakeRing()
            ex = ThreadPoolExecutor(max_workers=1)
            w = worker_cls(ring, ipcs, sum(s for _, s in regions), ex,
                           blocks_per_chunk=bpc, tensor_bases=regions)
            if bpc > 1:
                w.allocate_scratch()
            ids, first = ([3, 7, 1], 0) if bpc == 1 else ([5, 6, 9], 1)
            n_keys = (len(ids) + first + bpc - 1) // bpc
            cspec = CertusLoadStoreSpec([BlockLocation(key=10 * (k + 1)) for k in range(n_keys)])
            gpu = base.GPULoadStoreSpec(np.array(ids, dtype=np.int64), [len(ids)], [first])
            sides = [gpu]
            if pointer_utils is not None:
                dp = pointer_utils.resolve_device_pointers(gpu, kv)
                assert compat.is_device_pointers(dp)
                assert compat.gpu_blocks_from_device_pointers(dp, regions) == (ids, first)
                sides.append(dp)
            calls = {}
            job = 0
            for op in ("store", "load"):
                for side in sides:
                    job += 1
                    before = len(ring.calls)
                    if op == "store":
                        ok = w.submit_store(job, side, cspec)
                    else:
                        ok = w.submit_load(job, cspec, side, expedited=True)
                    assert ok is True
                    w.wait({job})
                    (res,) = w.get_finished()
                    assert res.job_id == job and res.success, res
                    calls.setdefault(op, []).append(
                        [c for c in ring.calls[before:] if c[0] != "abort_store"])
            ex.shutdown()
            for op, per_side in calls.items():
                assert per_side[0], f"{op}: no ring calls"
                assert all(c == per_side[0] for c in per_side), \
                    f"{op}: DevicePointers sent other ring calls than the GPU spec"
        return run

    layouts = ["LBHNC"] + (["LHBNC"] if (major, minor) >= (0, 35) else [])
    for layout in layouts:
        for bpc in (1, 2):
            what = "GPULoadStoreSpec and DevicePointers" if pointer_utils else "GPULoadStoreSpec"
            _check(f"store+load, {layout}, blocks_per_chunk={bpc}: {what} give the same ring calls",
                   transfers(layout, bpc))

    # ── spec, from a real OffloadingConfig ──
    def spec():
        from vllm.v1.kv_offload.config import OffloadingConfig

        from certus_shmq_connector.spec import CertusShmqOffloadingSpec

        overrides = {
            "worker_kv_bytes_per_block": 4 * 512,
            "extra_config": {"spec_name": "CertusShmqOffloadingSpec",
                             "spec_module_path": "certus_shmq_connector.spec",
                             "shm_path": "/nonexistent/certus-shmq"},
            "tokens_per_block": 16, "tokens_per_hash": 16, "blocks_per_chunk": 1,
            "rank": 0, "world_size": 1, "local_world_size": 1, "group_id": 0,
            "layer_names": ("l0",), "kv_cache_layout": "LBHNC",
            "enable_kv_cache_events": True,
        }
        cfg = _build(OffloadingConfig, overrides)
        s = CertusShmqOffloadingSpec(cfg)
        assert isinstance(s, base.OffloadingSpec)
        assert not inspect.isabstract(CertusShmqOffloadingSpec)
        assert s._block_bytes == 4 * 512 and s._blocks_per_chunk == 1
        if compat.CAPS.kvcache_layout_field:
            assert s._kv_cache_layout == "LBHNC", s._kv_cache_layout
        if hasattr(s, "access_mode"):  # 0.35: read by the scheduler
            assert s.access_mode.can_read and s.access_mode.can_write
        if (major, minor) >= (0, 35):
            assert s.async_init is False

    _check("spec built from vLLM's OffloadingConfig", spec)

    width = max(len(n) for _, n, _ in _results)
    print(f"\nreal vLLM {version} ({src}), compat VERSION={compat.VERSION}")
    for status, name, err in _results:
        print(f"  {status:4}  {name.ljust(width)}  {err}")
    failed = sum(1 for s, _, _ in _results if s == "FAIL")
    print(f"{len(_results) - failed} passed or skipped, {failed} failed")
    return 1 if failed else 0


class _null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


if __name__ == "__main__":
    sys.exit(main())
