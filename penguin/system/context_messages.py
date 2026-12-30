"""One model-facing projection for message formatting, sizing and fingerprints."""

from __future__ import annotations

import html
import json
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from penguin.system.state import Message, MessageCategory

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from penguin.system.state import Session

__all__ = [
    "format_messages",
    "message_tokens",
    "native_exchanges",
    "project_messages",
    "render_message",
]


def _records(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        str(record["call_id"]).strip(): record
        for record in records
        if isinstance(record, dict) and record.get("call_id")
    }


def _arguments(value: Any) -> str:
    if isinstance(value, str):
        return value if value.strip() else "{}"
    # Persisted arguments can be JSON objects in older sessions.
    return json.dumps(value, sort_keys=True, default=str)


def project_messages(session: Session) -> list[Message]:
    """Resolve missing replay fields without copying durable lifecycle records."""
    calls = _records(session.tool_call_records)
    results = _records(session.tool_result_records)
    messages = []
    for message in session.messages:
        if message.role != "tool":
            messages.append(message)
            continue
        metadata = dict(message.metadata or {})
        call_id = str(metadata.get("tool_call_id") or "").strip()
        call = calls.get(call_id, {})
        result = results.get(call_id, {})
        metadata["tool_call_id"] = call_id
        if not (metadata.get("action_type") or metadata.get("name")) and call.get(
            "name"
        ):
            metadata["action_type"] = call["name"]
        if metadata.get("tool_arguments") is None and call.get("arguments") is not None:
            metadata["tool_arguments"] = call["arguments"]
        if not metadata.get("status") and result.get("status"):
            metadata["status"] = result["status"]
        messages.append(replace(message, metadata=metadata))
    return messages


def render_message(message: Message) -> dict[str, Any]:
    """Return only fields sent to provider adapters."""
    metadata = message.metadata or {}
    content = message.content
    if message.category is MessageCategory.CONTEXT:
        source = metadata.get("source")
        if isinstance(content, str) and isinstance(source, str) and source.strip():
            escaped = html.escape(source.strip(), quote=True)
            content = f'<context source="{escaped}">\n{content}\n</context>'
    row = {"role": message.role, "content": content}
    if message.category is MessageCategory.CONTEXT and metadata.get("type") in (
        "skills_catalog",
        "skill_activation",
    ):
        # Older saved transcripts used the system role for external skill text.
        row["role"] = "user"
    if message.role == "assistant":
        calls = metadata.get("tool_calls")
        if isinstance(calls, list) and calls:
            row["tool_calls"] = calls
    elif message.role == "tool":
        row["tool_call_id"] = str(metadata.get("tool_call_id") or "").strip()
        name = metadata.get("action_type") or metadata.get("name")
        if name:
            row["name"] = name
        if metadata.get("tool_arguments") is not None:
            row["tool_arguments"] = _arguments(metadata["tool_arguments"])
        if metadata.get("status"):
            row["status"] = metadata["status"]
    return row


def message_tokens(
    message: Message, counter: Callable[[Any], int], *, include_framing: bool = False
) -> int:
    """Estimate the same content and tool fields that will be formatted."""
    row = render_message(message)
    content = row.pop("content")
    tokens = counter(content) if content else 0
    if not include_framing:
        row.pop("role")
    if row:
        tokens += counter(json.dumps(row, sort_keys=True, ensure_ascii=False))
    return tokens


def native_exchanges(messages: list[Message]) -> Iterator[tuple[list[Message], bool]]:
    """Yield each native call and its adjacent results, including incomplete groups."""
    for index, message in enumerate(messages):
        calls = (message.metadata or {}).get("tool_calls")
        if message.role != "assistant" or not isinstance(calls, list) or not calls:
            continue
        expected = [
            str(call.get("id") or "").strip()
            for call in calls
            if isinstance(call, dict)
        ]
        group = [message]
        actual = []
        cursor = index + 1
        while cursor < len(messages) and messages[cursor].role == "tool":
            result = messages[cursor]
            actual.append(
                str((result.metadata or {}).get("tool_call_id") or "").strip()
            )
            group.append(result)
            cursor += 1
        complete = (
            len(set(expected)) == len(calls)
            and "" not in expected
            and sorted(actual) == sorted(expected)
        )
        yield group, complete


def format_messages(
    session: Session, *, prefix_ids: frozenset[str] | None = None
) -> list[dict[str, Any]]:
    """Place initial context at the front and leave later notes in append order."""
    system, context, tail = [], [], []
    for message in project_messages(session):
        if message.category is MessageCategory.SYSTEM:
            target = system
        elif message.category is MessageCategory.CONTEXT and (
            prefix_ids is None or message.id in prefix_ids
        ):
            target = context
        else:
            target = tail
        target.append(render_message(message))
    return [*system, *context, *tail] or [
        {"role": "user", "content": "Placeholder message to prevent API errors"}
    ]
