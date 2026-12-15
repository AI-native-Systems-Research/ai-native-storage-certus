# SPDX-License-Identifier: Apache-2.0
"""A virtual clock and a fake connector for the serving model's tests: no server, GPU or
vLLM, and no wall-clock dependence (every job takes an exact virtual time)."""
import collections
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import serving_sched as ss  # noqa: E402


class VirtualClock:
    def __init__(self, t=0.0):
        self.t = t

    def now(self):
        return self.t

    def sleep_until(self, t):
        self.t = max(self.t, t)

    def idle(self, s):
        self.t += max(s, 1e-6)


class FakeConnector(ss.Connector):
    """The tier holds ``stored`` keys. A load of n blocks finishes ``load_s + n *
    load_s_per_block`` after its submission, a store ``store_s`` after its submission
    (which is the next step's submit_deferred). Every call is logged in ``calls``."""

    def __init__(self, clock, *, load_s=0.0, load_s_per_block=0.0, store_s=0.0, stored=(),
                 store_fail=0):
        self.clock = clock
        self.store_fail = store_fail       # the first N prepare_store calls cannot allocate
        self.flushed = []                  # (t, jobs) per flush
        self.load_s, self.load_s_per_block, self.store_s = load_s, load_s_per_block, store_s
        self.stored = set(stored)
        self.jobs = []              # [finish time, kind, keys, req, transfer]
        self.deferred = []
        self.calls = []
        self.loads = []             # (t submit, req, n blocks)
        self.store_jobs = []        # (t prepared, req, keys)

    def lookup(self, lookup_keys, touch_keys):
        hits = []
        for k in lookup_keys:
            if k not in self.stored:
                break
            hits.append(k)
        self.calls.append(("lookup", len(lookup_keys), len(hits)))
        self.calls.append(("touch", len(touch_keys)))
        return hits

    def start_load(self, req, hits, gpu_blocks):
        assert len(hits) == len(gpu_blocks)
        now = self.clock.now()
        dur = self.load_s + self.load_s_per_block * len(hits)
        self.jobs.append([now + dur, "load", list(hits), req, dur])
        self.loads.append((now, req, len(hits)))
        self.calls.append(("load", req.rid, len(hits)))

    def prepare_store(self, job, keys, gpu_blocks):
        req = job.req
        if self.store_fail > 0:
            self.store_fail -= 1
            self.calls.append(("prepare_store_failed", req.rid, len(keys)))
            return None
        new = [k for k in keys if k not in self.stored]
        self.calls.append(("prepare_store", req.rid, len(keys), len(new)))
        if not new:
            return False
        self.deferred.append((job, new))
        self.store_jobs.append((self.clock.now(), req, new))
        where = dict(zip(keys, gpu_blocks))
        return [where[k] for k in new]

    def submit_deferred(self, only=None):
        now = self.clock.now()
        keep = []
        for job, keys in self.deferred:
            if only is not None and job not in only:
                keep.append((job, keys))
                continue
            self.jobs.append([now + self.store_s, "store", keys, job, self.store_s])
            self.calls.append(("submit_store", job.req.rid, len(keys)))
        self.deferred = keep

    def flush(self, jobs):
        """Submit the named jobs if still deferred, then wait (advance the clock) until
        they are done; the other deferred stores stay deferred."""
        self.submit_deferred(only=set(jobs))
        want = set(jobs)
        ends = [j[0] for j in self.jobs if j[3] in want]
        self.flushed.append((self.clock.now(), len(want)))
        self.calls.append(("flush", len(want)))
        if ends:
            self.clock.sleep_until(max(ends))
        return self.reap()

    def reap(self):
        now = self.clock.now()
        done = [j for j in self.jobs if j[0] <= now]
        self.jobs = [j for j in self.jobs if j[0] > now]
        out = []
        for _t, kind, keys, req, dur in done:
            if kind == "store":
                self.stored.update(keys)
            out.append((kind, keys, req, dur))
        self.calls.append(("get_finished", len(out)))
        return out

    def outstanding(self):
        return bool(self.jobs or self.deferred)


def keys_for(tag, n):
    return [f"{tag}:{i}".encode() for i in range(n)]


def request(rid, prompt, *, keys=None, out=1, t=0.0, tag=None):
    n = prompt // ss.BLOCK_TOKENS
    k = keys if keys is not None else keys_for(tag or f"r{rid}", n)
    extra = (prompt + out) // ss.BLOCK_TOKENS - len(k)
    if extra > 0:
        k = k + keys_for(f"gen{rid}", len(k) + extra)[len(k):]
    return ss.Request(rid=rid, keys=k, num_prompt=prompt, max_tokens=out, t_arrival=t, t_ready=t)


class ListWorkload:
    """Fixed requests (their t_arrival as given), nothing on finish."""

    def __init__(self, reqs):
        self.reqs = reqs

    def start(self, now):
        return list(self.reqs)

    def finished(self, done, now):
        return []

    def exhausted(self, now):
        return True


def run(reqs, *, cfg=None, model=None, conn_kw=None, t_end=1e9, clock=None, workload=None,
        idle_s=1e-3):
    clock = clock or VirtualClock()
    conn = FakeConnector(clock, **(conn_kw or {}))
    sched = ss.Scheduler(cfg or ss.SchedulerConfig(), conn)
    model = model or ss.StepModel(fixed_s=0.1)
    steps = []

    def on_step(out, done, t0, t1):
        steps.append((t0, t1, [(r.rid, s, n) for r, s, n in out.chunks],
                      [r.rid for r in out.new_loads], [r.rid for r in done]))

    st = ss.run_engine(sched, workload or ListWorkload(reqs), model, clock,
                       t_end_arrivals=t_end, idle_s=idle_s, on_step=on_step)
    return sched, conn, steps, st


def chunks_of(steps, rid):
    return [(s, n) for _t0, _t1, ch, _l, _d in steps for r, s, n in ch if r == rid]


Counter = collections.Counter
