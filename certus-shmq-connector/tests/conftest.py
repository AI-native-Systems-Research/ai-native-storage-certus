# SPDX-License-Identifier: Apache-2.0
"""Install minimal fake ``vllm`` modules so the connector imports without vLLM.

The connector's manager/handler/spec/mediums import a handful of vLLM classes at
module load. vLLM is a heavy GPU dependency not present in unit-test CI, so we
register just-enough stand-ins here. These stubs mirror only the attributes the
connector actually touches; they are not a functional vLLM.

The fakes are produced by a per-version *factory* (``build_fake_vllm``) so a
future vLLM whose plugin surface diverges gets its shape encoded in ONE place,
alongside the ``compat.FEATURES`` entry that gates the connector's adaptation.
Today the four supported even versions (0.20/0.22/0.24/0.26) share the 0.20
shape for everything except engine flags (``needs_disable_hybrid_kv_cache_manager``,
which is a run-driver concern, not an import-surface one), so the factory
currently emits the same modules for every version — but the seam is here, keyed
off the same predicates the connector branches on, so the fakes and the adapters
cannot silently drift apart.
"""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field, make_dataclass
from typing import Any

# The even versions we produce fakes for. Mirrors compat.SUPPORTED_VERSIONS, but
# defined locally: compat imports vllm at module load, so it cannot be imported
# until AFTER a fake vllm is installed. Keep the two lists in sync (test_compat
# asserts they match).
SUPPORTED_VERSIONS: tuple[tuple[int, int], ...] = (
    (0, 20),
    (0, 22),
    (0, 23),
    (0, 24),
    (0, 26),
    (0, 29),
    (0, 30),
    (0, 34),
    (0, 35),
)


def _transfer_result_has_type(version: tuple[int, int]) -> bool:
    """Whether ``TransferResult`` carries the 5th ``transfer_type`` field.

    Mirrors ``compat.FEATURES['transfer_result_has_type']``. Duplicated here (not
    imported) for the load-order reason above; the fake's field set MUST track
    the real one so the ``make_transfer_result`` adapter is tested against the
    shape it will actually meet. 0.20/0.22/0.24 carry it; the 0.26 API rewrite
    dropped it (direction is explicit via submit_store/submit_load).
    """
    return version < (0, 26)


def _is_0_26(version: tuple[int, int]) -> bool:
    """Whether this version uses the 0.26 consolidated-``base`` rewrite (single
    OffloadingWorker, OffloadingConfig ctor, LookupResult enum, CanonicalKVCaches).
    Mirrors the ``worker_split_submit`` / ``spec_config_object`` predicates.
    0.29/0.30 share this rewrite era."""
    return version >= (0, 26)


def _kvcache_layout_field(version: tuple[int, int]) -> bool:
    """Whether ``OffloadingConfig`` carries the 0.30 ``kv_cache_layout`` field.
    Mirrors ``compat.FEATURES['kvcache_layout_field']`` (load-order duplication,
    like the other predicates here) so the fake config exposes exactly the shape
    ``compat.kv_cache_layout_name`` will read on this version."""
    return version >= (0, 30)


def _module(name: str) -> types.ModuleType:
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    return mod


def _purge_fake_vllm() -> None:
    """Remove any previously-installed fake vllm modules from sys.modules so a
    fresh factory build (a different version) is picked up on the next import."""
    for name in [n for n in sys.modules if n == "vllm" or n.startswith("vllm.")]:
        del sys.modules[name]


def build_fake_vllm(version: tuple[int, int] = (0, 20)) -> None:
    """Install fake ``vllm`` modules shaped for the given (major, minor) version.

    Idempotent per interpreter state: purges any prior fake first, so callers can
    rebuild for a different version between imports. Sets ``vllm.__version__`` so
    ``compat._detect_version`` resolves to ``version`` when reloaded.
    """
    _purge_fake_vllm()

    vllm = _module("vllm")
    vllm.__version__ = f"{version[0]}.{version[1]}.0"
    _module("vllm.config").VllmConfig = object
    _module("vllm.v1")
    _module("vllm.v1.kv_cache_interface").KVCacheConfig = object
    _module("vllm.v1.kv_offload")

    import numpy as np

    # ── classes shared by every version (only their MODULE LOCATION moves) ──

    OffloadKey = Any

    class LoadStoreSpec:  # noqa: D401 - stub
        pass

    @dataclass
    class OffloadingEvent:
        keys: list
        medium: str
        removed: bool

    @dataclass
    class PrepareStoreOutput:
        keys_to_store: list
        store_spec: Any
        evicted_keys: list
        # 0.35 added keys_to_retry with a default; a superset is harmless on
        # older versions because the connector never passes it.
        keys_to_retry: list = field(default_factory=list)

    class OffloadingManager:
        pass

    class GPULoadStoreSpec(LoadStoreSpec):
        # Mirror vLLM: block_ids stored as an np.int64 array. 0.26 added required
        # group_sizes/block_indices; the connector only reads .block_ids.
        def __init__(self, block_ids, group_sizes=None, block_indices=None):
            self.block_ids = np.array(block_ids, dtype=np.int64)
            self.group_sizes = group_sizes
            self.block_indices = block_indices

    # TransferResult's field set is version-varying: the ``transfer_type`` field
    # is present iff the matching FEATURES predicate says so, so the fake matches
    # exactly the shape make_transfer_result will construct on this version.
    tr_fields = [
        ("job_id", int),
        ("success", bool),
        ("transfer_size", int),
        ("transfer_time", float),
    ]
    if _transfer_result_has_type(version):
        tr_fields.append(("transfer_type", Any))
    TransferResult = make_dataclass("TransferResult", tr_fields)

    if _is_0_26(version):
        # ── 0.26 rewrite: everything consolidated into vllm.v1.kv_offload.base;
        # abstract/mediums/spec/worker.worker are GONE. ──
        base = _module("vllm.v1.kv_offload.base")
        config_mod = _module("vllm.v1.kv_offload.config")

        from enum import Enum, auto

        class Medium(Enum):
            CPU = auto()
            STORAGE = auto()

        class LookupResult(Enum):
            MISS = auto()
            HIT = auto()
            HIT_PENDING = auto()
            RETRY = auto()

        @dataclass
        class RequestOffloadingContext:
            policy: Any = None

        # OffloadingSpec base takes a single OffloadingConfig and exposes
        # extra_config (the connector reads server/slab_size_bytes from it).
        class OffloadingSpec:
            def __init__(self, config):
                self.config = config
                self.extra_config = getattr(config, "extra_config", {})

        # OffloadingWorker: the single-worker ABC. Not marked abstract in the
        # fake (the connector subclass provides every method anyway).
        class OffloadingWorker:
            def submit_store(self, job_id, src_spec, dst_spec):  # noqa: D401
                raise NotImplementedError

            def submit_load(self, job_id, src_spec, dst_spec):
                raise NotImplementedError

            def get_finished(self):
                raise NotImplementedError

            def wait(self, job_ids):
                raise NotImplementedError

        @dataclass
        class CanonicalKVCacheTensor:
            tensor: Any
            page_size_bytes: int

        @dataclass
        class CanonicalKVCaches:
            tensors: list
            group_data_refs: list

        # OffloadingConfig's field set is version-varying: 0.30 added
        # ``kv_cache_layout`` (resolved KVCacheLayout name), read by
        # compat.kv_cache_layout_name. Match the real shape per version so the
        # adapter is tested against what it will actually meet.
        oc_fields = [
            ("worker_kv_bytes_per_block", int),
            ("extra_config", Any),
        ]
        if _kvcache_layout_field(version):
            oc_fields.append(("kv_cache_layout", Any, field(default=None)))
        OffloadingConfig = make_dataclass("OffloadingConfig", oc_fields)

        for name, obj in {
            "OffloadKey": OffloadKey,
            "LoadStoreSpec": LoadStoreSpec,
            "OffloadingEvent": OffloadingEvent,
            "PrepareStoreOutput": PrepareStoreOutput,
            "OffloadingManager": OffloadingManager,
            "GPULoadStoreSpec": GPULoadStoreSpec,
            "OffloadingSpec": OffloadingSpec,
            "TransferResult": TransferResult,
            "OffloadingWorker": OffloadingWorker,
            "LookupResult": LookupResult,
            "RequestOffloadingContext": RequestOffloadingContext,
            "CanonicalKVCacheTensor": CanonicalKVCacheTensor,
            "CanonicalKVCaches": CanonicalKVCaches,
        }.items():
            setattr(base, name, obj)
        if version >= (0, 27):
            base.Medium = Medium
        if version >= (0, 35):
            # 0.35's step-end interface (vllm/v1/kv_offload/base.py@3b3ffc97), and
            # the CacheHitSource enum commit_hits maps keys to.
            @dataclass(frozen=True)
            class CompletedTransfer:
                keys: Any
                req_context: Any
                trigger: Any
                success: bool = True

            @dataclass(frozen=True)
            class StepEndContext:
                transfers: Any = ()

            @dataclass(frozen=True)
            class StepResult:
                pending: bool = False
                events: list = field(default_factory=list)
                stats: Any = None

            base.CompletedTransfer = CompletedTransfer
            base.StepEndContext = StepEndContext
            base.StepResult = StepResult

            class CacheHitSource(str, Enum):
                DEVICE = "device"
                HOST = "host"
                P2P = "p2p"
                DISK = "disk"
                EXTERNAL_UNSPECIFIED = "external_unspecified"

            _module("vllm.v1.metrics")
            _module("vllm.v1.metrics.cache_hit_source").CacheHitSource = CacheHitSource
        config_mod.OffloadingConfig = OffloadingConfig
    else:
        # ── ≤0.24 layout: split modules (abstract/mediums/spec/worker.worker).
        # 0.23 added an abstract on_new_request whose return type
        # RequestOffloadingContext lives in the consolidated ``base`` module, so
        # a partial base is provided from 0.23 for the lazy resolver to find. ──
        abstract = _module("vllm.v1.kv_offload.abstract")
        mediums = _module("vllm.v1.kv_offload.mediums")
        spec = _module("vllm.v1.kv_offload.spec")
        _module("vllm.v1.kv_offload.worker")
        worker = _module("vllm.v1.kv_offload.worker.worker")

        abstract.OffloadKey = OffloadKey
        abstract.LoadStoreSpec = LoadStoreSpec
        abstract.OffloadingEvent = OffloadingEvent
        abstract.PrepareStoreOutput = PrepareStoreOutput
        abstract.OffloadingManager = OffloadingManager
        mediums.GPULoadStoreSpec = GPULoadStoreSpec

        class OffloadingSpec:
            def __init__(self, *a, **k):
                pass

        spec.OffloadingSpec = OffloadingSpec

        class OffloadingHandler:
            pass

        worker.OffloadingHandler = OffloadingHandler
        worker.TransferResult = TransferResult
        worker.TransferSpec = tuple
        worker.TransferType = tuple

        if version >= (0, 24):
            base = _module("vllm.v1.kv_offload.base")

            @dataclass
            class RequestOffloadingContext:
                policy: Any = None

            base.RequestOffloadingContext = RequestOffloadingContext


# Auto-install the baseline (0.20) fakes at collection time so the version-blind
# tests (test_manager, test_handler) import cleanly. Parametrized tests that need
# a specific version rebuild via build_fake_vllm + importlib.reload(compat).
if "vllm" not in sys.modules:
    build_fake_vllm((0, 20))
