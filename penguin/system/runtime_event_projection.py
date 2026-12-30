"""Build the bounded metadata view allowed in the durable runtime ledger.

Treat all event producers, including extensions, as sources of private data.
Only known scalar fields cross the persistence boundary. Live delivery still
uses the original envelope.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from collections.abc import Mapping
from typing import Any

from penguin.system.runtime_events import (
    RUNTIME_EVENT_CATEGORIES,
    RUNTIME_EVENT_SCHEMA_VERSION,
    event_category,
)

__all__ = ["directory_key", "ledger_identifier", "project_runtime_event"]

_ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}")
_MODEL = re.compile(r"[A-Za-z0-9_.:-]+(?:/[A-Za-z0-9_.:-]+){0,3}")
_SECRET = re.compile(
    r"(?:^|[^a-z0-9])(?:sk[-_]|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|"
    r"akia[A-Z0-9]{16}|asia[A-Z0-9]{16}|eyJ[\w-]+\.[\w-]+\.|"
    r"(?:auth(?:orization)?|bearer|basic|password|secret|token|api[_-]?key)[:_-])",
    re.I,
)
_SCOPE = frozenset(
    (
        "session_id",
        "conversation_id",
        "agent_id",
        "task_id",
        "run_id",
        "project_id",
        "provider_id",
        "model_id",
    )
)
_CORRELATION = frozenset(("request_id", "trace_id", "parent_event_id"))
_IDENTIFIERS = (
    frozenset(
        (
            "id",
            "sessionID",
            "agentID",
            "messageID",
            "partID",
            "callID",
            "requestID",
            "attempt_group_id",
            "diagnostic_id",
            "parentID",
            "providerID",
            "modelID",
            "tool",
            "taskID",
            "runID",
            "projectID",
        )
    )
    | _SCOPE
)
_VALUES = {
    "category": frozenset(
        (
            "auth",
            "billing",
            "reservation",
            "empty_response",
            "rate_limit",
            "timeout",
            "network",
            "bad_request",
            "provider_unavailable",
            "runtime",
            "unknown",
        )
    ),
    "role": frozenset(("system", "user", "assistant", "tool", "developer")),
    "type": frozenset(
        (
            "text",
            "reasoning",
            "tool",
            "file",
            "step-start",
            "step-finish",
            "subtask",
            "patch",
            "snapshot",
            "busy",
            "idle",
            "retry",
            "error",
            "running",
            "completed",
            "failed",
            "interrupted",
            "cancelled",
        )
    ),
    "status": frozenset(
        (
            "active",
            "paused",
            "blocked",
            "complete",
            "budget_limited",
            "usage_limited",
            "time_budget_reached",
            "uncertain_tool_outcome",
            "pending",
            "running",
            "completed",
            "failed",
            "error",
            "interrupted",
            "cancelled",
            "canceled",
            "timed_out",
            "stopped",
            "busy",
            "idle",
        )
    ),
    "finish": frozenset(
        (
            "stop",
            "length",
            "tool_calls",
            "tool-calls",
            "content_filter",
            "end_turn",
            "max_tokens",
            "error",
            "cancelled",
            "unknown",
            "other",
        )
    ),
}
_NUMERIC = frozenset(
    (
        "cost",
        "duration",
        "duration_ms",
        "elapsed_ms",
        "attempt",
        "iterations",
        "action_count",
        "time_budget_seconds",
        "max_attempts",
        "retry_after_seconds",
        "tokens",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "max_tokens",
        "used_tokens",
        "percent_used",
        "created",
        "completed",
        "start",
        "end",
        "updated",
        "time",
        "sequence",
    )
)
_METRICS = frozenset(
    ("input", "output", "reasoning", "total", "read", "write", "cache")
)
_CHILDREN = {
    "payload": {
        "part",
        "info",
        "time",
        "status",
        "tokens",
        "token_usage",
        "context_window",
    },
    "info": {"time", "tokens", "token_usage", "status"},
    "part": {"state", "time", "tokens"},
    "state": {"time", "metadata"},
    "tokens": {"cache"},
    "token_usage": {"cache"},
}


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def directory_key(directory: str) -> str:
    """Preserve directory equality filtering without storing private paths."""
    return _digest(os.path.normcase(os.path.normpath(directory)))


def ledger_identifier(value: Any, *, model: bool = False) -> str | None:
    """Keep bounded opaque IDs, replacing suspicious or secret-shaped values."""
    if not isinstance(value, str) or not value:
        return None
    pattern = _MODEL if model else _ID
    if len(value) > 256 or not pattern.fullmatch(value) or _SECRET.search(value):
        return f"private:{_digest(value)}"
    return value


def _identifiers(value: Any, keys: frozenset[str]) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {
        key: label
        for key in keys
        if (label := ledger_identifier(value.get(key), model=key == "model_id"))
    }


def _number(value: Any) -> bool:
    return (type(value) is int and -(2**63) <= value < 2**63) or (
        type(value) is float and math.isfinite(value)
    )


def _payload(value: Mapping[str, Any], node: str = "payload") -> dict[str, Any]:
    """Copy only known paths, never arbitrary subtrees, metadata, or text."""
    result: dict[str, Any] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            continue
        if key in _CHILDREN.get(node, ()) and isinstance(item, Mapping):
            result[key] = _payload(item, key)
        elif key == "recoverable" and type(item) is bool:
            result[key] = item
        elif key in _NUMERIC and _number(item):
            result[key] = item
        elif node in {"tokens", "token_usage", "cache"}:
            if key in _METRICS and _number(item):
                result[key] = item
        elif node in {"payload", "part", "info", "state", "status", "metadata"}:
            if key in _VALUES and isinstance(item, str) and item in _VALUES[key]:
                result[key] = item
            elif key in _IDENTIFIERS or (node == "metadata" and key == "model"):
                label = ledger_identifier(
                    item, model=key in {"model", "modelID", "model_id"}
                )
                if label:
                    result[key] = label
            elif key == "api_key" and item == "[redacted]":
                result[key] = "[redacted]"
    return result


def project_runtime_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """Return a detached, privacy-safe event for every SQLite column.

    When the projection omits content, reconnecting clients must rehydrate
    through their authorized session endpoint instead of merging a partial row.
    """
    event_id = ledger_identifier(event.get("id"))
    kind = ledger_identifier(event.get("type")) or "runtime.unknown"
    if kind.startswith("private:"):
        kind = "runtime.unknown"
    category = event.get("category")
    if not isinstance(category, str) or category not in RUNTIME_EVENT_CATEGORIES:
        category = event_category(kind)
    scope = _identifiers(event.get("scope"), _SCOPE)
    original = event.get("scope")
    if isinstance(original, Mapping):
        directory = original.get("directory") or original.get("workspace")
        if isinstance(directory, str) and directory:
            scope["directory_key"] = directory_key(directory)
    payload = event.get("payload")
    payload = payload if isinstance(payload, Mapping) else {}
    safe = _payload(payload)
    # Omitting the raw directory alone does not invalidate an otherwise complete
    # status or message reference. Directory filters use the separate digest.
    missing = any(
        key not in ("directory", "workspace") and (key not in safe or safe[key] != item)
        for key, item in payload.items()
    )
    privacy = event.get("privacy")
    missing = missing or (
        isinstance(privacy, Mapping) and privacy.get("requires_resync") is True
    )
    sensitive = missing or (
        isinstance(privacy, Mapping) and privacy.get("redacted") is True
    )
    return {
        "id": event_id,
        "schema_version": RUNTIME_EVENT_SCHEMA_VERSION,
        "type": kind,
        "category": category,
        "source": "penguin.backend",
        "subject": kind,
        "time": _sqlite_int(event.get("time")),
        "stream_id": ledger_identifier(event.get("stream_id")) or "global",
        "sequence": _sqlite_int(event.get("sequence")),
        "scope": scope,
        "correlation": _identifiers(event.get("correlation"), _CORRELATION),
        "actor": {},
        "privacy": {
            "classification": "sensitive" if sensitive else "public",
            "redacted": sensitive,
            "redacted_fields": ["payload"] if sensitive else [],
            "requires_resync": missing,
        },
        "payload": safe,
        "projections": {},
    }


def _sqlite_int(value: Any) -> int:
    return value if type(value) is int and 0 <= value < 2**63 else 0
