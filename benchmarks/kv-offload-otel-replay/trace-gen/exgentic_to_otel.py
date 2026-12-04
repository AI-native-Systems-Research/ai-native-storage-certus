#!/usr/bin/env python3
"""exgentic_to_otel.py — convert Exgentic/agent-llm-traces-v2 (parquet, one agent
session per row) into the per-conversation OTel JSON corpus the OTel replay
drivers read (``benchmarks/kv-offload-replay/otel_corpus.py``), i.e. the same
layout as /mnt/certus1/otel-syn-m2000-n32-weka/conv_NNNNN.json.

    python3 exgentic_to_otel.py <raw_dir> <out_dir> [--benchmarks swebench,appworld]
        [--no-prefix] [--max-sessions-per-benchmark N]

<raw_dir> is the downloaded dataset (contains data/train/*.parquet). Output:
<out_dir>/<benchmark>/conv_NNNNN.json (sessions sorted by session_id) plus
<out_dir>/<benchmark>/index.tsv and <out_dir>/CONVERSION.md.

Per session, each surviving chat span becomes one replay turn:
  * failed calls (status.code == 2) are dropped;
  * the turn text is every non-assistant message after the LAST assistant message
    of the span's input (the new user prompt and/or tool results since the model
    last spoke), multi-part content flattened to text; ``tool`` role -> ``user``.
    Spans whose input ends on an assistant message (no new input) are dropped;
  * unless --no-prefix, the session's system instructions and tool definitions
    are prepended to the FIRST turn, so the replay rebuilds the agent's large
    shared prefix (the loader keeps only the new user text per turn and rebuilds
    history from the model's own generations);
  * gen_ai.request.max_tokens is set to the recorded usage.output_tokens (as in
    the m2000 corpus), so the replay generates the recorded output length;
  * start/end times are kept, so the loader's inter-turn delay is the recorded
    tool / think gap.
Only gen_ai.input.messages holds the reduced turn (one user message), so the
corpus is linear in turns rather than quadratic like the source.
"""

import argparse
import collections
import glob
import json
import os
import sys

import pyarrow.parquet as pq


def flatten_parts(msg):
    """Multi-part OTel GenAI message -> plain text."""
    if isinstance(msg.get("content"), str):
        return msg["content"]
    out = []
    for p in msg.get("parts") or []:
        t = p.get("type")
        if t == "text":
            out.append(str(p.get("content", "")))
        elif t == "tool_call_response":
            r = p.get("result", p.get("response", ""))
            out.append(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False))
        elif t == "tool_call":
            args = p.get("arguments", "")
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            out.append(f"{p.get('name', 'tool')}({args})")
        else:
            out.append(json.dumps(p, ensure_ascii=False))
    return "\n".join(x for x in out if x)


def new_turn_text(msgs):
    """Text of the non-assistant messages after the last assistant message."""
    last_asst = max((i for i, m in enumerate(msgs) if m.get("role") == "assistant"), default=-1)
    tail = [m for m in msgs[last_asst + 1:] if m.get("role") in ("user", "tool", "system")]
    if not tail:
        return None
    return "\n\n".join(t for t in (flatten_parts(m) for m in tail) if t) or None


def prefix_text(attrs):
    parts = []
    si = attrs.get("gen_ai.system_instructions")
    if si:
        try:
            v = json.loads(si)
            si = "\n".join(flatten_parts(x) if isinstance(x, dict) else str(x)
                           for x in (v if isinstance(v, list) else [v]))
        except (TypeError, json.JSONDecodeError):
            pass
        parts.append(f"[system]\n{si}")
    td = attrs.get("gen_ai.tool.definitions")
    if td:
        parts.append(f"[tools]\n{td}")
    return "\n\n".join(parts)


def convert_session(row, with_prefix, stats):
    spans = sorted(row["spans"] or [], key=lambda s: s.get("start_time") or "")
    out_spans = []
    prefix_done = not with_prefix
    for sp in spans:
        stats["spans_in"] += 1
        if (sp.get("status") or {}).get("code") == 2:
            stats["dropped_failed"] += 1
            continue
        a = sp["attributes"]
        try:
            msgs = json.loads(a["gen_ai.input.messages"])
        except (TypeError, json.JSONDecodeError):
            stats["dropped_bad_json"] += 1
            continue
        text = new_turn_text(msgs)
        if text is None:
            stats["dropped_no_new_input"] += 1
            continue
        if not prefix_done:
            pre = prefix_text(a)
            if pre:
                text = pre + "\n\n" + text
            prefix_done = True
        out_tok = int(a.get("gen_ai.usage.output_tokens") or 0)
        try:
            out_msgs = json.loads(a.get("gen_ai.output.messages") or "[]")
            out_text = "\n".join(flatten_parts(m) for m in out_msgs if isinstance(m, dict))
        except (TypeError, json.JSONDecodeError):
            out_text = ""
        out_spans.append({
            "span_id": sp.get("span_id"),
            "trace_id": sp.get("trace_id"),
            "name": f"chat {a.get('gen_ai.request.model') or ''}".strip(),
            "start_time": sp.get("start_time"),
            "end_time": sp.get("end_time") or sp.get("start_time"),
            "status": sp.get("status"),
            "attributes": {
                "gen_ai.request.model": a.get("gen_ai.request.model"),
                "gen_ai.usage.input_tokens": a.get("gen_ai.usage.input_tokens"),
                "gen_ai.usage.output_tokens": out_tok,
                "gen_ai.request.max_tokens": max(1, out_tok),
                "gen_ai.input.messages": json.dumps([{"role": "user", "content": text}],
                                                    ensure_ascii=False),
                "gen_ai.output.messages": json.dumps([{"role": "assistant", "content": out_text}],
                                                     ensure_ascii=False),
            },
        })
        stats["spans_out"] += 1
    return out_spans


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("raw_dir")
    ap.add_argument("out_dir")
    ap.add_argument("--benchmarks", default="", help="comma list; default all")
    ap.add_argument("--no-prefix", action="store_true",
                    help="do not prepend system instructions + tool definitions to turn 0")
    ap.add_argument("--max-sessions-per-benchmark", type=int, default=0)
    args = ap.parse_args()

    want = {b for b in args.benchmarks.split(",") if b}
    files = sorted(glob.glob(os.path.join(args.raw_dir, "data", "train", "*.parquet")))
    if not files:
        sys.exit(f"no parquet shards under {args.raw_dir}/data/train")
    if os.path.exists(args.out_dir) and os.listdir(args.out_dir):
        sys.exit(f"refusing to write into non-empty {args.out_dir}")

    cols = ["session_id", "run_id", "harness", "benchmark", "benchmark_subset", "models",
            "success", "score", "collected_at", "spans"]
    by_bench = collections.defaultdict(list)
    stats = collections.Counter()
    for f in files:
        pf = pq.ParquetFile(f)
        for rg in range(pf.num_row_groups):
            for row in pf.read_row_group(rg, columns=cols).to_pylist():
                if want and row["benchmark"] not in want:
                    continue
                stats["sessions_in"] += 1
                spans = convert_session(row, not args.no_prefix, stats)
                if not spans:
                    stats["sessions_empty"] += 1
                    continue
                by_bench[row["benchmark"]].append((row, spans))

    os.makedirs(args.out_dir, exist_ok=True)
    summary = []
    for bench in sorted(by_bench):
        items = sorted(by_bench[bench], key=lambda x: x[0]["session_id"])
        if args.max_sessions_per_benchmark:
            items = items[:args.max_sessions_per_benchmark]
        d = os.path.join(args.out_dir, bench)
        os.makedirs(d)
        turns_list = []
        with open(os.path.join(d, "index.tsv"), "w") as idx:
            idx.write("file\tsession_id\tharness\tmodel\tsubset\tsuccess\tturns\tmax_input_tokens\n")
            for i, (row, spans) in enumerate(items):
                name = f"conv_{i:05d}.json"
                with open(os.path.join(d, name), "w") as fo:
                    json.dump({
                        "trace_id": spans[0]["trace_id"],
                        "source_id": row["session_id"],
                        "span_count": len(spans),
                        "collected_at": row["collected_at"],
                        "source": "Exgentic/agent-llm-traces-v2",
                        "benchmark": bench,
                        "harness": row["harness"],
                        "models": row["models"],
                        "spans": spans,
                    }, fo, ensure_ascii=False)
                mx = max((s["attributes"]["gen_ai.usage.input_tokens"] or 0) for s in spans)
                idx.write(f"{name}\t{row['session_id']}\t{row['harness']}\t{','.join(row['models'] or [])}\t"
                          f"{row['benchmark_subset']}\t{row['success']}\t{len(spans)}\t{mx}\n")
                turns_list.append(len(spans))
        t = sorted(turns_list)
        summary.append((bench, len(t), sum(t), t[len(t) // 2], t[-1]))

    with open(os.path.join(args.out_dir, "CONVERSION.md"), "w") as fo:
        fo.write("# Exgentic/agent-llm-traces-v2 -> OTel replay corpus\n\n")
        fo.write(f"Converted by benchmarks/kv-offload-otel-replay/trace-gen/exgentic_to_otel.py "
                 f"(prefix on turn 0: {not args.no_prefix}). See the script docstring for the rules.\n\n")
        fo.write("| benchmark | sessions | turns | turns/session median | max |\n|---|---|---|---|---|\n")
        for b, n, tt, med, mx in summary:
            fo.write(f"| {b} | {n} | {tt} | {med} | {mx} |\n")
        fo.write("\n| counter | value |\n|---|---|\n")
        for k in sorted(stats):
            fo.write(f"| {k} | {stats[k]} |\n")
    print(open(os.path.join(args.out_dir, "CONVERSION.md")).read())


if __name__ == "__main__":
    main()
