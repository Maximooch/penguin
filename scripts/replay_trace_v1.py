"""Offline Trace v1 JSONL replay & benchmark summary harness.

Reads one or more Trace v1 JSONL files emitted by ``penguin/telemetry/trace_v1.py``
and computes:

- Total wall-clock breakdown (LLM vs. tool execution vs. queue wait)
- Actions per second (APS) & eager mid-stream dispatch hit rate
- Prompt prefix cache hit ratio (``cache_read_tokens / input_tokens``)
- L0/L1 watchdog early-abort count
- Concurrency class mix (``read_only`` vs. ``scoped_write`` vs. ``exclusive_body``)

Usage:
    uv run scripts/replay_trace_v1.py path/to/trace-v1-YYYYMMDD.jsonl
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
from typing import Any


def summarize_trace_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute aggregate performance and cache metrics from Trace v1 records."""
    llm_turns = [r for r in records if r.get("kind") == "llm_turn"]
    tool_calls = [r for r in records if r.get("kind") == "tool_call"]
    watchdogs = [r for r in records if r.get("kind") == "watchdog"]
    elastic_cores = [r for r in records if r.get("kind") == "elastic_core"]

    total_llm_ms = sum(float(r.get("exec_ms") or 0.0) for r in llm_turns)
    total_tool_ms = sum(float(r.get("exec_ms") or 0.0) for r in tool_calls)
    total_queue_ms = sum(float(r.get("queue_ms") or 0.0) for r in tool_calls)
    total_wall_ms = total_llm_ms + total_tool_ms

    total_in = sum(int(r.get("input_tokens") or 0) for r in llm_turns)
    total_out = sum(int(r.get("output_tokens") or 0) for r in llm_turns)
    total_cache_read = sum(int(r.get("cache_read_tokens") or 0) for r in llm_turns)
    cache_hit_ratio = (total_cache_read / total_in) if total_in > 0 else 0.0

    eager_count = sum(1 for r in tool_calls if r.get("eager"))
    class_counts = Counter(
        str(r.get("concurrency_class") or "unknown") for r in tool_calls
    )
    tool_counts = Counter(str(r.get("tool_name") or "unknown") for r in tool_calls)
    aps = len(tool_calls) / (total_wall_ms / 1000.0) if total_wall_ms > 0 else 0.0

    e_core_hits = sum(
        1 for r in elastic_cores if bool((r.get("metadata") or {}).get("hit"))
    )
    e_core_misses = len(elastic_cores) - e_core_hits
    e_core_cost_usd = sum(
        float((r.get("metadata") or {}).get("cost_usd") or 0.0)
        for r in elastic_cores
    )
    e_core_wall_saved_ms = sum(
        float((r.get("metadata") or {}).get("wall_saved_ms") or 0.0)
        for r in elastic_cores
    )
    l1_watchdog_aborts = sum(
        1 for r in elastic_cores if bool((r.get("metadata") or {}).get("aborted"))
    )
    peak_surge_width = max(
        (
            int((r.get("metadata") or {}).get("surge_width") or 1)
            for r in elastic_cores
        ),
        default=0,
    )
    spec_hit_rate = (
        (e_core_hits / len(elastic_cores)) if elastic_cores else 0.0
    )

    return {
        "total_records": len(records),
        "llm_turns": len(llm_turns),
        "tool_calls": len(tool_calls),
        "watchdog_aborts": len(watchdogs),
        "l1_watchdog_aborts": l1_watchdog_aborts,
        "total_llm_ms": round(total_llm_ms, 2),
        "total_tool_ms": round(total_tool_ms, 2),
        "total_queue_ms": round(total_queue_ms, 2),
        "llm_time_share": round(
            (total_llm_ms / total_wall_ms) if total_wall_ms > 0 else 0.0, 4
        ),
        "actions_per_second": round(aps, 3),
        "eager_dispatched_calls": eager_count,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "cache_read_tokens": total_cache_read,
        "cache_hit_ratio": round(cache_hit_ratio, 4),
        "concurrency_classes": dict(class_counts),
        "top_tools": dict(tool_counts.most_common(10)),
        "e_core_calls": len(elastic_cores),
        "e_core_hits": e_core_hits,
        "e_core_misses": e_core_misses,
        "speculative_hit_rate": round(spec_hit_rate, 4),
        "e_core_cost_usd": round(e_core_cost_usd, 6),
        "e_core_wall_saved_ms": round(e_core_wall_saved_ms, 2),
        "peak_surge_width": peak_surge_width,
    }


def load_trace_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            records.append(json.loads(stripped))
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description="Summarize a Trace v1 JSONL file.")
    parser.add_argument("trace_file", type=Path, help="Path to trace-v1-*.jsonl")
    parser.add_argument(
        "--session",
        type=str,
        default=None,
        help="Optional session_id filter.",
    )
    args = parser.parse_args()
    records = load_trace_jsonl(args.trace_file)
    if args.session:
        records = [r for r in records if r.get("session_id") == args.session]
    print(json.dumps(summarize_trace_records(records), indent=2))


if __name__ == "__main__":
    main()
