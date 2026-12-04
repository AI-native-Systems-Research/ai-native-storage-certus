"""weka_corpus.py — load a CC-weka trace (aiperf ``weka_trace`` format) as turn streams
for the OTel replay drivers, replaying each request's exact prefix structure.

A trace directory holds one JSON file per conversation::

    {"id": ..., "block_size": 64, "hash_id_scope": "local",
     "requests": [{"t": 0.0, "in": 640, "out": 1, "hash_ids": [0, 1, ...],
                   "api_time": 1.979, "type": "s"}, ...,
                  {"t": ..., "type": "subagent", "requests": [ {...}, ... ]}, ...]}

``t`` is seconds from the conversation's start (also inside sub-agent groups), ``in``
the prompt length (a whole number of ``block_size``-token blocks, one ``hash_ids``
entry per block), ``out`` the output length, ``api_time`` the recorded service time.

Unlike the text corpora, a prompt is NOT rebuilt from accumulated history: each turn's
prompt is the token IDs of its own blocks, so prefix reuse, context compaction
(a request that does not extend the previous one) and sub-agent branches are exactly
those of the trace, as in aiperf's replay. Block ``h`` of conversation ``c`` is a fixed
pseudo-random token block seeded by ``(c, h)`` (``hash_id_scope`` is local, so equal
IDs within one conversation mean equal content).

Sub-agent requests are interleaved into their conversation's turn sequence in
timestamp order (the parent waits on a sub-agent in Claude Code); the gap before a
turn is ``max(0, t[k] - (t[k-1] + api_time[k-1]))``. Truncation follows the node0
``trunc262k`` rule at ``cap_tokens``: a conversation is cut at its first main request
whose ``in + 1`` exceeds ``cap_tokens``; a sub-agent group at its first such child.
"""

import glob
import json
import os
from array import array

# Token IDs used for synthetic blocks: below every Qwen2/Qwen3 special token.
_TOK_LO, _TOK_HI = 1000, 150000


class WekaPrompt:
    """One request's prompt, materialized lazily from its block hash IDs."""

    __slots__ = ("conv", "hashes", "n_in", "block_size")

    def __init__(self, conv, hashes, n_in, block_size):
        self.conv = conv
        self.hashes = array("I", hashes)
        self.n_in = n_in
        self.block_size = block_size

    def token_ids(self, cache=None):
        """Token IDs for this prompt: block ``h`` of conversation ``c`` is a fixed
        pseudo-random token block derived from ``(c, h)`` by a vectorized
        splitmix64-style hash, so equal hash IDs in one conversation give
        identical tokens (prefix reuse) and different conversations differ.
        ``cache`` is accepted for API compatibility and unused."""
        import numpy as np
        bs = self.block_size
        h = np.frombuffer(self.hashes, dtype=np.uint32).astype(np.uint64)
        pos = np.arange(bs, dtype=np.uint64)
        with np.errstate(over="ignore"):
            x = (np.uint64(self.conv) * np.uint64(0x9E3779B97F4A7C15)
                 + h[:, None] * np.uint64(0xBF58476D1CE4E5B9)
                 + pos[None, :] * np.uint64(0x94D049BB133111EB))
            x ^= x >> np.uint64(30)
            x *= np.uint64(0xBF58476D1CE4E5B9)
            x ^= x >> np.uint64(27)
            x *= np.uint64(0x94D049BB133111EB)
            x ^= x >> np.uint64(31)
        ids = (x % np.uint64(_TOK_HI - _TOK_LO) + np.uint64(_TOK_LO)).astype(np.int64)
        return ids.reshape(-1)[: self.n_in].tolist()


def is_weka_dir(trace_dir):
    """True when the first JSON file in ``trace_dir`` is a weka_trace conversation."""
    paths = sorted(glob.glob(os.path.join(trace_dir, "*.json")))
    if not paths:
        return False
    with open(paths[0]) as f:
        d = json.load(f)
    return isinstance(d, dict) and "requests" in d and "block_size" in d


def load_weka_convs(trace_dir, num_convs=None, cap_tokens=131072 - 512,
                    max_output_tokens=None):
    """Return ``(convs, span_durations)``.

    Each conversation is a list of turn tuples ``(WekaPrompt, max_tokens, delay_s)``
    in timestamp order; ``span_durations`` is the parallel list of recorded
    ``api_time`` per turn. ``max_output_tokens`` (if set) clamps each turn's ``out``.
    """
    paths = sorted(glob.glob(os.path.join(trace_dir, "*.json")))
    if num_convs:
        paths = paths[:num_convs]
    convs, durations = [], []
    for ci, path in enumerate(paths):
        with open(path) as f:
            d = json.load(f)
        bs = int(d.get("block_size", 64))
        flat = []  # (t, api_time, in, out, hash_ids)
        for r in d.get("requests", []):
            if r.get("type") == "subagent":
                for c in r.get("requests", []):
                    if c.get("in", 0) + 1 > cap_tokens:
                        break
                    flat.append((c["t"], c.get("api_time", 0.0), c["in"],
                                 c.get("out", 1), c["hash_ids"]))
                continue
            if "in" not in r:
                continue
            if r["in"] + 1 > cap_tokens:
                break
            flat.append((r["t"], r.get("api_time", 0.0), r["in"], r.get("out", 1),
                         r["hash_ids"]))
        if not flat:
            continue
        flat.sort(key=lambda x: x[0])
        turns, durs = [], []
        prev_end = None
        for t, api, n_in, out, hashes in flat:
            delay = 0.0 if prev_end is None else max(0.0, t - prev_end)
            mt = max(1, int(out))
            if max_output_tokens:
                mt = min(mt, max_output_tokens)
            turns.append((WekaPrompt(ci, hashes, int(n_in), bs), mt, delay))
            durs.append(max(0.0, float(api)))
            prev_end = t + api
        convs.append(turns)
        durations.append(durs)
    return convs, durations
