# SPDX-License-Identifier: Apache-2.0
"""Requests and load generation for ``bench_connector_lifecycle.py --mode serving``.

Traces: the nested cc-traces-weka JSONL (one conversation per line, ``requests[]`` of
``t, in, out, hash_ids, api_time, think_time, type``; subagent groups carry their own
``requests[]``; block_size 64, hash ids local to the conversation) or a flat mooncake
JSONL (one request per line: ``timestamp`` (ms), ``input_length``, ``output_length``,
``hash_ids``, and a ``session_id``/``conversation_id`` when it has one).

Keys: block i of a conversation's request is keyed by a chained hash of the conversation
and the request's hash ids 0..i (vLLM's block hashes are chained the same way), so a later
turn shares exactly the earlier turns' blocks up to where its prompt diverges, and
different conversations share nothing. Pure Python, no torch.
"""

from __future__ import annotations

import array
import hashlib
import heapq
import json
import random
from dataclasses import dataclass, field

from serving_sched import BLOCK_TOKENS, Request


@dataclass
class Turn:
    t: float                 # trace arrival time (s from the conversation's start)
    num_prompt: int          # prompt tokens
    num_output: int          # output tokens in the trace
    hash_ids: list
    api_time: float = 0.0    # the original response time (s)
    think_time: float = 0.0  # the recorded idle gap before this turn (s)
    kind: str = "s"


@dataclass
class Conversation:
    cid: str
    turns: list = field(default_factory=list)


def _turns_of(req_list, out: list) -> None:
    for r in req_list:
        if r.get("type") == "subagent" or ("requests" in r and "hash_ids" not in r):
            _turns_of(r.get("requests") or [], out)
            continue
        out.append(Turn(t=float(r.get("t", 0.0)), num_prompt=int(r["in"]),
                        num_output=int(r.get("out", 1)),
                        hash_ids=array.array("q", r.get("hash_ids") or ()),
                        api_time=float(r.get("api_time") or 0.0),
                        think_time=float(r.get("think_time") or 0.0),
                        kind=str(r.get("type", "s"))))


def load_nested(path: str, *, max_conversations: int = 0, max_context: int = 0,
                include_subagents: bool = True) -> list[Conversation]:
    """Conversations of a nested cc-traces-weka JSONL, in file order, each conversation's
    requests in trace time order. ``include_subagents``: subagent groups' requests are
    turns of their conversation too (they share its hash-id scope). ``max_context``:
    requests with more prompt tokens than this are dropped (0: keep all)."""
    convs = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            if int(d.get("block_size", BLOCK_TOKENS)) != BLOCK_TOKENS:
                raise ValueError(f"{path}: conversation {d.get('id')} has block_size "
                                 f"{d.get('block_size')}; the model's blocks are {BLOCK_TOKENS} tokens")
            turns: list = []
            reqs = d.get("requests") or []
            if not include_subagents:
                reqs = [r for r in reqs if r.get("type") != "subagent"]
            _turns_of(reqs, turns)
            if max_context:
                turns = [t for t in turns if t.num_prompt <= max_context]
            turns.sort(key=lambda t: t.t)
            if turns:
                convs.append(Conversation(cid=str(d.get("id", len(convs))), turns=turns))
            if max_conversations and len(convs) >= max_conversations:
                break
    return convs


def load_flat(path: str, *, max_conversations: int = 0, max_context: int = 0) -> list[Conversation]:
    """Conversations of a flat mooncake JSONL: requests grouped by session/conversation id
    (each request its own conversation without one), in order of first appearance."""
    by: dict = {}
    with open(path) as f:
        for n, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            cid = str(d.get("session_id", d.get("conversation_id", d.get("chat_id", f"r{n}"))))
            p = int(d["input_length"])
            if max_context and p > max_context:
                continue
            if cid not in by:
                if max_conversations and len(by) >= max_conversations:
                    continue
                by[cid] = Conversation(cid=cid)
            by[cid].turns.append(Turn(t=float(d.get("timestamp", 0.0)) / 1e3, num_prompt=p,
                                      num_output=int(d.get("output_length", 1)),
                                      hash_ids=array.array("q", d.get("hash_ids") or ())))
    out = list(by.values())
    for c in out:
        c.turns.sort(key=lambda t: t.t)
    return out


def load_trace(path: str, fmt: str = "auto", **kw) -> list[Conversation]:
    if fmt == "auto":
        with open(path) as f:
            first = json.loads(f.readline())
        fmt = "nested" if "requests" in first else "flat"
    return load_nested(path, **kw) if fmt == "nested" else load_flat(path, **kw)


def block_keys(salt: bytes, cid: str, hash_ids, n: int) -> list[bytes]:
    """36-byte keys (32-byte chained BLAKE2b + 4-byte group 0, the shape of vLLM's
    OffloadKey) for the first ``n`` blocks; past the hash ids, fresh keys of their own."""
    keys = []
    h = hashlib.blake2b(salt + b"|" + cid.encode(), digest_size=32).digest()
    for i in range(n):
        hid = hash_ids[i] if i < len(hash_ids) else f"x{i}"
        h = hashlib.blake2b(h + str(hid).encode(), digest_size=32).digest()
        keys.append(h + b"\0\0\0\0")
    return keys


class RequestFactory:
    """Turns a conversation's turn into a Request. Output tokens: ``output_tokens`` (an
    int) or "trace" (the trace's). Keys cover the prompt's full blocks plus, for decode,
    blocks of their own (generated tokens are never hit again)."""

    def __init__(self, salt: bytes, output_tokens="1", pre_engine_s: float = 0.0,
                 pre_engine_s_per_token: float = 0.0):
        self.salt = salt
        self.output_tokens = output_tokens
        self.pre_engine_s = pre_engine_s
        self.pre_engine_s_per_token = pre_engine_s_per_token
        self.next_rid = 0
        self.made: list = []        # every request made, in order

    def make(self, conv: Conversation, ti: int, t_arrival: float, stream: int = -1,
             conv_index: int = -1) -> Request:
        turn = conv.turns[ti]
        out = turn.num_output if self.output_tokens == "trace" else int(self.output_tokens)
        out = max(1, out)
        p = turn.num_prompt
        rid = self.next_rid
        salt, cid = self.salt, conv.cid

        def keys():
            """Computed when the request reaches the scheduler (a trace's requests hold
            thousands of blocks each)."""
            nkeys = (p + out) // BLOCK_TOKENS
            k = block_keys(salt, cid, turn.hash_ids[:p // BLOCK_TOKENS], p // BLOCK_TOKENS)
            if nkeys > len(k):
                k += block_keys(salt, f"{cid}#gen{rid}", [], nkeys)[len(k):]
            return k

        r = Request(rid=rid, keys=None, num_prompt=p, max_tokens=out, t_arrival=t_arrival,
                    t_ready=t_arrival + self.pre_engine_s + self.pre_engine_s_per_token * p,
                    stream=stream, conv=conv_index, turn=ti, make_keys=keys)
        self.next_rid += 1
        self.made.append(r)
        return r


class ClosedLoop:
    """``streams`` concurrent clients; each takes the next conversation from the pool (in
    order, wrapping when ``wrap``) and sends its turns one at a time: the next turn
    ``gap(turn)`` seconds after the previous one's last token. ``gap``: "none" (back to
    back), "think" (the turn's recorded think_time), "idle" (t_k - (t_{k-1} +
    api_time_{k-1}), the recorded idle gap), each capped at ``gap_cap_s`` when > 0."""

    def __init__(self, convs, factory: RequestFactory, streams: int, *, gap: str = "none",
                 gap_cap_s: float = 0.0, wrap: bool = True, start_offset: int = 0):
        self.convs, self.f, self.streams = convs, factory, streams
        self.gap, self.gap_cap_s, self.wrap = gap, gap_cap_s, wrap
        self.next_conv = start_offset
        self.state: dict = {}       # stream -> (conv index, turn index)

    def _take_conv(self):
        if self.next_conv >= len(self.convs):
            if not self.wrap:
                return None
            self.next_conv = 0
        c = self.next_conv
        self.next_conv += 1
        return c

    def _gap(self, conv, ti) -> float:
        if ti == 0 or self.gap == "none":
            return 0.0
        t = conv.turns[ti]
        if self.gap == "think":
            g = t.think_time
        else:
            p = conv.turns[ti - 1]
            g = t.t - (p.t + p.api_time)
        g = max(0.0, g)
        return min(g, self.gap_cap_s) if self.gap_cap_s > 0 else g

    def _send(self, s: int, now: float):
        st = self.state.get(s)
        if st is None:
            c = self._take_conv()
            if c is None:
                return None
            st = (c, 0)
        c, ti = st
        self.state[s] = st
        conv = self.convs[c]
        return self.f.make(conv, ti, now + self._gap(conv, ti), stream=s, conv_index=c)

    def start(self, now: float) -> list:
        return [r for r in (self._send(s, now) for s in range(self.streams)) if r is not None]

    def finished(self, done, now: float) -> list:
        out = []
        for r in done:
            c, ti = self.state[r.stream]
            if ti + 1 < len(self.convs[c].turns):
                self.state[r.stream] = (c, ti + 1)
            else:
                del self.state[r.stream]
            nr = self._send(r.stream, now)
            if nr is not None:
                out.append(nr)
        return out

    def exhausted(self, now: float) -> bool:
        return not self.state and not self.wrap and self.next_conv >= len(self.convs)


class OpenLoop:
    """Requests arrive as a Poisson process of ``rate`` per second whatever the system
    does; each is the next turn of the conversations taken in order, round robin over
    ``sessions`` conversations at a time (a conversation's turns arrive in order)."""

    def __init__(self, convs, factory: RequestFactory, rate: float, *, seed: int = 0,
                 sessions: int = 1, t_end: float = float("inf")):
        self.convs, self.f, self.rate = convs, factory, rate
        self.rng = random.Random(seed)
        self.sessions = max(1, sessions)
        self.t_end = t_end
        self.cursor = []             # [conv index, turn index] per live session
        self.next_conv = 0
        self.slot = 0

    def _next(self):
        while len(self.cursor) < self.sessions:
            if self.next_conv >= len(self.convs):
                self.next_conv = 0
            self.cursor.append([self.next_conv, 0])
            self.next_conv += 1
        self.slot %= len(self.cursor)
        c, ti = self.cursor[self.slot]
        if ti + 1 < len(self.convs[c].turns):
            self.cursor[self.slot][1] += 1
            self.slot += 1
        else:
            self.cursor.pop(self.slot)
        return c, ti

    def start(self, now: float) -> list:
        out, t = [], now
        while True:
            t += self.rng.expovariate(self.rate)
            if t >= self.t_end:
                break
            c, ti = self._next()
            out.append(self.f.make(self.convs[c], ti, t, conv_index=c))
        return out

    def finished(self, done, now: float) -> list:
        return []

    def exhausted(self, now: float) -> bool:
        return True


class TraceTimes:
    """Requests arrive at their trace timestamps (each conversation's ``t`` plus the
    conversation's start: all conversations start at once, or staggered by
    ``stagger_s``), scaled by ``speed`` (2: twice as fast)."""

    def __init__(self, convs, factory: RequestFactory, *, speed: float = 1.0,
                 stagger_s: float = 0.0, t_end_rel: float = float("inf")):
        self.convs, self.f, self.speed = convs, factory, speed
        self.stagger_s = stagger_s
        self.t_end_rel = t_end_rel

    def start(self, now: float) -> list:
        out = []
        for c, conv in enumerate(self.convs):
            base = c * self.stagger_s
            t0 = conv.turns[0].t
            for ti, t in enumerate(conv.turns):
                rel = (base + t.t - t0) / self.speed
                if rel < self.t_end_rel:
                    out.append(self.f.make(conv, ti, now + rel, conv_index=c))
        return out

    def finished(self, done, now: float) -> list:
        return []

    def exhausted(self, now: float) -> bool:
        return True


def merge_sorted(reqs):
    return heapq.nsmallest(len(reqs), reqs, key=lambda r: r.t_arrival)


# ── aiperf 0.12's weka_trace replay (the real run's load) ──────────────────
#
# What aiperf sent in the CC-weka run (reconstructed from its per-request records; the rule,
# its evidence and what is approximate: README, "Serving mode"):
#   * sessions are the trace's conversations in file order, each cut at its first top-level
#     request (or, inside a subagent group, nested request) with more than AIPERF_CUT prompt
#     tokens; a conversation left empty is dropped (393 -> 391);
#   * each conversation is split into chains (aiperf's "flattened-agent detection"): the main
#     chain, forks/sidecars of it ("fa"/"aux"), and per subagent group its own chain ("sa")
#     with its own forks; decompose_chains below;
#   * a chain's turn k is ready max(0, t_k - (t_{k-1} + api_time_{k-1})) after turn k-1 ends
#     (uncapped); a child chain's first turn is ready when its parent's last request before it
#     ends (no delay); a main turn after subagent groups waits for them to end (no delay);
#   * N slots (--prefill-concurrency): a request takes one when it is sent and gives it back at
#     its first token; a freed slot goes to the waiting child turn ready first, else the
#     waiting main turn ready first, else the next session's first turn. TTFT is measured
#     from the send (the wait for a slot is not in it).

AIPERF_CUT = 261632          # any value in [261568, 261759] gives the same cut


def _lcp(a, b) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def decompose_chains(reqs, frac: float = 0.5, gap_max: float = 3600.0):
    """aiperf's chain split of one request list (a conversation's top-level requests, or one
    subagent group's), as reconstructed (99.6 % of top-level and 100 % of nested records of
    the real run match): each request continues the same-model chain whose last request
    shares the longest hash-id prefix with it, if that prefix is at least ``frac`` of that
    request and it starts after that request ended; one that overlaps it in time starts an
    "overlap" chain tied to it; others start a chain of their own. Then a chain is merged
    into an earlier one that is idle from its start, ended at most ``gap_max`` before it,
    shares a prefix with it (or is the opening single request) and has the same model.
    ``reqs``: objects with t, api_time, hash_ids, model. Returns chains (lists of indices,
    by first request; chain 0 holds request 0) and, per chain, the chain index it overlaps
    (or None)."""
    end = [r.t + (r.api_time or 0.0) for r in reqs]
    trajs = []
    for i, r in enumerate(reqs):
        best = None
        for ti, T in enumerate(trajs):
            j = T["reqs"][-1]
            if reqs[j].model != r.model:
                continue
            l = _lcp(r.hash_ids, reqs[j].hash_ids)
            f = l / max(1, len(reqs[j].hash_ids))
            if l > 0 and (best is None or (l, f) > best[:2]):
                best = (l, f, ti)
        if best is not None and best[1] >= frac:
            ti = best[2]
            if r.t < end[trajs[ti]["reqs"][-1]]:
                trajs.append({"reqs": [i], "ov": ti})
            else:
                trajs[ti]["reqs"].append(i)
        else:
            trajs.append({"reqs": [i], "ov": None})
    rep = list(range(len(trajs)))

    def find(k):
        while rep[k] != k:
            k = rep[k]
        return k

    def activity(k):
        acts = list(trajs[k]["reqs"])
        for T in trajs:
            if T["ov"] == k:
                acts += T["reqs"]
        return acts

    for bi in range(1, len(trajs)):
        B = trajs[bi]
        if B["ov"] is not None or not B["reqs"]:
            continue
        f0 = B["reqs"][0]
        best = None
        for a in range(bi):
            if find(a) != a or trajs[a]["ov"] is not None:
                continue
            members = [k for k in range(len(trajs)) if find(k) == a]
            acts = [x for k in members for x in activity(k) if find(k) != find(bi)]
            own = [x for k in members for x in trajs[k]["reqs"]]
            if not own:
                continue
            tail = max(own)
            if acts and max(acts) > f0:
                continue
            if reqs[f0].t - end[tail] > gap_max:
                continue
            opening = len(own) == 1 and a == 0
            if reqs[tail].model != reqs[f0].model and not opening:
                continue
            l0 = _lcp(reqs[f0].hash_ids, reqs[tail].hash_ids)
            if l0 == 0 and not opening:
                continue
            key = (l0, end[tail])
            if best is None or key > best[0]:
                best = (key, a)
        if best is not None:
            a = best[1]
            rep[bi] = a
            trajs[a]["reqs"] = sorted(trajs[a]["reqs"] + B["reqs"])
            for T in trajs:
                if T["ov"] == bi:
                    T["ov"] = a
            B["reqs"] = []
    keep = [k for k in range(len(trajs)) if find(k) == k and trajs[k]["reqs"]]
    keep.sort(key=lambda k: trajs[k]["reqs"][0])
    index = {k: n for n, k in enumerate(keep)}
    chains = [trajs[k]["reqs"] for k in keep]
    ov = [index.get(find(trajs[k]["ov"])) if trajs[k]["ov"] is not None else None for k in keep]
    return chains, ov


@dataclass
class TraceRequest:
    t: float
    num_prompt: int
    num_output: int
    hash_ids: object
    api_time: float
    model: str
    pos: float = 0.0          # position in the conversation (top level: index; nested: index + j/1e6)


@dataclass
class TraceSession:
    """One conversation as aiperf replays it: top-level requests and subagent groups
    (positioned among them), cut at AIPERF_CUT."""
    cid: str
    top: list                 # TraceRequest
    groups: list              # (position, [TraceRequest])


def load_aiperf_sessions(path: str, *, cut: int = AIPERF_CUT, max_sessions: int = 0) -> list:
    out = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            if int(d.get("block_size", BLOCK_TOKENS)) != BLOCK_TOKENS:
                raise ValueError(f"{path}: block_size {d.get('block_size')} is not {BLOCK_TOKENS}")
            top, groups = [], []
            for i, r in enumerate(d.get("requests") or []):
                if r.get("type") == "subagent":
                    nested = []
                    for j, q in enumerate(r.get("requests") or []):
                        if int(q["in"]) > cut:
                            break
                        nested.append(_trace_request(q, i + (j + 1) * 1e-6))
                    if nested:
                        groups.append((float(i), nested))
                    continue
                if int(r["in"]) > cut:
                    break
                top.append(_trace_request(r, float(i)))
            if top or groups:
                if not top:          # a conversation needs its opening request
                    continue
                out.append(TraceSession(cid=str(d.get("id", len(out))), top=top, groups=groups))
            if max_sessions and len(out) >= max_sessions:
                break
    return out


def _trace_request(r, pos) -> TraceRequest:
    return TraceRequest(t=float(r.get("t", 0.0)), num_prompt=int(r["in"]),
                        num_output=int(r.get("out", 1)),
                        hash_ids=array.array("q", r.get("hash_ids") or ()),
                        api_time=float(r.get("api_time") or 0.0), model=str(r.get("model", "")),
                        pos=pos)


class _Node:
    """One request of a started session: its chain, predecessor and readiness rule."""
    __slots__ = ("tr", "depth", "pred", "succ", "parent_before", "joins", "ov_of", "ready",
                 "req", "done", "sent", "chain_name", "turn", "cid", "session")

    def __init__(self, tr, depth, chain_name, turn):
        self.tr, self.depth, self.chain_name, self.turn = tr, depth, chain_name, turn
        self.cid, self.session = "", -1
        self.pred = self.succ = self.parent_before = self.ov_of = None
        self.joins = []
        self.ready = None
        self.req = None
        self.done = None       # end time
        self.sent = None


class AiperfReplay:
    """The real run's load: aiperf 0.12 replaying a nested CC-weka trace with
    ``--prefill-concurrency slots`` (see the comment above AIPERF_CUT). Requests are made
    with ``factory`` (keys: the conversation's chained hash ids)."""

    def __init__(self, sessions, factory: RequestFactory, slots: int):
        self.sessions = sessions
        self.f = factory
        self.slots = slots
        self.free = slots
        self.next_session = 0
        self.waiting: list = []        # nodes whose predecessors are met (ready time known)
        self._pending: list = []       # nodes still waiting for a predecessor
        self.by_req: dict = {}
        self.started = 0
        self.chains = 0

    # ── building a session's request graph ──

    def _chains_of(self, reqs, depth0: int, prefix: str):
        chains, ov = decompose_chains(reqs)
        out = []
        n_child = 0
        for ci, ch in enumerate(chains):
            if ci == 0:
                name = prefix or "main"
            else:
                name = f"{prefix + ':' if prefix else ''}{'fa' if len(ch) > 1 else 'aux'}:{n_child:03d}"
                n_child += 1
            nodes = [_Node(reqs[i], depth0 if ci == 0 else 1, name, k) for k, i in enumerate(ch)]
            for a, b in zip(nodes, nodes[1:]):
                a.succ, b.pred = b, a
            out.append((nodes, ov[ci]))
        self.chains += len(out)
        return out

    def _start_session(self, now: float) -> list:
        s = self.sessions[self.next_session]
        self.next_session += 1
        self.started += 1
        main_chains = self._chains_of(s.top, 0, "")
        main = main_chains[0][0]
        all_nodes = []

        def parent_before(parent_nodes, pos):
            before = [n for n in parent_nodes if n.tr.pos < pos]
            return before[-1] if before else None

        for k, (nodes, ov) in enumerate(main_chains):
            all_nodes += nodes
            if k == 0:
                continue
            if ov is not None:
                # an overlap chain: ready when the request it overlaps is sent
                tgt = parent_before(main_chains[ov][0], nodes[0].tr.pos + 1e-9)
                nodes[0].ov_of = tgt
            else:
                nodes[0].parent_before = parent_before(main, nodes[0].tr.pos)
        for gpos, greqs in s.groups:
            gchains = self._chains_of(greqs, 1, f"sa:{len(all_nodes)}")
            sa = gchains[0][0]
            sa[0].parent_before = parent_before(main, gpos)
            group_nodes = []
            for k, (nodes, ov) in enumerate(gchains):
                group_nodes += nodes
                if k == 0:
                    continue
                if ov is not None:
                    nodes[0].ov_of = parent_before(gchains[ov][0], nodes[0].tr.pos + 1e-12)
                else:
                    nodes[0].parent_before = parent_before(sa, nodes[0].tr.pos)
            all_nodes += group_nodes
            # the next main turn after the group waits for the whole group
            nxt = next((n for n in main if n.tr.pos > gpos), None)
            if nxt is not None:
                nxt.joins += group_nodes
        for n in all_nodes:
            n.sent = False
            n.cid, n.session = s.cid, self.next_session - 1
        self._pending += [n for n in all_nodes if n is not main[0]]
        main[0].ready = now
        return [main[0]]

    # ── readiness ──

    def _try_ready(self, n, now) -> bool:
        if n.ready is not None:
            return True
        if n.ov_of is not None:
            if not n.ov_of.sent:
                return False
            n.ready = n.ov_of.req.t_arrival
            return True
        deps = (([n.pred] if n.pred else []) + n.joins
                + ([n.parent_before] if n.parent_before else []))
        if any(d.done is None for d in deps):
            return False
        if n.joins:
            n.ready = max(d.done for d in deps)
        elif n.pred is not None:
            p = n.pred.tr
            n.ready = n.pred.done + max(0.0, n.tr.t - (p.t + p.api_time))
        elif n.parent_before is not None:
            n.ready = n.parent_before.done
        else:
            n.ready = now
        return True

    def _refresh(self, now):
        still = []
        for n in self._pending:
            if self._try_ready(n, now):
                self.waiting.append(n)
            else:
                still.append(n)
        self._pending = still

    # ── dispatch ──

    def _send(self, n, t) -> Request:
        n.sent = True
        self.free -= 1
        conv = Conversation(cid=n.cid, turns=[Turn(
            t=n.tr.t, num_prompt=n.tr.num_prompt, num_output=n.tr.num_output,
            hash_ids=n.tr.hash_ids, api_time=n.tr.api_time)])
        r = self.f.make(conv, 0, t, stream=n.depth, conv_index=n.session)
        r.turn = n.turn
        n.req = r
        self.by_req[r.rid] = n
        return r

    def _dispatch(self, now) -> list:
        out = []
        while self.free > 0:
            ready_now = [n for n in self.waiting if n.ready <= now]
            pick = None
            for depth in (1, 0):
                cands = [n for n in ready_now if n.depth == depth]
                if cands:
                    pick = min(cands, key=lambda n: n.ready)
                    break
            if pick is None and self.next_session < len(self.sessions):
                for n in self._start_session(now):
                    out.append(self._send(n, now))
                self._refresh(now)
                continue
            if pick is None:
                if not self.waiting:
                    break
                # every session started: the slot waits for the next ready turn
                pick = min(self.waiting, key=lambda n: (n.ready, -n.depth))
            self.waiting.remove(pick)
            out.append(self._send(pick, max(now, pick.ready)))
            self._refresh(now)
        return out

    # ── the workload interface ──

    def start(self, now: float) -> list:
        return self._dispatch(now)

    def first_tokens(self, reqs, now: float) -> list:
        """aiperf's prefill-concurrency slot is given back at the first token."""
        for r in reqs:
            if r.rid in self.by_req:
                self.free += 1
        return self._dispatch(now)

    def finished(self, done, now: float) -> list:
        # the slot was already released (first_tokens, which runs first); then successors
        for r in done:
            n = self.by_req.pop(r.rid, None)
            if n is not None:
                n.done = r.t_done
        self._refresh(now)
        return self._dispatch(now)

    def exhausted(self, now: float) -> bool:
        return (self.next_session >= len(self.sessions) and not self.waiting
                and not self._pending and self.free == self.slots)
