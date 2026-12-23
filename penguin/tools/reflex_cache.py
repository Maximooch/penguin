"""L0 Reflex Cache: mine Trace v1 JSONL logs into zero-LLM fast-path rules.

Inspired by biological reflex arcs, this module scans append-only ``trace-v1``
JSONL files for recurring tool transition sequences (e.g. ``list_files`` ->
``read_file`` or ``grep_search`` -> ``read_file``) and compiles deterministic
L0 reflex entries that can be queried in microseconds with zero LLM cost.
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "ReflexCache",
    "ReflexCacheStats",
    "ReflexRule",
    "mine_trace_v1_reflexes",
]


@dataclass(frozen=True)
class ReflexRule:
    """One compiled L0 reflex transition mined from real traces."""

    trigger_tool: str
    next_tool: str
    support: int
    confidence: float
    avg_next_exec_ms: float
    read_only_safe: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "trigger_tool": self.trigger_tool,
            "next_tool": self.next_tool,
            "support": self.support,
            "confidence": round(self.confidence, 4),
            "avg_next_exec_ms": round(self.avg_next_exec_ms, 2),
            "read_only_safe": self.read_only_safe,
        }


@dataclass
class ReflexCacheStats:
    """Hit/miss telemetry for ``ReflexCache``."""

    lookups: int = 0
    hits: int = 0
    misses: int = 0

    @property
    def hit_rate(self) -> float:
        return (self.hits / self.lookups) if self.lookups else 0.0


def mine_trace_v1_reflexes(
    paths: Iterable[str | Path],
    *,
    min_support: int = 3,
    min_confidence: float = 0.5,
    only_read_only: bool = False,
) -> list[ReflexRule]:
    """Mine recurring tool-to-tool transitions from Trace v1 JSONL files."""
    by_session: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw_path in paths:
        path = Path(raw_path).expanduser()
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("kind") != "tool_call":
                continue
            tool_name = str(row.get("tool_name") or "").strip()
            if not tool_name:
                continue
            sid = str(row.get("session_id") or "default")
            by_session[sid].append(row)

    trigger_totals: Counter[str] = Counter()
    pair_counts: Counter[tuple[str, str]] = Counter()
    next_exec_ms: dict[tuple[str, str], list[float]] = defaultdict(list)
    next_read_only: dict[tuple[str, str], bool] = {}

    for rows in by_session.values():
        rows.sort(key=lambda r: float(r.get("timestamp") or 0.0))
        for prev, nxt in zip(rows, rows[1:]):
            t1 = str(prev.get("tool_name") or "").strip()
            t2 = str(nxt.get("tool_name") or "").strip()
            if not t1 or not t2:
                continue
            trigger_totals[t1] += 1
            pair = (t1, t2)
            pair_counts[pair] += 1
            next_exec_ms[pair].append(float(nxt.get("exec_ms") or 0.0))
            is_ro = str(nxt.get("concurrency_class") or "") == "read_only"
            next_read_only[pair] = next_read_only.get(pair, True) and is_ro

    rules: list[ReflexRule] = []
    for (t1, t2), count in pair_counts.items():
        if count < min_support:
            continue
        total = trigger_totals[t1]
        conf = count / total if total else 0.0
        if conf < min_confidence:
            continue
        ro_safe = bool(next_read_only.get((t1, t2), False))
        if only_read_only and not ro_safe:
            continue
        timings = next_exec_ms[(t1, t2)]
        avg_ms = sum(timings) / len(timings) if timings else 0.0
        rules.append(
            ReflexRule(
                trigger_tool=t1,
                next_tool=t2,
                support=count,
                confidence=conf,
                avg_next_exec_ms=avg_ms,
                read_only_safe=ro_safe,
            )
        )

    rules.sort(key=lambda r: (-r.support, -r.confidence, r.trigger_tool, r.next_tool))
    return rules


class ReflexCache:
    """In-memory L0 reflex table for microsecond fast-path lookups."""

    def __init__(self, rules: Sequence[ReflexRule] = ()) -> None:
        self._by_trigger: dict[str, list[ReflexRule]] = defaultdict(list)
        self.stats = ReflexCacheStats()
        for rule in rules:
            self.add_rule(rule)

    def add_rule(self, rule: ReflexRule) -> None:
        bucket = self._by_trigger[rule.trigger_tool]
        bucket.append(rule)
        bucket.sort(key=lambda r: (-r.confidence, -r.support))

    @classmethod
    def from_trace_files(
        cls,
        paths: Iterable[str | Path],
        *,
        min_support: int = 3,
        min_confidence: float = 0.5,
        only_read_only: bool = False,
    ) -> ReflexCache:
        rules = mine_trace_v1_reflexes(
            paths,
            min_support=min_support,
            min_confidence=min_confidence,
            only_read_only=only_read_only,
        )
        return cls(rules)

    def suggest(
        self,
        trigger_tool: str,
        *,
        min_confidence: float = 0.6,
        read_only_only: bool = True,
    ) -> ReflexRule | None:
        """Return the highest-confidence L0 reflex for ``trigger_tool``, if any."""
        self.stats.lookups += 1
        for rule in self._by_trigger.get(trigger_tool, ()):
            if rule.confidence < min_confidence:
                continue
            if read_only_only and not rule.read_only_safe:
                continue
            self.stats.hits += 1
            return rule
        self.stats.misses += 1
        return None

    def rules(self) -> list[ReflexRule]:
        out: list[ReflexRule] = []
        for bucket in self._by_trigger.values():
            out.extend(bucket)
        out.sort(key=lambda r: (-r.support, -r.confidence))
        return out

    def summary(self) -> dict[str, Any]:
        all_rules = self.rules()
        return {
            "rule_count": len(all_rules),
            "lookups": self.stats.lookups,
            "hits": self.stats.hits,
            "misses": self.stats.misses,
            "hit_rate": round(self.stats.hit_rate, 4),
            "top_rules": [r.to_dict() for r in all_rules[:10]],
        }


def _main(argv: Sequence[str]) -> int:
    if not argv:
        print("Usage: uv run python -m penguin.tools.reflex_cache <trace-v1.jsonl> [...]")
        return 2
    cache = ReflexCache.from_trace_files(argv, min_support=2, min_confidence=0.4)
    print(json.dumps(cache.summary(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
