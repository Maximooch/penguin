"""Validate historical native calls before rendering a provider's wire format."""

from __future__ import annotations

import json
from typing import Any

__all__ = ["repair_tool_replay"]


def _identifier(value: Any) -> str:
    """Match opaque identifiers exactly, without making two bad IDs equivalent."""
    if (
        isinstance(value, str)
        and value
        and all(c.isprintable() and not c.isspace() for c in value)
    ):
        return value
    return ""


def _arguments(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value
    if value is None or value == "":
        return "{}"
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _identity_conflicts(messages: list[dict[str, Any]]) -> set[str]:
    """Detect conflicting reuses even across turns and legacy result records."""
    names: dict[str, str] = {}
    arguments: dict[str, str] = {}
    rejected: set[str] = set()

    def record(call_id: str, name: Any, raw: Any) -> None:
        if not call_id or call_id in rejected:
            return
        if name is not None:
            if not _identifier(name) or names.setdefault(call_id, name) != name:
                rejected.add(call_id)
                return
        if raw is None:
            return
        try:
            parsed = json.loads(_arguments(raw))
            if not isinstance(parsed, dict):
                rejected.add(call_id)
                return
            signature = json.dumps(parsed, sort_keys=True, allow_nan=False)
        except (ValueError, TypeError, RecursionError, OverflowError):
            rejected.add(call_id)
            return
        if arguments.setdefault(call_id, signature) != signature:
            rejected.add(call_id)

    for message in messages:
        if message.get("role") == "tool":
            call_id = _identifier(message.get("tool_call_id"))
            record(
                call_id,
                message.get("name") or message.get("action_type"),
                message.get("tool_arguments"),
            )
            if message.get("name") and message.get("action_type"):
                record(call_id, message["action_type"], None)
            continue
        calls = message.get("tool_calls")
        if message.get("role") != "assistant" or not isinstance(calls, list):
            continue
        seen: set[str] = set()
        for call in calls:
            if not isinstance(call, dict):
                continue
            call_id = _identifier(call.get("id"))
            function = call.get("function")
            if (
                call_id in seen
                or call.get("type", "function") != "function"
                or not isinstance(function, dict)
                or not _identifier(function.get("name"))
            ):
                rejected.add(call_id)
                continue
            seen.add(call_id)
            raw = function.get("arguments")
            record(call_id, function["name"], "{}" if raw is None else raw)
    return rejected


def _call(call_id: str, name: str, arguments: Any) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": _arguments(arguments)},
    }


def _append_assistant(
    history: list[dict[str, Any]], source: dict[str, Any], calls: list[dict[str, Any]]
) -> None:
    message = dict(source)
    if calls != message.pop("tool_calls", None):
        # Opaque reasoning can only travel with the exact original group.
        message.pop("reasoning_details", None)
    if calls:
        message["tool_calls"] = calls
    if calls or message.get("content") or message.get("refusal"):
        history.append(message)


def _result(source: dict[str, Any], call_id: str) -> dict[str, Any]:
    metadata = source.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    status = (
        source.get("status") or metadata.get("tool_status") or metadata.get("status")
    )
    if metadata.get("async_tool_running"):
        status = "running"
    result = {
        "role": "tool",
        "tool_call_id": call_id,
        "content": source.get("content", ""),
    }
    if status:
        result["status"] = str(status).strip().lower()
    return result


def repair_tool_replay(
    messages: list[dict[str, Any]], *, defer_running: bool = False
) -> list[dict[str, Any]]:
    """Project unambiguous historical calls and results in adjacent groups.

    Matching never crosses an intervening message, except for the completion of
    an explicitly running call. After truncation, a result can reconstruct its
    own missing call only from its ID, name and arguments. An unknown result
    must never become a user instruction. This projection does no tool execution
    and never mutates the stored conversation.
    """
    if not any(
        m.get("role") == "tool" or "tool_calls" in m or "tool_call_id" in m
        for m in messages
    ):
        return messages

    rejected = _identity_conflicts(messages)
    used: set[str] = set()
    pending: set[str] = set()
    history: list[dict[str, Any]] = []
    index = 0
    while index < len(messages):
        source = messages[index]
        assistant = source.get("role") == "assistant" and "tool_calls" in source
        if not assistant and source.get("role") != "tool":
            if "tool_call_id" in source or "tool_calls" in source:
                source = dict(source)
                source.pop("tool_call_id", None)
                source.pop("tool_calls", None)
            history.append(source)
            index += 1
            continue
        calls: dict[str, dict[str, Any]] = {}
        if assistant:
            index += 1
            raw = source.get("tool_calls")
            for item in raw if isinstance(raw, list) else ():
                if not isinstance(item, dict):
                    continue
                call_id = _identifier(item.get("id"))
                if not call_id or call_id in rejected or call_id in used:
                    continue
                function = item["function"]
                calls[call_id] = _call(
                    call_id, function["name"], function.get("arguments")
                )

        paired: dict[str, dict[str, Any]] = {}
        recovered: list[dict[str, Any]] = []
        recovered_results: list[dict[str, Any]] = []
        late: list[dict[str, Any]] = []
        while index < len(messages) and messages[index].get("role") == "tool":
            row = messages[index]
            index += 1
            call_id = _identifier(row.get("tool_call_id"))
            if not call_id or call_id in rejected:
                continue
            result = _result(row, call_id)
            running = result.get("status") == "running"
            if call_id in pending and not running:
                pending.remove(call_id)
                result["metadata"] = {"async_tool_late_result": True}
                late.append(result)
                continue
            if call_id in used:
                continue
            if call_id in calls:
                paired[call_id] = result
            else:
                name = _identifier(row.get("name") or row.get("action_type"))
                if not name or row.get("tool_arguments") is None:
                    continue
                recovered.append(_call(call_id, name, row["tool_arguments"]))
                recovered_results.append(result)
            used.add(call_id)
            if running:
                pending.add(call_id)

        if assistant:
            _append_assistant(
                history, source, [call for key, call in calls.items() if key in paired]
            )
            history.extend(paired.values())
        if recovered:
            history.append(
                {"role": "assistant", "content": "", "tool_calls": recovered}
            )
            history.extend(recovered_results)
        history.extend(late)

    if not defer_running:
        return history

    # Responses sends just the terminal output. Until it arrives, a stateless
    # request must not send an unpaired historical function call.
    deferred: list[dict[str, Any]] = []
    for row in history:
        if row.get("role") == "tool" and row.get("status") == "running":
            continue
        if pending and row.get("role") == "assistant" and row.get("tool_calls"):
            _append_assistant(
                deferred,
                row,
                [call for call in row["tool_calls"] if call["id"] not in pending],
            )
        else:
            deferred.append(row)
    return deferred
