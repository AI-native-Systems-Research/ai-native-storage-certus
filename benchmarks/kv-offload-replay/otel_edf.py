"""otel_edf.py — earliest-deadline-first (EDF) turn scheduling for the OTel replay.

Used by :func:`run_otel_async.run_otel` when ``ADMIT_ORDER=edf``. Kept free of
any vllm import so the scheduling logic can be unit-tested on the host
(``tests/test_otel_edf.py``).

Model
-----
* **Releases.** Conversations are released by a seeded Poisson process at
  ``rate_per_s`` (``<= 0`` releases everything at t=0), in a seeded random
  order (:func:`make_release_schedule`). The schedule depends only on
  ``(n_convs, rate, seed, horizon)``, so every backend replays exactly the same
  offered load.
* **Deadlines.** A conversation's deadline is its release time plus ``slack``
  times its recorded duration: recorded span (service) times plus the
  inter-turn gaps after ``max_gap_s`` capping and ``time_scale`` scaling
  (:func:`conv_deadline`).
* **Slots.** ``N`` request slots (:class:`EDFSlots`). A turn holds a slot only
  while it is generating; a conversation in think time holds none. When a slot
  frees it goes to the waiting turn whose conversation has the earliest
  deadline (ties: earlier release, then conversation index). Non-preemptive
  within a turn, preemptive between turns.
"""

import asyncio
import heapq
import random


def make_release_schedule(n_convs, rate_per_s, seed, horizon_s=None):
    """Return ``[(release_time_s, conv_index), ...]`` sorted by time.

    The conversation order is a seeded shuffle of ``range(n_convs)``;
    inter-release gaps are exponential with mean ``1 / rate_per_s`` drawn from
    the same seeded RNG. ``rate_per_s <= 0`` releases every conversation at
    t=0. Releases after ``horizon_s`` (when given) are dropped.

    >>> make_release_schedule(3, 0, seed=1)
    [(0.0, 1), (0.0, 2), (0.0, 0)]
    >>> s = make_release_schedule(100, 1.0, seed=7, horizon_s=10.0)
    >>> all(t <= 10.0 for t, _ in s) and s == sorted(s)
    True
    """
    rng = random.Random(seed)
    order = list(range(n_convs))
    rng.shuffle(order)
    out = []
    t = 0.0
    for i in order:
        if rate_per_s > 0:
            t += rng.expovariate(rate_per_s)
        if horizon_s is not None and t > horizon_s:
            break
        out.append((t, i))
    return out


def capped_gaps(conv, max_gap_s=None):
    """Inter-turn gaps of one conversation (turn tuples ``(text, max_tok,
    delay)``), each capped at ``max_gap_s`` when given."""
    gaps = [t[2] for t in conv]
    if max_gap_s is not None:
        gaps = [min(g, max_gap_s) for g in gaps]
    return gaps


def conv_deadline(release_s, conv, span_durations, *, slack, time_scale=1.0,
                  max_gap_s=None):
    """Deadline of one conversation: ``release + slack * (sum(span durations)
    + time_scale * sum(capped gaps))``.

    Service time is not scaled by ``time_scale`` (it is generation time, not
    think time); only the gaps are, matching how the replay sleeps.

    >>> conv = [("a", 10, 0.0), ("b", 10, 500.0), ("c", 10, 20.0)]
    >>> conv_deadline(100.0, conv, [1.0, 2.0, 3.0], slack=2.0, max_gap_s=300)
    752.0
    """
    service = sum(span_durations)
    think = sum(capped_gaps(conv, max_gap_s))
    if time_scale > 0:
        think *= time_scale
    else:
        think = 0.0
    return release_s + slack * (service + think)


class EDFSlots:
    """``n`` request slots granted earliest-key-first.

    ``await acquire(key)`` returns True once a slot is held, or False if the
    pool was closed (end of run) while waiting. ``release()`` hands the slot
    directly to the waiter with the smallest key, so a freed slot can never be
    taken by a later, lower-priority arrival. Keys are compared as tuples; use
    ``(deadline, release_time, conv_index)``.
    """

    def __init__(self, n):
        if n <= 0:
            raise ValueError(f"EDFSlots needs n > 0, got {n}")
        self.n = n
        self.free = n
        self.closed = False
        self._heap = []
        self._seq = 0

    @property
    def waiting(self):
        return sum(1 for _, _, f in self._heap if not f.done())

    async def acquire(self, key):
        if self.closed:
            return False
        if self.free > 0 and not self._heap:
            self.free -= 1
            return True
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self._heap, (key, self._seq, fut))
        self._seq += 1
        try:
            return await fut
        except asyncio.CancelledError:
            # Granted (set_result(True)) but cancelled before resuming: give the
            # slot back so it is not leaked.
            if fut.done() and not fut.cancelled() and fut.result():
                self.release()
            raise

    def release(self):
        while self._heap:
            _, _, fut = heapq.heappop(self._heap)
            if not fut.done():
                fut.set_result(True)
                return
        self.free += 1

    def close(self):
        """Refuse new acquires and wake every waiter with False."""
        self.closed = True
        while self._heap:
            _, _, fut = heapq.heappop(self._heap)
            if not fut.done():
                fut.set_result(False)


def _pct(vals, p):
    if not vals:
        return None
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(p * len(vals)))]


def _dist(vals):
    return {"n": len(vals), "p50": _pct(vals, 0.50), "p90": _pct(vals, 0.90),
            "p99": _pct(vals, 0.99),
            "mean": (sum(vals) / len(vals)) if vals else None}


def summarize(turns, convs_meta, run_end_s, window_start_s=0.0):
    """Fold EDF per-turn and per-conversation records into summary metrics.

    ``turns``: dicts with ``c, k, ready, dispatch, end, ttft, prompt, gen``
    (seconds from run start). ``convs_meta``: dicts with ``c, release,
    deadline, n_turns, turns_done, finished`` (``finished`` = end time or None).

    Deadline accounting: a conversation **misses** if it finished after its
    deadline, or is unfinished and its deadline passed before ``run_end_s``. An
    unfinished conversation whose deadline lies beyond the run end is
    **censored** (no verdict) and excluded from the miss rate.

    Turn metrics are reported over the whole run and over the steady-state
    window of turns dispatched at or after ``window_start_s``.
    """
    finished = [m for m in convs_meta if m["finished"] is not None]
    on_time = [m for m in finished if m["finished"] <= m["deadline"]]
    late = [m for m in finished if m["finished"] > m["deadline"]]
    unfinished = [m for m in convs_meta if m["finished"] is None]
    expired = [m for m in unfinished if m["deadline"] <= run_end_s]
    censored = [m for m in unfinished if m["deadline"] > run_end_s]
    judged = len(finished) + len(expired)
    missed = len(late) + len(expired)

    def turn_stats(ts, span_s):
        prompt = sum(t["prompt"] for t in ts)
        gen = sum(t["gen"] for t in ts)
        return {
            "turns": len(ts),
            "queue_wait_s": _dist([t["dispatch"] - t["ready"] for t in ts]),
            "ttft_s": _dist([t["ttft"] for t in ts if t["ttft"] is not None]),
            "turn_latency_s": _dist([t["end"] - t["dispatch"] for t in ts]),
            "ttft_s_after_turn0": _dist([t["ttft"] for t in ts
                                         if t["k"] > 0 and t["ttft"] is not None]),
            "prompt_tokens": prompt,
            "gen_tokens": gen,
            "gen_tok_per_s": gen / span_s if span_s > 0 else None,
            "turns_per_s": len(ts) / span_s if span_s > 0 else None,
        }

    window = [t for t in turns if t["dispatch"] >= window_start_s]
    return {
        "run_end_s": run_end_s,
        "window_start_s": window_start_s,
        "conversations": {
            "released": len(convs_meta),
            "finished": len(finished),
            "finished_on_time": len(on_time),
            "finished_late": len(late),
            "unfinished_deadline_passed": len(expired),
            "unfinished_censored": len(censored),
            "missed": missed,
            "miss_rate": (missed / judged) if judged else None,
            "tardiness_s": _dist([m["finished"] - m["deadline"] for m in late]),
        },
        "all": turn_stats(turns, run_end_s),
        "steady_state": turn_stats(window, max(run_end_s - window_start_s, 0.0)),
    }
