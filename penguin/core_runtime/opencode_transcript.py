"""OpenCode transcript persistence helpers.

These helpers own the deterministic transcript mutation rules used by
``PenguinCore`` when replaying OpenCode message and part events into session
history.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import os
from typing import Any

from penguin.core_runtime.opencode_bridge import normalize_optional_string
from penguin.system.runtime_events import redact_runtime_payload

TRANSCRIPT_KEY = "_opencode_transcript_v1"
DEFAULT_TRANSCRIPT_TOOL_OUTPUT_MAX_CHARS = 4_000
TRANSCRIPT_EVENT_TYPES = frozenset(
    {
        "message.updated",
        "message.part.updated",
        "message.part.removed",
        "message.removed",
    }
)

AssistantInfoFactory = Callable[[str, str], dict[str, Any]]

__all__ = [
    "TRANSCRIPT_EVENT_TYPES",
    "TRANSCRIPT_KEY",
    "AssistantInfoFactory",
    "TranscriptEventResult",
    "abort_running_tool_parts",
    "apply_transcript_event",
    "resolve_event_session_id",
]


@dataclass(frozen=True)
class TranscriptEventResult:
    """Result of applying an OpenCode transcript event."""

    mark_modified: bool
    should_save: bool


def abort_running_tool_parts(
    *,
    metadata: Any,
    ended_at_ms: int,
    reason: str,
) -> list[dict[str, Any]]:
    """Finalize persisted tool parts that were left running.

    A restarted process cannot reconstruct the in-memory adapter state that
    originally owned these parts. Explicit session abort therefore needs to
    reconcile the durable transcript as well as the current runtime state.
    """

    if not isinstance(metadata, dict):
        return []
    transcript = metadata.get(TRANSCRIPT_KEY)
    if not isinstance(transcript, dict):
        return []
    messages = transcript.get("messages")
    if not isinstance(messages, dict):
        return []

    aborted_parts: list[dict[str, Any]] = []
    for entry in messages.values():
        if not isinstance(entry, dict):
            continue
        parts = entry.get("parts")
        if not isinstance(parts, dict):
            continue
        for part in parts.values():
            if not isinstance(part, dict) or part.get("type") != "tool":
                continue
            state = part.get("state")
            if not isinstance(state, dict) or state.get("status") != "running":
                continue

            input_data = state.get("input")
            time_data = state.get("time")
            start_time = (
                time_data.get("start")
                if isinstance(time_data, dict)
                and isinstance(time_data.get("start"), int)
                else ended_at_ms
            )
            raw_metadata = state.get("metadata")
            part_metadata = (
                dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
            )
            part_metadata["aborted"] = True
            part["state"] = {
                "status": "error",
                "input": input_data if isinstance(input_data, dict) else {},
                "time": {"start": start_time, "end": ended_at_ms},
                "error": reason,
                "metadata": part_metadata,
            }
            aborted_parts.append(part)

    return aborted_parts


def resolve_event_session_id(
    event_type: str,
    properties: Mapping[str, Any],
) -> str | None:
    """Resolve the session id for an OpenCode transcript event."""

    if event_type not in TRANSCRIPT_EVENT_TYPES:
        return None

    session_id = normalize_optional_string(properties.get("sessionID"))
    part = properties.get("part")
    if not session_id and isinstance(part, Mapping):
        session_id = normalize_optional_string(part.get("sessionID"))

    if not session_id or session_id == "unknown":
        return None
    return session_id


def apply_transcript_event(
    *,
    metadata: Any,
    event_type: str,
    properties: Mapping[str, Any],
    session_id: str,
    assistant_info_factory: AssistantInfoFactory,
) -> TranscriptEventResult:
    """Apply an OpenCode message or part event to session transcript metadata."""

    if event_type not in TRANSCRIPT_EVENT_TYPES or not isinstance(metadata, dict):
        return TranscriptEventResult(mark_modified=False, should_save=False)

    transcript = metadata.get(TRANSCRIPT_KEY)
    if not isinstance(transcript, dict):
        transcript = {"messages": {}, "order": []}
        metadata[TRANSCRIPT_KEY] = transcript

    messages = transcript.get("messages")
    if not isinstance(messages, dict):
        messages = {}
        transcript["messages"] = messages

    order = transcript.get("order")
    if not isinstance(order, list):
        order = []
        transcript["order"] = order

    if event_type == "message.updated":
        return _apply_message_updated(transcript, messages, order, properties)

    if event_type == "message.part.updated":
        return _apply_part_updated(
            messages,
            order,
            properties,
            session_id=session_id,
            assistant_info_factory=assistant_info_factory,
        )

    if event_type == "message.part.removed":
        return _apply_part_removed(messages, properties)

    if event_type == "message.removed":
        return _apply_message_removed(transcript, messages, order, properties)

    return TranscriptEventResult(mark_modified=False, should_save=False)


def _apply_message_updated(
    transcript: dict[str, Any],
    messages: dict[Any, Any],
    order: list[Any],
    properties: Mapping[str, Any],
) -> TranscriptEventResult:
    message_id = properties.get("id")
    if not message_id:
        return TranscriptEventResult(mark_modified=False, should_save=False)

    entry = messages.get(message_id)
    if not isinstance(entry, dict):
        entry = {}
    parts = entry.get("parts")
    if not isinstance(parts, dict):
        parts = {}
    part_order = entry.get("part_order")
    if not isinstance(part_order, list):
        part_order = []

    redacted_properties, _ = redact_runtime_payload(dict(properties))
    if isinstance(redacted_properties, dict):
        entry["info"] = redacted_properties
    else:
        entry["info"] = dict(properties)
    entry["parts"] = parts
    entry["part_order"] = part_order
    messages[message_id] = entry
    if message_id not in order:
        order.append(message_id)
    transcript["order"] = order

    time_data = properties.get("time")
    should_save = isinstance(time_data, dict) and bool(time_data.get("completed"))
    return TranscriptEventResult(mark_modified=True, should_save=should_save)


def _bound_transcript_text(value: Any, max_chars: int) -> Any:
    if not isinstance(value, str) or max_chars <= 0 or len(value) <= max_chars:
        return value
    head_len = max(1, int(max_chars * 0.6))
    tail_len = max(0, max_chars - head_len - 80)
    omitted = len(value) - head_len - tail_len
    marker = f"\n... [{omitted} chars omitted in transcript; full output retained in session messages] ...\n"
    if tail_len > 0:
        return value[:head_len] + marker + value[-tail_len:]
    return value[:head_len] + marker


def _compact_tool_part_for_transcript(part: dict[str, Any]) -> dict[str, Any]:
    """Bound oversized duplicated tool outputs persisted inside session metadata."""
    if part.get("type") != "tool":
        return part
    state = part.get("state")
    if not isinstance(state, dict):
        return part
    raw_cap = os.getenv("PENGUIN_TRANSCRIPT_TOOL_MAX_CHARS")
    try:
        max_chars = (
            int(raw_cap)
            if raw_cap is not None and raw_cap.strip() != ""
            else DEFAULT_TRANSCRIPT_TOOL_OUTPUT_MAX_CHARS
        )
    except ValueError:
        max_chars = DEFAULT_TRANSCRIPT_TOOL_OUTPUT_MAX_CHARS
    if max_chars <= 0:
        return part

    compacted_state = dict(state)
    changed = False
    for key in ("output", "error"):
        val = compacted_state.get(key)
        if isinstance(val, str) and len(val) > max_chars:
            compacted_state[key] = _bound_transcript_text(val, max_chars)
            changed = True
    meta = compacted_state.get("metadata")
    if isinstance(meta, dict):
        compacted_meta = dict(meta)
        meta_changed = False
        for key in ("output", "stdout", "stderr", "diff"):
            val = compacted_meta.get(key)
            if isinstance(val, str) and len(val) > max_chars:
                compacted_meta[key] = _bound_transcript_text(val, max_chars)
                meta_changed = True
        if meta_changed:
            compacted_state["metadata"] = compacted_meta
            changed = True
    if not changed:
        return part
    compacted = dict(part)
    compacted["state"] = compacted_state
    return compacted


def _apply_part_updated(
    messages: dict[Any, Any],
    order: list[Any],
    properties: Mapping[str, Any],
    *,
    session_id: str,
    assistant_info_factory: AssistantInfoFactory,
) -> TranscriptEventResult:
    part = properties.get("part")
    if not isinstance(part, Mapping):
        return TranscriptEventResult(mark_modified=False, should_save=False)

    message_id = part.get("messageID")
    part_id = part.get("id")
    if not message_id or not part_id:
        return TranscriptEventResult(mark_modified=False, should_save=False)

    entry = messages.get(message_id)
    if not isinstance(entry, dict):
        entry = {
            "info": assistant_info_factory(str(message_id), session_id),
            "parts": {},
            "part_order": [],
        }
        messages[message_id] = entry
        if message_id not in order:
            order.append(message_id)

    parts = entry.get("parts")
    if not isinstance(parts, dict):
        parts = {}
        entry["parts"] = parts
    part_order = entry.get("part_order")
    if not isinstance(part_order, list):
        part_order = []
        entry["part_order"] = part_order

    redacted_part, _ = redact_runtime_payload(dict(part))
    stored_part = redacted_part if isinstance(redacted_part, dict) else dict(part)
    parts[part_id] = _compact_tool_part_for_transcript(stored_part)
    if part_id not in part_order:
        part_order.append(part_id)

    state = part.get("state")
    should_save = (
        part.get("type") == "tool"
        and isinstance(state, Mapping)
        and state.get("status") in {"completed", "error"}
    )
    return TranscriptEventResult(mark_modified=True, should_save=should_save)


def _apply_part_removed(
    messages: dict[Any, Any],
    properties: Mapping[str, Any],
) -> TranscriptEventResult:
    message_id = properties.get("messageID")
    part_id = properties.get("partID")
    if not message_id or not part_id:
        return TranscriptEventResult(mark_modified=False, should_save=False)

    entry = messages.get(message_id)
    if not isinstance(entry, dict):
        return TranscriptEventResult(mark_modified=False, should_save=False)

    parts = entry.get("parts")
    if isinstance(parts, dict):
        parts.pop(part_id, None)
    part_order = entry.get("part_order")
    if isinstance(part_order, list):
        entry["part_order"] = [item for item in part_order if item != part_id]

    return TranscriptEventResult(mark_modified=True, should_save=False)


def _apply_message_removed(
    transcript: dict[str, Any],
    messages: dict[Any, Any],
    order: list[Any],
    properties: Mapping[str, Any],
) -> TranscriptEventResult:
    message_id = properties.get("messageID")
    if not message_id:
        return TranscriptEventResult(mark_modified=False, should_save=False)

    messages.pop(message_id, None)
    transcript["order"] = [item for item in order if item != message_id]
    return TranscriptEventResult(mark_modified=True, should_save=False)
