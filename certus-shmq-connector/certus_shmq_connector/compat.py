# SPDX-License-Identifier: Apache-2.0
"""vLLM version-compatibility shim — the single source of truth for the small,
version-varying surface the connector plugs into.

The connector talks to a separately-run certus-server over a stable protobuf
contract; the ONLY code that changes across vLLM versions is a thin adapter over
vLLM's evolving ``vllm.v1.kv_offload.*`` plugin API. That adapter lives here so
the rest of the package (``client.py``, ``gpu.py``, ``mediums.py``, the pb2
stubs, the RPC mapping in ``manager.py``) stays version-blind and single-source.

Three techniques, each handling a different kind of change:

1. **Version detection** (``VERSION``) + a **capability matrix** (``FEATURES`` ->
   frozen ``CAPS``). Code branches on named capabilities, never on raw version
   numbers scattered around. ``python -m certus_shmq_connector.compat`` prints the
   feature x version matrix so the mapping is inspectable / CI-assertable.
2. **Import ladder** — the ``vllm.v1.kv_offload.*`` imports are wrapped so a
   module *rename* in a future vLLM can be absorbed by adding an alternate path
   (a capability flag can't rescue an import whose path moved).
3. **Adapter functions** (``make_transfer_result``, ``extract_gpu_ptrs``,
   ``block_bytes_from_config``, ``gpu_block_ids``) the connector calls instead of
   touching vLLM's shapes directly. Each version branch lives in exactly one
   place.

Supported (built + smoke-tested) versions: 0.20, 0.22, 0.23, 0.24, 0.26, 0.29, 0.30, 0.34,
0.35.
Values in the matrix are seeded from the 0.20 baseline; each is confirmed or corrected
as the version walk builds and smoke-tests that release. Entries still awaiting
empirical confirmation on a given version are marked ``# TODO(verify @0.xx)``.

0.29/0.30 note: 0.30 was verified against real source (v0.30.1rc0-171-g2bc902eb0f).
The 0.26 "consolidated base" rewrite (single OffloadingWorker, OffloadingConfig ctor,
LookupResult enum, CanonicalKVCaches) still describes the connector's path on 0.29/0.30,
so the existing ``>= (0, 26)`` flags carry forward unchanged. The one genuinely-new
0.30 delta the connector can branch on is ``kvcache_layout_field`` (OffloadingConfig
gained ``kv_cache_layout``). The material 0.30 *tiering* changes (backpressure detector,
ParentManager, serve_external_requests(parent), kvcr tier) are NOT gated here because
this connector is a top-level OffloadingSpec, not a SecondaryTierManager — see
knowledge/contracts/vllm-offloading-interface-v030.yaml.

0.34 note: first written against vLLM main at 0fda86a35419 (1,043 commits past
v0.34.0rc0, an ancestor of v0.35.0) and re-checked against the v0.34.0 tag. Two deltas
reach the connector. The worker's ``submit_store`` / ``submit_load`` receive resolved
``DevicePointers`` instead of a ``GPULoadStoreSpec`` (``device_pointers_submit``, exact
at v0.34.0: v0.33.0 still passes the spec; ``gpu_blocks_from_device_pointers`` recovers
the block ids the transport sends). ``OffloadingManager.touch`` is gone from the base;
the scheduler had already stopped calling it at 0.31 (``manager_touch_called``), so
certus's LRU is refreshed only by lookups and loads. ``submit_load``'s ``expedited``
flag dates from 0.33 (``submit_load_expedited``).

0.35 note: verified against the v0.35.0 tag (4cc0dd4cb9). ``prepare_store`` /
``complete_store`` gain a REQUIRED keyword-only ``trigger: StoreTrigger`` (ON_COMPUTE /
ON_HANDOFF) that the scheduler always passes (``store_trigger_kwarg``); the manager's
superset signature (``*, trigger=None``) serves every version, and certus stores the
same bytes whatever the trigger. Everything else 0.35 adds has a base default the
connector inherits: ``PrepareStoreOutput.keys_to_retry`` (default empty: certus stores
all or nothing), ``OffloadingWorker.start_deferred_setup`` / ``is_ready`` (no deferred
setup), ``OffloadingSpec.async_init`` (False) and ``access_mode`` (from extra_config).
Many base dataclasses (``ReqContext``, ``TransferResult``, ``PrepareStoreOutput``,
``OffloadingEvent``...) became ``slots=True``; the connector sets no ad-hoc attributes
on them. With an LHBNC KV layout, 0.35's worker registers one canonical tensor per
attention head (``page // num_heads`` rows), so a block spans L*H regions; the
DevicePointers adapter and the transport handle that like any other region count.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version as _dist_version

# Versions we support as first-class, runnable rows.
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


# ── version detection ──────────────────────────────────────────────────────


def _parse(v: str) -> tuple[int, int] | None:
    """Parse a version string to a (major, minor) tuple, or None."""
    try:
        parts = v.strip().lstrip("v").split(".")
        return (int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        return None


def _detect_version() -> tuple[int, int]:
    """Resolve the running vLLM (major, minor).

    Order: explicit override env (used by unit tests to exercise each matrix
    row without real vLLM) -> installed distribution metadata -> the imported
    module's ``__version__`` (fakes set this) -> newest supported as a last
    resort so a detection miss defaults to the current target rather than the
    oldest behavior.
    """
    env = os.environ.get("CERTUS_VLLM_VERSION")
    if env and (parsed := _parse(env)):
        return parsed
    try:
        if parsed := _parse(_dist_version("vllm")):
            return parsed
    except PackageNotFoundError:
        pass
    mod = sys.modules.get("vllm")
    if mod is not None and (parsed := _parse(getattr(mod, "__version__", ""))):
        return parsed
    return SUPPORTED_VERSIONS[-1]


VERSION: tuple[int, int] = _detect_version()


# ── capability matrix ──────────────────────────────────────────────────────
#
# name -> predicate(version_tuple) -> bool. This dict IS the visible
# feature->version mapping. Add a row when a version introduces a difference the
# adapters must branch on; keep the predicate expressed as a version threshold.

FEATURES: dict[str, "callable"] = {
    # vLLM's OffloadingConnector scheduler passes a trailing ``req_context`` to
    # every ``OffloadingManager`` method (touch/lookup/prepare_*/complete_*).
    # ADDED in 0.22 — 0.20's scheduler called these without it. The manager
    # absorbs the difference with a superset signature (``req_context=None``
    # default), matching vLLM 0.22's exact arg order, so ONE signature serves
    # both eras. This flag records where the arg actually starts being passed;
    # it is declarative (the superset signature needs no runtime branch).
    "req_context_arg": lambda v: v >= (0, 22),  # verified @0.20 (absent), @0.22 (present)
    # ``TransferResult`` carries the 5th ``transfer_type`` field. Present on
    # 0.20/0.22/0.24; 0.26 DROPPED it (worker direction is explicit via
    # submit_store/submit_load, so the medium pair is no longer carried on the
    # result). ``make_transfer_result`` builds the 4-field shape when this is off.
    "transfer_result_has_type": lambda v: v < (0, 26),  # verified @0.20,0.22,0.24 (present), @0.26 (dropped)
    # ``get_handlers``/``get_worker`` receives an object exposing ``.tensors[i]``
    # (each ``.tensor`` + ``.page_size_bytes``). The ATTRIBUTE is present across the
    # whole range — but its length is a runtime KV-allocation property that changed:
    # measured 0.20/0.22 coalesce all layers into ONE tensor (stride = full block),
    # while 0.23+ split it per-layer (Llama-3: 32 tensors). ``extract_gpu_ptrs``
    # maps EACH tensor to its own IPC region (multi-region offload), so both the
    # single-tensor (N==1) and per-layer-split (N==32) layouts are handled — this
    # flag only gates the access pattern, not the layout. Verified @0.20,0.22
    # (len==1), @0.23,0.24,0.26 (len==32).
    "kv_caches_tensors_attr": lambda v: v >= (0, 20),
    # ``KVCacheConfig.kv_cache_groups[i]`` exposes ``.layer_names`` and
    # ``.kv_cache_spec.page_size_bytes``. True on 0.20; re-confirm per hop.
    "kv_cache_group_attrs": lambda v: v >= (0, 20),  # TODO(verify @0.22/0.24/0.26)
    # v0.26's OffloadingConnector requires the hybrid KV-cache manager to be
    # disabled on the engine (see run driver).
    "needs_disable_hybrid_kv_cache_manager": lambda v: v >= (0, 26),
    # 0.22+ auto-enables async scheduling by default for generation models, with
    # NO check for a kv_transfer/offloading connector (vllm/config/vllm.py). But
    # the OffloadingConnector's scheduler asserts strict per-request transfer
    # serialization (`assert not req_status.transfer_jobs` — "a load can only be
    # issued when no other jobs are pending"). Under async scheduling a request
    # is re-scheduled for a load while its store is still in flight, tripping
    # that assert and killing the engine (EngineDeadError). The run driver must
    # pass ``async_scheduling=False`` to opt out. 0.20 did not default it on, so
    # the flag (and the kwarg itself) only applies from 0.22.
    "needs_disable_async_scheduling": lambda v: v >= (0, 22),  # verified @0.22 (assert crash w/o it)
    # 0.23 added a new ABSTRACT method OffloadingManager.on_new_request(req_context)
    # -> RequestOffloadingContext(policy=...), called once when the scheduler first
    # sees a request. Without an implementation the manager is abstract and vLLM
    # can't instantiate it (TypeError at engine init). We return the default
    # BLOCK_LEVEL context (offload newly-computed blocks, skip prefix hits — which
    # matches our prepare_store Check filter). The return type first appears in the
    # consolidated ``base`` module at 0.23, so the manager builds it lazily via
    # ``new_request_offloading_context``; older bases neither declare nor call the
    # method. Declarative flag (the method is defined unconditionally; it is simply
    # never invoked before 0.23). Measured @0.23 (abstract in base.py) — the
    # abstract method landed at 0.23, NOT 0.24, so the threshold is (0, 23).
    "has_on_new_request": lambda v: v >= (0, 23),  # verified @0.23 (abstract; instantiation fails without it)
    # ── 0.26 offloading-API rewrite (four related breaks, all ≥0.26) ──
    # vLLM 0.26 rewrote vllm.v1.kv_offload.* ("experimental, subject to change").
    # The worker interface changed from a per-direction OffloadingHandler with
    # ``transfer_async(job_id, spec)`` (dispatched by (src_medium, dst_medium)
    # tuples from ``get_handlers``) to a SINGLE ``OffloadingWorker`` with explicit
    # ``submit_store(job_id, src, dst)`` / ``submit_load(job_id, src, dst)``,
    # returned by ``get_worker``. Verified @0.26 (ImportError: worker.worker gone).
    "worker_split_submit": lambda v: v >= (0, 26),
    # ``OffloadingSpec.__init__`` takes a single ``OffloadingConfig`` (exposing
    # ``worker_kv_bytes_per_block``, ``extra_config``, ``groups``, ``cache``)
    # instead of ``(vllm_config, kv_cache_config)``; the old base's
    # ``gpu_block_size`` / ``block_size_factor`` attributes are gone.
    "spec_config_object": lambda v: v >= (0, 26),
    # ``OffloadingManager.lookup`` returns a ``LookupResult`` enum
    # (MISS/HIT/HIT_PENDING/RETRY) rather than ``bool | None``.
    "lookup_returns_enum": lambda v: v >= (0, 26),
    # ``get_worker`` receives ``CanonicalKVCaches`` (a list of per-block
    # ``(num_blocks, page_size_bytes)`` int8 tensors + per-group refs) rather than
    # the raw kv_caches object ``get_handlers`` used to get.
    "canonical_kv_caches": lambda v: v >= (0, 26),
    # ── 0.29 / 0.30 ──
    # ``OffloadingConfig.kv_cache_layout`` (the resolved ``KVCacheLayout`` enum NAME,
    # e.g. "LBHNC", from ``vllm_config.cache_config.kv_cache_layout``) and a companion
    # ``canonical_layout: bool``. The ``kv_cache_layout_name`` adapter reads this off
    # the config when the flag is set and returns None otherwise. The floor was 0.30
    # (only 0.30 source was available); the ``kvcache_layout_field`` probe found the
    # field at v0.29.0 (vllm/v1/kv_offload/config.py), so it is 0.29. The material 0.30 *tiering*
    # deltas are intentionally NOT represented here (this connector is a top-level
    # OffloadingSpec, not a SecondaryTierManager) — see vllm-offloading-interface-v030.yaml.
    "kvcache_layout_field": lambda v: v >= (0, 29),  # verified @0.29.0, @0.30 (present); found by the probe
    # 0.29 (PR #51718) replaced the per-connector cross-layer opt-in with one
    # model-wide ``KVCacheLayout`` (LBHNC, BLHNC, ...), resolved from
    # VLLM_KV_CACHE_LAYOUT, else the connector class's
    # ``get_required_kvcache_layout()``, else the backends' default — and a
    # connector request no backend supports is dropped with a warning. Before
    # 0.29 that hook took legacy names ("HND"/"NHD") and block-outermost layouts
    # did not exist, so CERTUS_KV_CACHE_LAYOUT=BLHNC needs 0.29 or later.
    "kvcache_layout_enum": lambda v: v >= (0, 29),  # verified @0.30 (vllm/v1/kv_cache_layout.py)
    # 0.33 added ``expedited: bool = False`` to ``OffloadingWorker.submit_load``;
    # the scheduler's synchronous loads pass ``expedited=True`` by keyword. The
    # worker accepts it on every version (superset signature) and ignores it: loads
    # already start as soon as vLLM's stream passes their mark. Declarative.
    # Verified @0.32 (absent), @0.33 (offloading/worker.py passes it).
    "submit_load_expedited": lambda v: v >= (0, 33),
    # ── 0.34 ──
    # The worker's ``submit_store(job_id, device_ptrs, dst_spec)`` and
    # ``submit_load(job_id, src_spec, device_ptrs, expedited=False)`` receive
    # ``DevicePointers`` (pointer and size arrays per group x data_ref x block, plus
    # per-group block counts and logical block offsets) where 0.26-0.30 passed a
    # ``GPULoadStoreSpec``. The worker detects the shape at run time; this flag
    # records where it starts. Verified @0.33.0 (worker.py passes the spec),
    # @0.34.0 and @0.35.0 (resolve_device_pointers), so the floor is exact.
    "device_pointers_submit": lambda v: v >= (0, 34),
    # The OffloadingConnector scheduler calls ``OffloadingManager.touch`` on every
    # lookup pass up to 0.30; from 0.31 (upstream PR #51787) it never calls it, and
    # at 0.34 the method is gone from the base. Declarative: the manager keeps
    # ``touch`` for older versions, and from 0.31 its fused TouchCheck (LRU refresh
    # plus the lookup cache fill) does not run, so lookups go to the commit-group
    # Check. Verified @0.30.0 (3 calls in offloading/scheduler.py), @0.31.0,
    # @0.32.0, @0.33.0 (none; base still defines touch), @0.34.0, @0.35.0 (gone).
    "manager_touch_called": lambda v: v < (0, 31),
    # ── 0.35 ──
    # ``OffloadingManager.prepare_store(keys, req_context, *, trigger)`` and
    # ``complete_store(keys, req_context, *, trigger, success=True)`` take a
    # REQUIRED keyword-only ``StoreTrigger`` (ON_COMPUTE: the chunks are complete;
    # ON_HANDOFF: a recurrent state block about to be reused). The scheduler always
    # passes it by keyword. Declarative: the manager's superset signature takes
    # ``*, trigger=None`` on every version and certus stores the same way for both.
    # Verified @0.34.0 (absent), @0.35.0 (base.py, offloading/scheduler.py).
    "store_trigger_kwarg": lambda v: v >= (0, 35),
}


@dataclass(frozen=True)
class Caps:
    req_context_arg: bool
    transfer_result_has_type: bool
    kv_caches_tensors_attr: bool
    kv_cache_group_attrs: bool
    needs_disable_hybrid_kv_cache_manager: bool
    needs_disable_async_scheduling: bool
    has_on_new_request: bool
    worker_split_submit: bool
    spec_config_object: bool
    lookup_returns_enum: bool
    canonical_kv_caches: bool
    kvcache_layout_field: bool
    kvcache_layout_enum: bool
    submit_load_expedited: bool
    device_pointers_submit: bool
    manager_touch_called: bool
    store_trigger_kwarg: bool


def caps_for(v: tuple[int, int]) -> Caps:
    """Resolve the capability set for a given (major, minor) vLLM version."""
    return Caps(**{name: bool(pred(v)) for name, pred in FEATURES.items()})


# ── capability probes ──────────────────────────────────────────────────────
#
# Gate on what the installed vLLM HAS, not on its version number. Each probe
# inspects the real interface (a parameter, method, field or class) or, for
# behavior, the scheduler source that creates it, and returns True / False, or
# None when it cannot tell. CAPS takes the probe's answer; FEATURES (the version
# table) is only the fallback for a probe that returns None, and the source of
# every flag when there is no real vLLM to probe (unit tests' fakes, the matrix
# printer) or CERTUS_VLLM_VERSION pins a row. A probe that disagrees with the
# table is logged once: that is how a new vLLM release announces itself.
#
# Not probed (no interface marks them), so always from the table:
#   kv_caches_tensors_attr, kv_cache_group_attrs   runtime object shape (true on
#       every supported version)
#   needs_disable_hybrid_kv_cache_manager, needs_disable_async_scheduling
#       engine requirements with no marker in vLLM's source (the async-scheduling
#       assert only appears at 0.30; the requirement dates from 0.22)


def _sig_has(fn, param: str) -> bool:
    import inspect

    return param in inspect.signature(fn).parameters


def _module_attr(modpath: str, name: str):
    import importlib

    return getattr(importlib.import_module(modpath), name, None)


def _module_exists(modpath: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(modpath) is not None
    except (ImportError, ValueError):
        return False


def _dataclass_fields(cls) -> set[str]:
    import dataclasses

    if dataclasses.is_dataclass(cls):
        return {f.name for f in dataclasses.fields(cls)}
    return set(getattr(cls, "__annotations__", {}))


# The OffloadingConnector's scheduler module, newest location first.
_SCHEDULER_MODULES = (
    "vllm.distributed.kv_transfer.kv_connector.v1.offloading.scheduler",  # 0.26+
    "vllm.distributed.kv_transfer.kv_connector.v1.offloading_connector",  # <=0.24
)


def _scheduler_source() -> str | None:
    """The offloading scheduler's source text, read from its files (no import).
    Every candidate that exists is read: from 0.26 ``offloading_connector`` is a
    re-export shim and the scheduler is ``offloading.scheduler``, so stopping at
    the first file found would search the shim alone."""
    import importlib.util

    sources = []
    for modpath in _SCHEDULER_MODULES:
        try:
            spec = importlib.util.find_spec(modpath)
        except (ImportError, ValueError):
            continue
        if spec is not None and spec.origin and os.path.isfile(spec.origin):
            with open(spec.origin, encoding="utf-8") as f:
                sources.append(f.read())
    return "\n".join(sources) if sources else None


def _probe_touch_called():
    src = _scheduler_source()
    return None if src is None else "self.manager.touch(" in src


_B = "vllm.v1.kv_offload.base"
PROBES: dict[str, "callable"] = {
    "req_context_arg": lambda: _sig_has(_load_vllm_symbols()["OffloadingManager"].lookup, "req_context"),
    "transfer_result_has_type": lambda: "transfer_type" in _dataclass_fields(_load_vllm_symbols()["TransferResult"]),
    "has_on_new_request": lambda: hasattr(_load_vllm_symbols()["OffloadingManager"], "on_new_request"),
    "worker_split_submit": lambda: hasattr(_module_attr(_B, "OffloadingWorker"), "submit_load"),
    "spec_config_object": lambda: not _sig_has(_load_vllm_symbols()["OffloadingSpec"].__init__, "kv_cache_config"),
    "lookup_returns_enum": lambda: _module_attr(_B, "LookupResult") is not None,
    "canonical_kv_caches": lambda: _module_attr(_B, "CanonicalKVCaches") is not None,
    "kvcache_layout_field": lambda: "kv_cache_layout"
    in _dataclass_fields(_module_attr("vllm.v1.kv_offload.config", "OffloadingConfig") or object),
    "kvcache_layout_enum": lambda: _module_exists("vllm.v1.kv_cache_layout"),
    "submit_load_expedited": lambda: (w := _module_attr(_B, "OffloadingWorker")) is not None
    and _sig_has(w.submit_load, "expedited"),
    "device_pointers_submit": lambda: _module_attr(_B, "DevicePointers") is not None,
    "manager_touch_called": _probe_touch_called,
    "store_trigger_kwarg": lambda: _sig_has(_load_vllm_symbols()["OffloadingManager"].prepare_store, "trigger"),
}


# Flags with no probe (see the list at the top of this section); always from the
# table. Every FEATURES name is in PROBES or here (tests assert it).
UNPROBED = frozenset({
    "kv_caches_tensors_attr",
    "kv_cache_group_attrs",
    "needs_disable_hybrid_kv_cache_manager",
    "needs_disable_async_scheduling",
})


def probe_caps() -> dict[str, bool | None]:
    """Probe each capability against the importable vLLM. None = could not tell
    (no probe for it, or the probe failed)."""
    out: dict[str, bool | None] = {}
    for name in FEATURES:
        probe = PROBES.get(name)
        try:
            out[name] = None if probe is None else bool(probe())
        except Exception:  # noqa: BLE001 - an unanswerable probe falls back to the table
            out[name] = None
    return out


def _real_vllm_installed() -> bool:
    try:
        _dist_version("vllm")
        return True
    except PackageNotFoundError:
        return False


# Where each CAPS flag came from: "probe", "table" (probe returned None) or
# "table-only" (not probing: fakes, matrix printer, or CERTUS_VLLM_VERSION).
CAPS_SOURCE: dict[str, str] = {}


def detect_caps(v: tuple[int, int] = VERSION, *, probe: bool | None = None) -> Caps:
    """The capability set the connector runs with: probed from the installed vLLM,
    falling back per flag to the version table (see the probes section above)."""
    table = caps_for(v)
    if probe is None:
        probe = _real_vllm_installed() and not os.environ.get("CERTUS_VLLM_VERSION")
    CAPS_SOURCE.clear()
    if not probe:
        CAPS_SOURCE.update(dict.fromkeys(FEATURES, "table-only"))
        return table
    values = {}
    for name, found in probe_caps().items():
        expected = getattr(table, name)
        if found is None:
            values[name], CAPS_SOURCE[name] = expected, "table"
            continue
        values[name], CAPS_SOURCE[name] = found, "probe"
        if found != expected:
            import logging

            logging.getLogger(__name__).warning(
                "certus-shmq-connector: capability %s probed %s on vLLM %d.%d, but the "
                "version table says %s; using the probe. Update FEATURES in compat.py.",
                name, found, v[0], v[1], expected,
            )
    return Caps(**values)


# CAPS itself is resolved at the end of this module, once the import ladder the
# probes use is defined.


# ── import ladder (lazy) ─────────────────────────────────────────────────────
#
# The vLLM symbols the connector needs, imported on first access and re-exported.
# Each block is a try/except ladder: today only the 0.20-era path is known, so
# the except arm raises a clear error naming the running version. When a future
# vLLM relocates a module, add its path as an earlier ``try`` arm — nothing else
# in the package changes.
#
# The import is LAZY (deferred until a symbol is first accessed) rather than run
# at module load, so the pure matrix machinery above (VERSION / FEATURES / CAPS /
# render_matrix) is usable without a functioning vLLM — e.g.
# ``python -m certus_shmq_connector.compat`` prints the matrix on a plain laptop,
# and CI can assert it. The loud import-failure behavior is preserved: it fires
# on the first real symbol use (``from .compat import OffloadingSpec`` etc.),
# which is exactly when a moved API path must be surfaced.

_VLLM_SYMBOLS: dict[str, object] = {}


def _import_error(what: str, exc: Exception) -> ImportError:
    return ImportError(
        f"certus-shmq-connector: could not import {what} for vLLM {VERSION[0]}.{VERSION[1]} "
        f"({exc}). The vllm.v1.kv_offload API path may have moved in this version — "
        f"add the new path to the import ladder in compat.py."
    )


# The import ladder, made data. Each symbol maps to an ordered tuple of candidate
# module paths; the resolver tries them in order and uses the first that provides
# the symbol. A module *rename* across a vLLM version is absorbed by prepending
# the new path here — nothing else in the package changes. This IS the visible
# record of where each symbol lives per version.
#
# Verified relocations:
#   0.20  — LoadStoreSpec/OffloadingEvent/OffloadingManager/OffloadKey/
#           PrepareStoreOutput in ``vllm.v1.kv_offload.abstract``; GPULoadStoreSpec
#           in ``.mediums``; OffloadingSpec in ``.spec``.
#   0.22  — all of the above consolidated into ``vllm.v1.kv_offload.base``
#           (``abstract``/``mediums``/``spec`` modules removed). ``worker.worker``
#           unchanged. Confirmed empirically against the v0.22.0 image.
#   0.26  — offloading-API rewrite. ``TransferResult`` moved into ``base`` too;
#           the worker base class became ``OffloadingWorker`` (in ``base``) and
#           ``worker.worker`` was removed, so ``OffloadingHandler`` no longer
#           exists — it is resolved via ``worker_base_class()`` (which also serves
#           the ≤0.24 ``OffloadingHandler``) rather than the mandatory ladder,
#           because a symbol that is absent on some supported version cannot live
#           here (``_load_vllm_symbols`` resolves the whole dict at once).
#           ``TransferSpec`` (a ≤0.24 type-only alias) is likewise not resolved
#           here; it is only used as a string annotation.
_SYMBOL_PATHS: dict[str, tuple[str, ...]] = {
    "LoadStoreSpec": ("vllm.v1.kv_offload.base", "vllm.v1.kv_offload.abstract"),
    "OffloadingEvent": ("vllm.v1.kv_offload.base", "vllm.v1.kv_offload.abstract"),
    "OffloadingManager": ("vllm.v1.kv_offload.base", "vllm.v1.kv_offload.abstract"),
    "OffloadKey": ("vllm.v1.kv_offload.base", "vllm.v1.kv_offload.abstract"),
    "PrepareStoreOutput": ("vllm.v1.kv_offload.base", "vllm.v1.kv_offload.abstract"),
    "GPULoadStoreSpec": ("vllm.v1.kv_offload.base", "vllm.v1.kv_offload.mediums"),
    "OffloadingSpec": ("vllm.v1.kv_offload.base", "vllm.v1.kv_offload.spec"),
    "TransferResult": (
        "vllm.v1.kv_offload.base",  # 0.26
        "vllm.v1.kv_offload.worker.worker",  # <=0.24
    ),
}

# Symbols whose module path has been stable across every supported version.
_CONFIG_PATHS: dict[str, str] = {
    "VllmConfig": "vllm.config",
    "KVCacheConfig": "vllm.v1.kv_cache_interface",
}


def _load_vllm_symbols() -> dict[str, object]:
    """Resolve and cache the vLLM plugin symbols. Idempotent; raises a clear
    ImportError (naming the running version) if a symbol's module path has moved
    beyond every candidate in ``_SYMBOL_PATHS``."""
    if _VLLM_SYMBOLS:
        return _VLLM_SYMBOLS

    import importlib

    resolved: dict[str, object] = {}

    for sym, modpath in _CONFIG_PATHS.items():
        try:
            resolved[sym] = getattr(importlib.import_module(modpath), sym)
        except Exception as _e:  # noqa: BLE001
            raise _import_error(f"{sym} (from {modpath})", _e)

    for sym, candidates in _SYMBOL_PATHS.items():
        last_exc: Exception | None = None
        for modpath in candidates:
            try:
                resolved[sym] = getattr(importlib.import_module(modpath), sym)
                break
            except (ImportError, AttributeError) as _e:
                last_exc = _e
        else:
            raise _import_error(
                f"{sym} (tried: {', '.join(candidates)})",
                last_exc or ImportError(sym),
            )

    _VLLM_SYMBOLS.update(resolved)
    return _VLLM_SYMBOLS


# PEP 562: resolve the re-exported vLLM symbols on first attribute access, so
# ``from .compat import OffloadingSpec`` and ``compat.TransferResult`` work while
# the pure matrix stays importable without vLLM.
def __getattr__(name: str):
    if name in _VLLM_LAZY_NAMES:
        return _load_vllm_symbols()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_VLLM_LAZY_NAMES = frozenset(
    [
        "VllmConfig",
        "KVCacheConfig",
        "LoadStoreSpec",
        "OffloadingEvent",
        "OffloadingManager",
        "OffloadKey",
        "PrepareStoreOutput",
        "GPULoadStoreSpec",
        "OffloadingSpec",
        "TransferResult",
    ]
)


__all__ = [
    "VERSION",
    "CAPS",
    "FEATURES",
    "SUPPORTED_VERSIONS",
    "caps_for",
    "detect_caps",
    "probe_caps",
    "PROBES",
    "UNPROBED",
    "CAPS_SOURCE",
    "VllmConfig",
    "KVCacheConfig",
    "LoadStoreSpec",
    "OffloadingEvent",
    "OffloadingManager",
    "OffloadKey",
    "PrepareStoreOutput",
    "GPULoadStoreSpec",
    "OffloadingSpec",
    "TransferResult",
    "make_transfer_result",
    "extract_gpu_ptrs",
    "block_bytes_from_config",
    "block_bytes_from_offloading_config",
    "kv_cache_layout_name",
    "gpu_block_ids",
    "gpu_blocks_from_device_pointers",
    "is_device_pointers",
    "new_request_offloading_context",
    "lookup_result",
    "worker_base_class",
]


# ── adapters ───────────────────────────────────────────────────────────────


def make_transfer_result(
    job_id: int,
    success: bool,
    transfer_size: int,
    transfer_time: float,
    transfer_type,
) -> "TransferResult":
    """Build a vLLM ``TransferResult``, absorbing field add/remove across versions.

    Constructed by keyword so field *reordering* never breaks; ``CAPS`` gates the
    presence of the ``transfer_type`` field for versions that drop/rename it.
    """
    TransferResult = _load_vllm_symbols()["TransferResult"]
    if CAPS.transfer_result_has_type:
        return TransferResult(
            job_id=job_id,
            success=success,
            transfer_size=transfer_size,
            transfer_time=transfer_time,
            transfer_type=transfer_type,
        )
    return TransferResult(
        job_id=job_id,
        success=success,
        transfer_size=transfer_size,
        transfer_time=transfer_time,
    )


def _lazy_base_attr(name: str):
    """Resolve a symbol from ``vllm.v1.kv_offload.base`` on demand.

    Used for 0.26-only types (``OffloadingWorker``, ``LookupResult``,
    ``RequestOffloadingContext``) that must NOT sit in the mandatory
    ``_SYMBOL_PATHS`` ladder — that resolves the whole dict at once, so a symbol
    absent on an older supported version would break resolution there. These are
    only ever touched on the versions that have them.
    """
    import importlib

    try:
        return getattr(importlib.import_module("vllm.v1.kv_offload.base"), name)
    except (ImportError, AttributeError) as _e:
        raise _import_error(f"{name} (from vllm.v1.kv_offload.base)", _e)


def offload_event_medium():
    """Medium to put on an ``OffloadingEvent``.

    vLLM 0.27+ exports a ``Medium`` enum and its event tracker indexes a dict
    holding only ``Medium.CPU`` / ``Medium.STORAGE`` — any other value raises
    ``KeyError``. Feature-detected (not version-gated) because 0.27/0.28 are
    run without being in ``SUPPORTED_VERSIONS``. On <=0.26 ``medium`` is a plain
    string; ``"STORAGE"`` matches what later releases report.

    ``CERTUS_EVENT_MEDIUM=cpu`` reports ``CPU`` instead, for llm-d's
    p2p-source-producer, which counts only the ``cpu`` tier as one a peer can
    pull from (peer-selection.md, milestone 3). Accurate when the event is sent:
    a store always lands in certus's memory tier, which is host DRAM. It goes
    stale on demotion -- certus sends no event when it moves a block to SSD,
    since the block stays fetchable -- so a router counts SSD-resident blocks as
    CPU. And it cannot be told apart from vLLM's own CPU offload tier, should a
    deployment run one beside certus.
    """
    import importlib

    want = os.environ.get("CERTUS_EVENT_MEDIUM", "storage").strip().upper()
    if want not in ("STORAGE", "CPU"):
        raise ValueError(f"CERTUS_EVENT_MEDIUM={want!r}: expected storage or cpu")
    try:
        base = importlib.import_module("vllm.v1.kv_offload.base")
    except ImportError:
        return want
    medium = getattr(base, "Medium", None)
    if medium is not None:
        return getattr(medium, want)
    return want


def kv_events_enabled(*sources) -> bool:
    """True if any source (spec, config, vllm_config) has
    ``kv_events_config.enable_kv_cache_events`` set. Absent on old bases -> False."""
    for src in sources:
        cfg = getattr(src, "kv_events_config", None)
        if cfg is not None and getattr(cfg, "enable_kv_cache_events", False):
            return True
        inner = getattr(src, "vllm_config", None)
        if inner is not None and inner is not src:
            cfg = getattr(inner, "kv_events_config", None)
            if cfg is not None and getattr(cfg, "enable_kv_cache_events", False):
                return True
    return False


def extract_gpu_ptrs(kv_caches) -> list[tuple[int, int]]:
    """(base pointer, per-block stride bytes) for EACH KV-cache tensor.

    The per-block stride is ``stride(0)`` of each block tensor, in bytes. This is
    the single highest-risk silent-break point across vLLM versions — a new
    attention/cache backend can change the shape — so it is isolated here.

    Measured 2026-07-30: vLLM 0.20/0.22 present ONE coalesced tensor (all layers,
    stride = full 2 MiB block); 0.23+ split the KV cache into N per-layer tensors
    (Llama-3-8B: 32 x ``(num_blocks, 65536)`` int8), each a SEPARATE allocation
    with its own ``data_ptr``. We return one ``(ptr, stride)`` per tensor: the
    caller opens one IPC handle per region and the block is stored/loaded as N
    colocated regions in one slot. A single-tensor layout is simply ``N == 1`` —
    there is no version branch here, only a per-tensor loop.

    Two object shapes expose the same per-tensor layout:

    * **0.26+ ``CanonicalKVCaches``** (``CAPS.canonical_kv_caches``): a list of
      unique block tensors, each ``(num_blocks, page_size_bytes)`` int8, plus
      per-group refs.
    * **≤0.24** (``CAPS.kv_caches_tensors_attr``): the object ``get_handlers``
      receives exposes the same ``.tensors[i].tensor`` layout.
    """
    if CAPS.canonical_kv_caches:
        tensors = kv_caches.tensors
        shapes = [
            (tuple(t.tensor.shape), int(t.page_size_bytes)) for t in tensors
        ]
        print(
            f"[certus-shmq] CanonicalKVCaches: {len(tensors)} tensor(s); "
            f"(shape, page_size_bytes)={shapes}; "
            f"groups={len(kv_caches.group_data_refs)}",
            flush=True,
        )
        # One IPC region per canonical tensor; the server lands the N regions
        # colocated in a single N*page slot. A single-tensor layout is N == 1.
        regions: list[tuple[int, int]] = []
        for t in tensors:
            tensor = t.tensor
            stride_bytes = tensor.stride(0) * tensor.element_size()
            regions.append((tensor.data_ptr(), stride_bytes))
        return regions
    if CAPS.kv_caches_tensors_attr:
        # ≤0.24 shares the CanonicalKVCaches-style ``.tensors`` layout. Measured
        # 2026-07-30: 0.20/0.22 present ONE coalesced tensor (all layers, stride =
        # full 2 MiB block); 0.23/0.24 split the KV cache into per-layer tensors
        # (Llama-3: 32 x (num_blocks, 65536) int8). We export one IPC region per
        # tensor and the server lands the N regions colocated in a single N*page
        # slot — no truncation to layer 0, no version branch (N == 1 for 0.20/0.22).
        tensors = kv_caches.tensors
        shapes = [
            (tuple(t.tensor.shape), int(t.page_size_bytes)) for t in tensors
        ]
        print(
            f"[certus-shmq] KV tensors: {len(tensors)} tensor(s); "
            f"(shape, page_size_bytes)={shapes}; "
            f"groups={len(kv_caches.group_data_refs)}",
            flush=True,
        )
        regions = []
        for t in tensors:
            tensor = t.tensor
            stride_bytes = tensor.stride(0) * tensor.element_size()
            regions.append((tensor.data_ptr(), stride_bytes))
        return regions
    raise NotImplementedError(
        f"certus-shmq-connector: KV-cache tensor layout for vLLM {VERSION[0]}.{VERSION[1]} "
        f"is not yet mapped in compat.extract_gpu_ptrs. Inspect the object passed to "
        f"OffloadingSpec.get_handlers on this version and add a branch."
    )


def block_bytes_from_config(kv_cache_config, block_size_factor: int) -> int | None:
    """True offloaded per-block size in bytes, derived from the KV-cache config
    (available to both the scheduler and worker roles, unlike the GPU tensor).

    = per-GPU-block ``page_size_bytes`` * ``num_layers`` * ``block_size_factor``.
    The connector offloads one GPU block across ALL layers in the group per key
    (the KV tensor's ``stride(0)`` spans every layer). Returns None if the config
    can't be read (caller falls back to ``slab_size_bytes``).
    """
    if not CAPS.kv_cache_group_attrs:
        raise NotImplementedError(
            f"certus-shmq-connector: KVCacheConfig group layout for vLLM "
            f"{VERSION[0]}.{VERSION[1]} is not yet mapped in "
            f"compat.block_bytes_from_config. Add a branch for this version."
        )
    try:
        groups = kv_cache_config.kv_cache_groups
        if len(groups) != 1:
            return None
        num_layers = len(groups[0].layer_names)
        page = int(groups[0].kv_cache_spec.page_size_bytes)
        block_bytes = page * num_layers * block_size_factor
        print(
            f"[certus-shmq] per-block Reserve size from KV-cache config: "
            f"page_size_bytes={page} * num_layers={num_layers} * "
            f"block_size_factor={block_size_factor} = {block_bytes} bytes",
            flush=True,
        )
        return block_bytes
    except Exception as e:  # noqa: BLE001 - fall back to slab_size_bytes
        print(
            f"[certus-shmq] WARNING: could not derive per-block size from "
            f"KV-cache config ({e}); falling back to slab_size_bytes. If it is "
            f"smaller than the real block, stores will fail their D2H bounds check.",
            flush=True,
        )
        return None


def gpu_block_ids(load_store_spec) -> list[int]:
    """Ordered GPU block ids from a ``GPULoadStoreSpec``. Isolated so a change to
    how vLLM stores block ids (np array vs list, attribute name) lives in one place."""
    return [int(b) for b in load_store_spec.block_ids]


def gpu_first_block_index(load_store_spec) -> int:
    """Index in the request of the first GPU block in a single-group
    ``GPULoadStoreSpec`` (0.26+ ``block_indices[0]``); 0 when the spec carries
    none. With offload blocks larger than the GPU block, a load can start inside
    its first offloaded block, at ``index % blocks_per_chunk``."""
    indices = getattr(load_store_spec, "block_indices", None)
    if indices is None or len(indices) == 0:
        return 0
    sizes = getattr(load_store_spec, "group_sizes", None)
    if sizes is not None and len(sizes) > 1:
        raise ValueError(
            f"Certus shmq connector supports one KV cache group; got {len(sizes)}"
        )
    return int(indices[0])


def is_device_pointers(spec) -> bool:
    """True if ``spec`` is a 0.34+ ``DevicePointers`` rather than a
    ``GPULoadStoreSpec``. Detected by shape, so a worker built on one version is
    not mis-routed by a version-detection miss."""
    return hasattr(spec, "ptrs") and hasattr(spec, "group_block_counts")


def gpu_blocks_from_device_pointers(
    device_ptrs, tensor_bases: list[tuple[int, int]]
) -> tuple[list[int], int]:
    """GPU block ids and the first block's index in the request, from 0.34+
    ``DevicePointers``.

    vLLM 0.34 resolves a transfer's GPU side to device pointers before the worker
    sees it (``pointer_utils.resolve_device_pointers``: ``base + block_id *
    row_stride`` per data_ref). The connector's transport addresses GPU memory as a
    block id against each region's IPC handle, so the ids are recovered here: the
    pointers of each data_ref are matched to the KV tensor (``tensor_bases``: the
    ``(data_ptr, stride_bytes)`` pairs ``extract_gpu_ptrs`` returned) whose rows
    hold them, and divided out by its stride. Every data_ref must give the same
    ids, since one block spans all of them.

    Vectorized: it runs on vLLM's step path, once per transfer, over blocks x
    data_refs pointers (32 layers, or L*H with 0.35's per-head LHBNC tensors).

    Returns ``(block_ids, first_block_index)``, the shapes ``gpu_block_ids`` and
    ``gpu_first_block_index`` return for a ``GPULoadStoreSpec``.
    """
    import numpy as np

    counts = [int(c) for c in device_ptrs.group_block_counts]
    nonempty = [i for i, c in enumerate(counts) if c]
    if len(nonempty) > 1:
        raise ValueError(
            f"Certus shmq connector supports one KV cache group; got {len(nonempty)} non-empty"
        )
    if not nonempty:
        return [], 0
    group = nonempty[0]
    n = counts[group]
    refs = [int(r) for r in device_ptrs.group_data_ref_counts]
    n_refs = refs[group]
    offset = sum(c * r for c, r in zip(counts[:group], refs[:group]))
    all_ptrs = np.asarray(device_ptrs.ptrs, dtype=np.uint64)
    ptrs = all_ptrs[offset : offset + n * n_refs]
    if ptrs.size != n * n_refs:
        raise ValueError(
            f"DevicePointers holds {all_ptrs.size} pointers; group {group} needs "
            f"{offset + n * n_refs}"
        )
    first = int(device_ptrs.block_indices[group]) if len(device_ptrs.block_indices) else 0
    if n_refs == 0:
        return [], first
    # One row per data_ref, one column per block.
    grid = ptrs.reshape(n_refs, n)
    bases, strides = _tensors_for_pointers(grid[:, 0], tensor_bases)
    below = grid < bases[:, None]
    delta = grid - bases[:, None]  # wraps where ``below``; those are refused first
    bad = below | (delta % strides[:, None] != 0)
    if bad.any():
        r, c = (int(x) for x in np.argwhere(bad)[0])
        raise ValueError(
            f"device pointer {int(grid[r, c]):#x} is not a block row of the KV tensor "
            f"at {int(bases[r]):#x} (stride {int(strides[r])})"
        )
    ids = delta // strides[:, None]
    if n_refs > 1:
        differ = (ids != ids[0]).any(axis=1)
        if differ.any():
            r = int(np.argmax(differ))
            raise ValueError(
                f"data_ref {r} of group {group} addresses other blocks than data_ref 0"
            )
    return [int(b) for b in ids[0].tolist()], first


def _tensors_for_pointers(ptrs, tensor_bases: list[tuple[int, int]]):
    """Per pointer, the ``(data_ptr, stride_bytes)`` of the KV tensor whose rows
    hold it: the one with the highest base at or below it. Returned as two uint64
    arrays aligned with ``ptrs``."""
    import numpy as np

    if not tensor_bases:
        raise ValueError(f"device pointer {int(ptrs[0]):#x} lies below every KV tensor")
    order = sorted((int(b), int(s)) for b, s in tensor_bases)
    sorted_bases = np.array([b for b, _ in order], dtype=np.uint64)
    sorted_strides = np.array([s for _, s in order], dtype=np.int64)
    idx = np.searchsorted(sorted_bases, ptrs, side="right") - 1
    if (idx < 0).any():
        p = int(ptrs[int(np.argmax(idx < 0))])
        raise ValueError(f"device pointer {p:#x} lies below every KV tensor")
    strides = sorted_strides[idx]
    if (strides <= 0).any():
        p = int(ptrs[int(np.argmax(strides <= 0))])
        raise ValueError(f"device pointer {p:#x} lies below every KV tensor")
    return sorted_bases[idx], strides.astype(np.uint64)


def new_request_offloading_context():
    """Default per-request offloading context for ``OffloadingManager.on_new_request``
    (0.24+). Returns ``RequestOffloadingContext()`` — the BLOCK_LEVEL policy: offload
    newly-computed blocks and skip prefix hits, which matches the connector's Check
    filter in ``prepare_store``.

    Resolved lazily (not via the mandatory ``_SYMBOL_PATHS`` ladder) because the type
    only exists on 0.24+; loading it there would break symbol resolution on 0.20/0.22.
    Only ever called on ``CAPS.has_on_new_request`` versions.
    """
    return _lazy_base_attr("RequestOffloadingContext")()


def lookup_result(exists: bool):
    """Return the shape ``OffloadingManager.lookup`` must yield for this version.

    * **0.26+** (``CAPS.lookup_returns_enum``): a ``LookupResult`` enum —
      ``HIT`` when the key is present, ``MISS`` otherwise.
    * **≤0.24**: a plain ``bool``.
    """
    if CAPS.lookup_returns_enum:
        LookupResult = _lazy_base_attr("LookupResult")
        return LookupResult.HIT if exists else LookupResult.MISS
    return bool(exists)


def lookup_result_pending():
    """Return ``HIT_PENDING`` on 0.26+, or ``True`` on ≤0.24.

    Used when a block is in-flight (store submitted but not yet committed).
    The scheduler defers the request and re-polls on the next step.
    """
    if CAPS.lookup_returns_enum:
        LookupResult = _lazy_base_attr("LookupResult")
        return LookupResult.HIT_PENDING
    return True


def block_bytes_from_offloading_config(config) -> int:
    """Per-block offload size in bytes on 0.26, read straight off the
    ``OffloadingConfig``.

    0.26 exposes ``worker_kv_bytes_per_block`` directly (the full per-block bytes
    across all layers in the group), so the connector no longer has to reconstruct
    it from ``KVCacheConfig`` groups the way ``block_bytes_from_config`` does for
    ≤0.24. Used to size the certus-server Reserve and cross-checked against the
    canonical tensor's ``stride(0)`` at ``get_worker`` time.
    """
    block_bytes = int(config.worker_kv_bytes_per_block)
    print(
        f"[certus-shmq] per-block Reserve size from OffloadingConfig: "
        f"worker_kv_bytes_per_block = {block_bytes} bytes",
        flush=True,
    )
    return block_bytes


def kv_cache_layout_name(config) -> str | None:
    """Resolved KV-cache layout name from the ``OffloadingConfig`` (0.30+).

    * **0.30+** (``CAPS.kvcache_layout_field``): returns
      ``config.kv_cache_layout`` — the resolved ``KVCacheLayout`` enum NAME
      (e.g. ``"LBHNC"``) or ``None`` when vLLM did not pin one.
    * **≤0.29**: the field does not exist on the config, so returns ``None``
      without touching it (the connector offloads raw per-block bytes and does
      not reinterpret layout, so ``None`` simply means "layout not recorded").

    Isolated here so that if a later vLLM promotes the layout to a required
    input, the single read lives in one place.
    """
    if not CAPS.kvcache_layout_field:
        return None
    layout = getattr(config, "kv_cache_layout", None)
    return str(layout) if layout is not None else None


def worker_base_class():
    """The base class the connector's worker must subclass on this version.

    * **0.26+** (``CAPS.worker_split_submit``): ``OffloadingWorker`` (in
      ``vllm.v1.kv_offload.base``) — one instance, explicit
      ``submit_store`` / ``submit_load``.
    * **≤0.24**: ``OffloadingHandler`` (in ``vllm.v1.kv_offload.worker.worker``)
      — per-direction ``transfer_async(job_id, spec)``.

    Resolved lazily and referenced ONLY from the worker factory, so the base
    absent on the other era is never imported. It cannot live in the mandatory
    ``_SYMBOL_PATHS`` ladder for the same reason (that resolves the whole dict at
    once).
    """
    if CAPS.worker_split_submit:
        return _lazy_base_attr("OffloadingWorker")
    import importlib

    try:
        mod = importlib.import_module("vllm.v1.kv_offload.worker.worker")
        return mod.OffloadingHandler
    except (ImportError, AttributeError) as _e:
        raise _import_error(
            "OffloadingHandler (from vllm.v1.kv_offload.worker.worker)", _e
        )


# ── matrix CLI ─────────────────────────────────────────────────────────────


def render_matrix() -> str:
    """Render the feature x supported-version matrix as text."""
    names = list(FEATURES)
    col = max(len(n) for n in names) + 2
    header = "feature".ljust(col) + "".join(
        f"{v[0]}.{v[1]:<6}" for v in SUPPORTED_VERSIONS
    )
    lines = [f"vLLM compat matrix (detected running version: {VERSION[0]}.{VERSION[1]})", header, "-" * len(header)]
    for name in names:
        row = name.ljust(col)
        for v in SUPPORTED_VERSIONS:
            row += f"{'yes' if FEATURES[name](v) else '.':<8}"
        lines.append(row)
    if _real_vllm_installed():
        probed = probe_caps()
        table = caps_for(VERSION)
        lines += ["", f"probed on the installed vLLM ({VERSION[0]}.{VERSION[1]}): "
                  "value (table value when it differs; '-' = not probed)"]
        for name in names:
            p = probed[name]
            t = getattr(table, name)
            shown = "-" if p is None else ("yes" if p else ".")
            if p is not None and p != t:
                shown += f"  (table: {'yes' if t else '.'})"
            lines.append(name.ljust(col) + shown)
    return "\n".join(lines)



# Resolved last: the probes use the import ladder defined above.
CAPS: Caps = detect_caps(VERSION)

if __name__ == "__main__":
    print(render_matrix())
