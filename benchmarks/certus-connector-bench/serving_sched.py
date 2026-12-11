# SPDX-License-Identifier: Apache-2.0
"""A model of vLLM 0.30's V1 scheduler (chunked prefill, GPU prefix cache, the offloading
connector's scheduler/worker split) for ``bench_connector_lifecycle.py --mode serving``.

Only vLLM's scheduling and the model's GPU compute are modelled; every connector call
(lookup, touch, prepare_load, submit_load, prepare_store, submit_store, get_finished,
complete_*) is made on the real connector by the caller's ``Connector``. A step's GPU work
is time only: ``StepModel`` gives its duration from the tokens it computes and the context
they attend to, fitted to a real run by ``serving_calibrate.py``.

Pure Python, no torch: the unit tests run it on a virtual clock against a fake connector.

What it follows (vLLM 0.30.0 with the certus scheduler fix, PR #600; file:line in
``vllm/v1/core/sched/scheduler.py`` of benchmarks/kv-offload-replay/vllm-fix-kvload-hol):

* ``schedule()`` (561): RUNNING requests first, in order, within the token budget
  (``max_num_batched_tokens``); a running request whose blocks do not fit preempts the last
  running request (unless a finished request's blocks are waiting for their stores to end:
  ``has_pending_block_frees``). Then, only when nothing was preempted, WAITING requests first
  come first served (``skipped_waiting`` before ``waiting``; the certus fix first moves
  finished loads to the front), until the budget, ``max_num_seqs`` or the first request
  whose blocks do not fit (head of line: the loop stops, it does not skip).
* A new request: its longest prefix in the GPU prefix cache (at most ``num_tokens - 1``
  tokens, kv_cache_manager.py:265) is a local hit; the connector looks up the rest to the
  first miss and touches all of the request's keys (offloading/scheduler.py:1016); a request
  whose hit chunks another request is loading waits (lookup None) and is retried next step.
  Hits are one async load job: the request allocates blocks for its computed tokens
  (``full_sequence_must_fit``: the whole prompt must fit the free blocks; the allocation
  itself must fit the free blocks minus the remaining blocks of every in-flight prefill),
  becomes WAITING_FOR_REMOTE_KVS and is scheduled for the rest once the job is reaped. A
  load is submitted in the step that admits it and seen finished by that step's or a later
  step's one ``get_finished()`` (the worker polls once per step).
* Chunked prefill under the budget; each running request past its prompt decodes one token
  per step. The first token is out at the end of the step that computes the prompt's last
  token (TTFT); a fully loaded prompt recomputes its last token (scheduler.py:2959).
* Stores (offloading/scheduler.py:1464): every step, the full 64-token blocks a scheduled
  request will have computed by the end of the step, from where its last store (or its
  external hit) ended, are one store job: prepare_store and touch in the step, submitted at
  the start of the next (worker.py:243/270). A finished request's blocks are freed at once
  (request_finished returns False; they stay in the prefix cache, LRU), fenced: a block that
  is allocated again while a store job still reads it, and every store job of a preempted
  request, are flushed (submitted and waited for) before that step's forward
  (build_connector_meta, worker.handle_preemptions). A store the tier cannot allocate
  (prepare_store None) is retried in a later step.

Simplifications (documented in the README): blocks are 64-token blocks (vLLM's GPU blocks
are 16 tokens, the offload block is 64: a request's last partial block is rounded up to 64
tokens; the local-hit cap of num_tokens - 1 follows the 16-token blocks); no partial-tail
offload, no speculative decoding, no structured output, no LoRA,
``long_prefill_token_threshold`` 0.
"""

from __future__ import annotations

import collections
import heapq
import math
from dataclasses import dataclass, field

BLOCK_TOKENS = 64          # the offload block (one Certus key); the model's GPU block
GPU_BLOCK_TOKENS = 16      # vLLM's GPU block in the real run (cache_config_info block_size)

WAITING = "WAITING"
WAITING_FOR_REMOTE_KVS = "WAITING_FOR_REMOTE_KVS"
RUNNING = "RUNNING"
PREEMPTED = "PREEMPTED"
FINISHED = "FINISHED"
CANCELLED = "CANCELLED"


def cdiv(a: int, b: int) -> int:
    return -(-a // b)


# ── step time ──────────────────────────────────────────────────────────────

@dataclass
class StepModel:
    """GPU time of one engine step (forward pass), in seconds:

        fixed_s + per_token_s * N + per_token_ctx_s * A

    N is the step's computed tokens (prefill chunks plus one per decoding request), A the
    attention work: for each request's n tokens starting at context position s,
    n * (s + n / 2), the (token, context token) pairs causal attention computes. A step
    that computes nothing has no GPU time (vLLM then only polls the connector)."""

    fixed_s: float = 0.0
    per_token_s: float = 0.0
    per_token_ctx_s: float = 0.0

    def __call__(self, chunks) -> float:
        """``chunks``: (start position, tokens) per scheduled request."""
        n = sum(c for _s, c in chunks)
        if n <= 0:
            return 0.0
        a = sum(c * (s + c / 2.0) for s, c in chunks)
        return self.fixed_s + self.per_token_s * n + self.per_token_ctx_s * a


# ── GPU KV blocks with prefix caching ──────────────────────────────────────

class BlockPool:
    """vLLM's block pool (block_pool.py) in 64-token blocks: a block with a key stays in the
    prefix cache after it is freed, until it is evicted for an allocation. Free blocks form
    an LRU queue: allocation takes the head, a freed request's blocks go to the tail in
    reverse (its last blocks are evicted first). ``num_free`` counts cached free blocks as
    free (vLLM's free count and its KV usage do too)."""

    def __init__(self, num_blocks: int):
        if num_blocks < 1:
            raise ValueError("the GPU KV pool needs at least one block")
        self.num_blocks = num_blocks
        self.ref = [0] * num_blocks
        self.key: list[bytes | None] = [None] * num_blocks
        self.free = collections.OrderedDict((b, None) for b in range(num_blocks))
        # key -> its cached blocks (vLLM keeps every block of a hash: a duplicate computed by a
        # second request stays cached too; a hit takes the first)
        self.cached: dict[bytes, dict] = {}
        self.evictions = 0
        # Store jobs still reading a block (vLLM's _block_id_to_pending_jobs): a block that is
        # allocated again while one is pending makes the step flush (wait for) that job first.
        self.fences: dict[int, set] = {}
        self.to_flush: set = set()
        self.step_allocated: set = set()      # blocks allocated in the current step

    @property
    def num_free(self) -> int:
        return len(self.free)

    def usage(self) -> float:
        return 1.0 - len(self.free) / self.num_blocks

    def prefix_hit(self, keys, max_blocks: int) -> list[int]:
        out = []
        for k in keys[:max_blocks]:
            bs = self.cached.get(k)
            if not bs:
                break
            out.append(next(iter(bs)))
        return out

    def evictable(self, blocks) -> int:
        return sum(1 for b in blocks if self.ref[b] == 0)

    def touch(self, blocks) -> None:
        for b in blocks:
            if self.ref[b] == 0:
                del self.free[b]
            self.ref[b] += 1

    def allocate(self, n: int) -> list[int]:
        if n > len(self.free):
            raise RuntimeError(f"allocate {n} blocks with {len(self.free)} free")
        out = []
        for _ in range(n):
            b, _ = self.free.popitem(last=False)
            jobs = self.fences.pop(b, None)
            if jobs:
                self.to_flush.update(jobs)
            self.step_allocated.add(b)
            k = self.key[b]
            if k is not None:
                bs = self.cached.get(k)
                if bs is not None:
                    bs.pop(b, None)
                    if not bs:
                        del self.cached[k]
                self.key[b] = None
                self.evictions += 1
            self.ref[b] = 1
            out.append(b)
        return out

    def cache(self, block: int, key: bytes) -> None:
        """Put a computed (or loaded) block in the prefix cache (block_pool.py: a hash can
        have several blocks)."""
        if self.key[block] is None:
            self.cached.setdefault(key, {})[block] = None
            self.key[block] = key

    def release(self, blocks) -> None:
        for b in reversed(blocks):
            self.ref[b] -= 1
            if self.ref[b] < 0:
                raise RuntimeError(f"block {b} freed twice")
            if self.ref[b] == 0:
                self.free[b] = None


# ── requests ───────────────────────────────────────────────────────────────

@dataclass(eq=False)
class Request:
    """One request: ``keys`` are its full 64-token blocks' content keys in prefix order
    (block i holds tokens 64i..64i+63), ``num_prompt`` its prompt tokens, ``max_tokens`` its
    output tokens. ``t_arrival`` is when the client sends it (TTFT starts there);
    ``t_ready`` = t_arrival + the pre-engine delay, when the scheduler can first see it."""

    rid: int
    keys: list | None
    num_prompt: int
    max_tokens: int
    t_arrival: float
    t_ready: float = 0.0
    stream: int = -1
    conv: int = -1
    turn: int = 0
    make_keys: object = None     # () -> keys, when ``keys`` is None
    # state
    status: str = WAITING
    num_computed: int = 0
    num_output: int = 0
    blocks: list = field(default_factory=list)
    next_store_block: int = 0
    load_hits: list = field(default_factory=list)
    load_done: bool = False
    store_jobs: set = field(default_factory=set)      # its store jobs not yet reaped
    freed_blocks: list = field(default_factory=list)  # finished: its blocks, for a store retry
    num_preemptions: int = 0
    # statistics
    t_queued: float | None = None
    t_scheduled: float | None = None
    t_first: float | None = None
    t_done: float | None = None
    t_load_submit: float | None = None
    t_load_reaped: float | None = None
    load_transfer_s: float | None = None
    local_hit_tokens: int = 0
    ext_hit_tokens: int = 0
    lookup_retries: int = 0

    @property
    def num_tokens(self) -> int:
        return self.num_prompt + self.num_output

    @property
    def computed_tokens(self) -> int:
        return max(0, self.num_prompt - self.local_hit_tokens - self.ext_hit_tokens)


# ── the scheduler ──────────────────────────────────────────────────────────

@dataclass
class SchedulerConfig:
    max_num_batched_tokens: int = 8192
    max_num_seqs: int = 128
    num_gpu_blocks: int = 5624            # 359,952 tokens / 64
    certus_fix: bool = True               # PR #600: front finished loads


@dataclass
class StepOutput:
    chunks: list = field(default_factory=list)        # (request, start, tokens)
    new_loads: list = field(default_factory=list)
    preempted: list = field(default_factory=list)
    stores: int = 0
    store_failures: int = 0
    flush: set = field(default_factory=set)            # store jobs to wait for before the step

    @property
    def num_tokens(self) -> int:
        return sum(n for _r, _s, n in self.chunks)


class StoreJob:
    """One store job: the tag the connector reports it finished under."""

    __slots__ = ("req",)

    def __init__(self, req: Request):
        self.req = req


class Connector:
    """The connector calls the scheduler makes (implemented on the real connector by the
    benchmark, on a fake in the tests). Keys are the requests' block keys."""

    def lookup(self, lookup_keys, touch_keys) -> list:
        """Look up ``lookup_keys`` to the first miss, touch ``touch_keys``; the hits."""
        raise NotImplementedError

    def start_load(self, req: Request, hits, gpu_blocks) -> None:
        """prepare_load + submit_load of ``hits`` into ``gpu_blocks``; tag ``req``."""
        raise NotImplementedError

    def prepare_store(self, job: StoreJob, keys, gpu_blocks):
        """prepare_store + touch (all of ``job.req``'s keys); submitted by the next
        submit_deferred(), reported by reap() under ``job``. Returns the GPU blocks of the
        keys the tier accepted (non-empty: a job was prepared), an empty list or False when
        nothing needed storing (every key already stored), None when the tier could not
        allocate (vLLM retries those blocks in a later step)."""
        raise NotImplementedError

    def flush(self, jobs) -> list:
        """Submit (if still deferred) and wait for these store jobs, as vLLM's worker does
        before a preempted or freed request's blocks are reused (handle_preemptions:
        worker.wait). Returns what reap() would have returned for them."""
        raise NotImplementedError

    def submit_deferred(self) -> None:
        raise NotImplementedError

    def reap(self) -> list:
        """One get_finished(): (kind, keys, tag, transfer_s) per finished job; the tag is
        the request for a load, the StoreJob for a store."""
        raise NotImplementedError


class Scheduler:
    def __init__(self, cfg: SchedulerConfig, conn: Connector):
        self.cfg = cfg
        self.conn = conn
        self.pool = BlockPool(cfg.num_gpu_blocks)
        self.waiting: collections.deque = collections.deque()
        self.skipped: collections.deque = collections.deque()
        self.running: list = []
        self.inflight_prefills: set = set()
        self.being_loaded: collections.Counter = collections.Counter()
        self.store_job_blocks: dict = {}       # store job -> its GPU blocks (for the fences)
        self.num_preemptions = 0
        self.steps = 0
        self.last_firsts: list = []
        self.store_retry: list = []           # finished with blocks left unstored: one more try
        self.cancelled = 0

    # ── helpers ──

    def add_request(self, req: Request, now: float) -> None:
        if req.keys is None:
            req.keys = req.make_keys()
        req.status = WAITING
        req.t_queued = now
        self.waiting.append(req)

    def _remaining_blocks(self, req: Request) -> int:
        return max(0, cdiv(req.num_tokens, BLOCK_TOKENS) - len(req.blocks))

    def _reserved_blocks(self) -> int:
        return sum(self._remaining_blocks(r) for r in self.inflight_prefills)

    def _front_finished_loads(self) -> None:
        order = list(self.skipped) + list(self.waiting)
        ready = [r for r in order if r.status == WAITING_FOR_REMOTE_KVS and r.load_done]
        if not ready or all(r in ready for r in order[:len(ready)]):
            return
        rs = set(ready)
        self.skipped = collections.deque(r for r in self.skipped if r not in rs)
        self.waiting = collections.deque(r for r in self.waiting if r not in rs)
        self.skipped.extendleft(reversed(ready))

    def _promote(self, req: Request) -> None:
        """A finished load: cache the loaded blocks; a fully loaded prompt recomputes its
        last token (_update_waiting_for_remote_kv)."""
        for i in range(len(req.blocks)):
            if i < len(req.keys) and (i + 1) * BLOCK_TOKENS <= req.num_computed:
                self.pool.cache(req.blocks[i], req.keys[i])
        if req.num_computed >= req.num_tokens:
            req.num_computed = req.num_tokens - 1
        req.status = PREEMPTED if req.num_preemptions else WAITING

    def _cache_computed(self, req: Request, upto_tokens: int) -> None:
        for i in range(min(len(req.keys), upto_tokens // BLOCK_TOKENS, len(req.blocks))):
            self.pool.cache(req.blocks[i], req.keys[i])

    def _free(self, req: Request) -> None:
        for job in req.store_jobs:
            for b in self.store_job_blocks.get(job, ()):
                self.pool.fences.setdefault(b, set()).add(job)
        self.pool.release(req.blocks)
        req.blocks = []
        if req.status == FINISHED and req not in self.store_retry:
            req.keys = []          # the pool keeps the keys it caches

    def _preempt(self, req: Request) -> None:
        """vLLM flushes (submits and waits for) a preempted request's store jobs before its
        blocks are reused (build_connector_meta, worker.handle_preemptions)."""
        self.num_preemptions += 1
        self.inflight_prefills.discard(req)
        self.pool.to_flush.update(req.store_jobs)
        self._free(req)
        req.status = PREEMPTED
        req.num_computed = 0
        req.num_preemptions += 1
        req.next_store_block = 0
        self.waiting.appendleft(req)

    # ── one step ──

    def schedule(self, now: float) -> StepOutput:
        self.steps += 1
        out = StepOutput()
        self.pool.step_allocated = set()
        budget = self.cfg.max_num_batched_tokens
        pool = self.pool
        scheduled = set()

        # RUNNING first.
        i = 0
        while i < len(self.running) and budget > 0:
            req = self.running[i]
            num_new = min(req.num_tokens - req.num_computed, budget)
            if num_new <= 0:
                i += 1
                continue
            while True:
                need = cdiv(req.num_computed + num_new, BLOCK_TOKENS) - len(req.blocks)
                if need <= pool.num_free:
                    break
                # (the offloading connector's has_pending_block_frees() is False: preempt)
                victim = self.running.pop()
                self._preempt(victim)
                out.preempted.append(victim)
                if victim is req:
                    need = None
                    break
            if need is None:
                break
            if need > 0:
                req.blocks += pool.allocate(need)
            self._cache_computed(req, min(req.num_computed + num_new, req.num_tokens))
            out.chunks.append((req, req.num_computed, num_new))
            scheduled.add(req)
            budget -= num_new
            i += 1

        # Then WAITING, first come first served, only when nothing was preempted.
        if not out.preempted:
            if self.cfg.certus_fix:
                self._front_finished_loads()
            step_skipped = []
            while (self.waiting or self.skipped) and budget > 0:
                if len(self.running) >= self.cfg.max_num_seqs:
                    break
                q = self.skipped if self.skipped else self.waiting
                req = q[0]
                if req.status == WAITING_FOR_REMOTE_KVS:
                    if not req.load_done:
                        q.popleft()
                        step_skipped.append(req)
                        continue
                    self._promote(req)
                local: list = []
                hits: list = []
                if req.num_computed == 0:
                    full = min(len(req.keys), req.num_tokens // BLOCK_TOKENS)
                    local = pool.prefix_hit(req.keys, full)
                    # vLLM caps a local hit at num_tokens - 1 in its 16-token GPU blocks: a
                    # prompt cached whole hits all but its last 16-token block.
                    local_tokens = min(len(local) * BLOCK_TOKENS,
                                       (req.num_tokens - 1) // GPU_BLOCK_TOKENS * GPU_BLOCK_TOKENS)
                    touch_keys = req.keys[:full]
                    if local_tokens % BLOCK_TOKENS:
                        # less than one chunk left: the connector looks nothing up
                        # (_lookup_complete_chunks returns 0) but still touches
                        hits = self.conn.lookup([], touch_keys)
                    else:
                        hits = self.conn.lookup(req.keys[len(local):full], touch_keys)
                    if any(k in self.being_loaded for k in hits):
                        req.lookup_retries += 1
                        q.popleft()
                        step_skipped.append(req)
                        continue
                    if not req.num_preemptions:
                        # vLLM records the prompt's sources at the first admission only
                        req.local_hit_tokens = local_tokens
                        req.ext_hit_tokens = len(hits) * BLOCK_TOKENS
                    computed = local_tokens + len(hits) * BLOCK_TOKENS
                else:
                    computed = req.num_computed
                load_async = bool(hits)
                num_new = 0 if load_async else min(req.num_tokens - computed, budget)
                evict = pool.evictable(local)
                full_need = (cdiv(req.num_tokens, BLOCK_TOKENS) - len(req.blocks)
                             - len(local) + evict)
                if full_need > pool.num_free:
                    break
                reserved = self._reserved_blocks() if load_async else 0
                need = (cdiv(computed + num_new, BLOCK_TOKENS) - len(req.blocks)
                        - len(local) + evict)
                if need > pool.num_free - reserved:
                    break
                pool.touch(local)
                req.blocks += local
                more = cdiv(computed + num_new, BLOCK_TOKENS) - len(req.blocks)
                if more > 0:
                    req.blocks += pool.allocate(more)
                q.popleft()
                if load_async:
                    req.status = WAITING_FOR_REMOTE_KVS
                    req.num_computed = computed
                    req.next_store_block = computed // BLOCK_TOKENS
                    req.load_hits = list(hits)
                    req.load_done = False
                    req.t_load_submit = now
                    self.inflight_prefills.add(req)
                    gpu = req.blocks[len(local):len(local) + len(hits)]
                    self.being_loaded.update(hits)
                    self.conn.start_load(req, hits, gpu)
                    out.new_loads.append(req)
                    step_skipped.append(req)
                    continue
                req.status = RUNNING
                req.num_computed = computed
                # no external hit: vLLM's next_stored_chunk_idx stays 0 (update_state_after_alloc
                # returns early), so the first store offers every chunk from 0 to prepare_store
                if req.ext_hit_tokens == 0 and not req.load_hits:
                    req.next_store_block = 0
                if req.t_scheduled is None:
                    req.t_scheduled = now
                self.running.append(req)
                self._cache_computed(req, min(computed + num_new, req.num_tokens))
                out.chunks.append((req, computed, num_new))
                scheduled.add(req)
                budget -= num_new
                if computed + num_new < req.num_tokens:
                    self.inflight_prefills.add(req)
            self.skipped.extendleft(reversed(step_skipped))

        # Stores: the full blocks each scheduled request has computed by the end of this step,
        # and once more those of requests that finished last step with blocks left unstored
        # (vLLM's _build_store_jobs also walks finished_req_ids, then drops the request).
        retry, self.store_retry = self.store_retry, []
        for req, start, n in out.chunks + [(r, r.num_computed, 0) for r in retry]:
            upto = min((start + n) // BLOCK_TOKENS, len(req.keys))
            if upto > req.next_store_block:
                keys = req.keys[req.next_store_block:upto]
                gpu = (req.blocks or req.freed_blocks)[req.next_store_block:upto]
                job = StoreJob(req)
                accepted = self.conn.prepare_store(job, keys, gpu)
                if accepted is None:
                    # the tier could not allocate: vLLM does not advance, it retries next step
                    out.store_failures += 1
                    continue
                req.next_store_block = upto
                if accepted:
                    req.store_jobs.add(job)
                    # fence only the blocks the store reads (the keys the tier accepted)
                    self.store_job_blocks[job] = list(accepted)
                    if not req.blocks:          # finished: its freed blocks are fenced now
                        for b in accepted:
                            self.pool.fences.setdefault(b, set()).add(job)
                        if self.pool.step_allocated.intersection(accepted):
                            self.pool.to_flush.add(job)   # reused in this very step
                    out.stores += 1
        for r in retry:
            r.freed_blocks = []
            r.keys = []
        out.flush = set(pool.to_flush)
        pool.to_flush.clear()
        return out

    def finish_step(self, out: StepOutput, finished, t_end: float) -> list:
        """After the step's forward: advance computed tokens, emit first tokens, finish
        requests, apply what get_finished() reported. Returns the requests finished."""
        done = []
        self.last_firsts = []
        for req, start, n in out.chunks:
            req.num_computed = start + n
            if req.num_computed >= req.num_tokens:
                self.inflight_prefills.discard(req)
                if req.num_output == 0 and req.t_first is None:
                    req.t_first = t_end
                    self.last_firsts.append(req)
                req.num_output += 1
                if req.num_output >= req.max_tokens:
                    req.status = FINISHED
                    req.t_done = t_end
                    self.running.remove(req)
                    done.append(req)
                    # request_finished returns False: blocks are freed now; the stores still
                    # reading them are fenced (a reallocation flushes them first)
                    full = min(len(req.keys), req.num_computed // BLOCK_TOKENS)
                    if req.next_store_block < full:
                        self.store_retry.append(req)
                        req.freed_blocks = list(req.blocks)
                    self._free(req)
        for kind, keys, req, transfer_s in finished:
            if kind == "load":
                req.load_done = True
                req.t_load_reaped = t_end
                req.load_transfer_s = transfer_s
                self.being_loaded.subtract(keys)
                for k in keys:
                    if self.being_loaded[k] <= 0:
                        del self.being_loaded[k]
            else:
                self._store_done(req)
        return done

    def _store_done(self, job) -> None:
        req = job.req
        req.store_jobs.discard(job)
        for b in self.store_job_blocks.pop(job, ()):
            jobs = self.pool.fences.get(b)
            if jobs is not None:
                jobs.discard(job)
                if not jobs:
                    del self.pool.fences[b]

    def cancel_all(self) -> list:
        """aiperf's grace deadline: every request not finished is cancelled (never gets a
        first token or completion from here on); its blocks are freed."""
        out = []
        for q in (self.running, list(self.waiting), list(self.skipped)):
            for r in q:
                if r.status != FINISHED:
                    r.status = CANCELLED
                    self.inflight_prefills.discard(r)
                    if r.blocks:
                        self._free(r)
                    out.append(r)
        self.running, self.waiting, self.skipped = [], collections.deque(), collections.deque()
        self.cancelled += len(out)
        return out

    def has_work(self) -> bool:
        return bool(self.running or self.waiting or self.skipped or self.store_retry)

    def waiting_for_loads(self) -> bool:
        return any(r.status == WAITING_FOR_REMOTE_KVS and not r.load_done
                   for q in (self.skipped, self.waiting) for r in q)


# ── the engine loop ────────────────────────────────────────────────────────

class RealClock:
    def __init__(self):
        import time as _t
        self._t = _t

    def now(self) -> float:
        return self._t.perf_counter()

    def sleep_until(self, t: float) -> None:
        rest = t - self._t.perf_counter()
        if rest > 0:
            self._t.sleep(rest)

    def idle(self, seconds: float) -> None:
        self._t.sleep(seconds) if seconds > 0 else self._t.sleep(0)


@dataclass
class EngineStats:
    steps: int = 0
    busy_steps: int = 0
    gpu_s: float = 0.0          # modelled GPU time of the steps
    flushes: int = 0            # steps that waited for store jobs (preemption, block reuse)
    flush_s: float = 0.0
    # every step: (t_start, wall, GPU time (modelled; with host_in_model what was left of
    # it after the host work), tokens computed, KV usage during it, when its GPU time began)
    step_samples: list = field(default_factory=list)


def run_engine(sched: Scheduler, workload, step_model: StepModel, clock, *,
               t_end_arrivals: float, idle_s: float = 1e-3, t_cancel: float | None = None,
               host_in_model: bool = False,
               on_step=None, max_steps: int | None = None) -> EngineStats:
    """vLLM's engine loop: add the requests that have reached the engine, submit the
    previous step's stores, schedule (lookups, loads, this step's store jobs), wait for any
    store job a reused or preempted block needs (flush), run the step's GPU time, poll
    get_finished() once, update. A step that computes nothing (only loads in flight) is
    followed by ``idle_s`` of sleep (vLLM: 1 ms); with nothing in flight the loop waits for
    the next arrival. Arrivals stop at ``t_end_arrivals``; then it drains: every request
    that arrived runs to completion, or until ``t_cancel`` (aiperf's grace deadline), when
    what is left is cancelled and the loop only reaps the connector's jobs until none is
    outstanding. ``host_in_model``: the step model's time includes the step's host work
    (sleep only what is left of it after the real connector calls), instead of adding to it."""
    st = EngineStats()
    pending: list = []            # heap of (t_ready, seq, request)
    seq = 0

    def push(reqs):
        nonlocal seq
        for r in reqs:
            if r.t_arrival < t_end_arrivals:
                heapq.heappush(pending, (r.t_ready, seq, r))
                seq += 1

    push(workload.start(clock.now()))
    cancelled = False
    while True:
        now = clock.now()
        if t_cancel is not None and not cancelled and now >= t_cancel:
            sched.cancel_all()
            sched.cancelled += len(pending)     # sent, not yet seen by the engine
            pending.clear()
            cancelled = True
        if cancelled:
            sched.conn.submit_deferred()
            finished = sched.conn.reap()
            sched.finish_step(StepOutput(), finished, clock.now())
            if not getattr(sched.conn, "outstanding", lambda: False)():
                break
            clock.idle(idle_s)
            continue
        while pending and pending[0][0] <= now:
            sched.add_request(heapq.heappop(pending)[2], now)
        sched.conn.submit_deferred()
        out = sched.schedule(now)
        usage = sched.pool.usage()           # what the step's forward pass holds
        flushed = []
        if out.flush:
            t_f = clock.now()
            flushed = sched.conn.flush(out.flush)
            st.flushes += 1
            st.flush_s += clock.now() - t_f
        gpu = step_model([(s, n) for _r, s, n in out.chunks])
        t_gpu = clock.now()
        gpu_s = 0.0                             # the step's modelled GPU interval, from t_gpu
        if gpu > 0:
            target = (now if host_in_model else t_gpu) + gpu
            if t_cancel is not None and target > t_cancel:
                # the deadline falls inside this step: nothing it computes completes
                clock.sleep_until(t_cancel)
                sched.finish_step(StepOutput(), flushed + sched.conn.reap(), clock.now())
                continue
            gpu_s = max(0.0, target - t_gpu)
            clock.sleep_until(target)
        finished = flushed + sched.conn.reap()
        t_end = clock.now()
        done = sched.finish_step(out, finished, t_end)
        st.steps += 1
        st.step_samples.append((now, t_end - now, gpu_s, out.num_tokens, usage, t_gpu))
        if gpu > 0:
            st.busy_steps += 1
            st.gpu_s += gpu_s
        if on_step is not None:
            on_step(out, done, now, t_end)
        firsts = getattr(sched, "last_firsts", [])
        if firsts and hasattr(workload, "first_tokens"):
            push(workload.first_tokens(firsts, t_end))
        if done:
            push(workload.finished(done, t_end))
        if max_steps is not None and st.steps >= max_steps:
            break
        busy = sched.has_work() or getattr(sched.conn, "outstanding", lambda: False)()
        if not busy and not pending:
            if workload.exhausted(t_end) or t_end >= t_end_arrivals:
                break
            clock.idle(idle_s)
            continue
        if gpu <= 0:
            if not busy and pending:
                nxt = pending[0][0] if t_cancel is None else min(pending[0][0], t_cancel)
                clock.sleep_until(max(nxt, clock.now()))
            else:
                clock.idle(idle_s)
    return st
