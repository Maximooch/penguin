"""Trace v1 append-only JSONL sink (Penguin Architecture Contract 4).

Records structured, replayable ``llm_turn``, ``tool_call``, and ``watchdog``
spans to an append-only JSONL file for:

- Wall-clock breakdown (LLM vs. tool vs. queue latency)
- Prompt prefix cache hit ratio tracking
- Offline L0/L1/L2/L3 tier labeling and reflex mining
- Deterministic replay benchmarking (``scripts/replay_trace_v1.py``)

Enabled when ``PENGUIN_TRACE_V1_ENABLED=true`` or ``PENGUIN_TRACE_V1_PATH`` is
set. Safe no-op when disabled.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Literal, Optional

from penguin.config import WORKSPACE_PATH

__all__ = [
    "TRACE_V1_SCHEMA_VERSION",
    "TraceEventKind",
    "TraceV1Record",
    "TraceV1Sink",
    "trace_v1_enabled",
    "default_trace_v1_path",
    "get_default_trace_v1_sink",
    "emit_trace_v1",
]

logger = logging.getLogger(__name__)

TRACE_V1_SCHEMA_VERSION = "trace.v1"
TraceEventKind = Literal["llm_turn", "tool_call", "watchdog", "elastic_core"]


def trace_v1_enabled() -> bool:
    """Return True when Trace v1 JSONL recording is enabled via environment."""
    if os.getenv("PENGUIN_TRACE_V1_PATH", "").strip():
        return True
    raw = os.getenv("PENGUIN_TRACE_V1_ENABLED", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def default_trace_v1_path() -> Path:
    """Return the active Trace v1 JSONL file path."""
    override = os.getenv("PENGUIN_TRACE_V1_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return Path(WORKSPACE_PATH).expanduser() / "traces" / f"trace-v1-{stamp}.jsonl"


@dataclass(frozen=True)
class TraceV1Record:
    """One append-only Trace v1 event envelope (Contract 4)."""

    kind: TraceEventKind
    timestamp: float = field(default_factory=time.time)
    schema_version: str = TRACE_V1_SCHEMA_VERSION
    session_id: str = ""
    request_id: str = ""
    turn_index: Optional[int] = None
    provider: str = ""
    model: str = ""
    tier: str = ""
    tool_name: str = ""
    call_id: str = ""
    concurrency_class: str = ""
    eager: bool = False
    queue_ms: float = 0.0
    exec_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_hit_ratio: float = 0.0
    bytes_out: int = 0
    output_hash: str = ""
    confidence: Optional[float] = None
    status: str = "ok"
    outcome: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TraceV1Sink:
    """Thread-safe append-only JSONL writer for Trace v1 records."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._explicit_path = Path(path).expanduser() if path is not None else None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._explicit_path or default_trace_v1_path()

    def write(self, record: TraceV1Record) -> bool:
        """Append ``record`` as one JSON line; returns True if written."""
        target = self.path
        line = json.dumps(record.to_dict(), separators=(",", ":"), default=str)
        try:
            with self._lock:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            return True
        except OSError as exc:
            logger.debug("Failed to write Trace v1 record to %s: %s", target, exc)
            return False


_DEFAULT_SINK = TraceV1Sink()


def get_default_trace_v1_sink() -> TraceV1Sink:
    """Return the process-wide default ``TraceV1Sink``."""
    return _DEFAULT_SINK


def emit_trace_v1(record: TraceV1Record) -> bool:
    """Emit a ``TraceV1Record`` if Trace v1 recording is enabled."""
    if not trace_v1_enabled():
        return False
    return _DEFAULT_SINK.write(record)
