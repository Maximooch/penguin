"""Keep operator replies in their original attempt, outside shared status data."""

from __future__ import annotations

import hmac
from typing import Any

from penguin.security.approval_owner import approval_owner

__all__ = [
    "audience_tag",
    "public_question",
    "public_task_metadata",
    "session_status",
    "shared_status",
    "turn_metadata",
]

_QUESTION_FIELDS = frozenset(
    {
        "question_id",
        "run_id",
        "task_id",
        "project_id",
        "status",
        "task_status",
        "task_phase",
        "phase",
        "phase_started_at",
        "requested_at",
        "answered_at",
        "due_at",
        "escalated",
        "escalated_at",
        "waiting_seconds",
    }
)
_STATUS_IDS = ("task_id", "project_id", "question_id", "run_id")


def audience_tag(question_id: str) -> str:
    """Bind the question read view without storing a reusable caller identifier."""
    principal = approval_owner() or "local"
    return hmac.digest(
        principal.encode(), f"penguin-question\0{question_id}".encode(), "sha256"
    ).hex()


def _can_read(item: dict[str, Any]) -> bool:
    question_id = item.get("question_id")
    tag = item.get("_audience")
    if not isinstance(question_id, str) or not question_id:
        # Pre-Run local questions have no credentials, question IDs or claims.
        return not item.get("run_id") and tag is None and approval_owner() is None
    return (
        isinstance(tag, str)
        and tag.isascii()
        and hmac.compare_digest(tag, audience_tag(question_id))
    )


def public_question(
    item: dict[str, Any], *, include_text: bool = True
) -> dict[str, Any]:
    """Show the question only to the originating credential. Never return replies."""
    data = {
        key: value
        for key, value in item.items()
        if key in _QUESTION_FIELDS and isinstance(value, (str, int, float, bool))
    }
    if include_text and _can_read(item):
        for key in ("prompt", "question"):
            if isinstance(item.get(key), str):
                data[key] = item[key]
    return data


def turn_metadata(metadata: Any) -> dict[str, Any]:
    """Keep lifecycle timings, excluding prior questions, answers and owner tags."""
    return public_task_metadata(metadata, include_text=False)


def public_task_metadata(metadata: Any, *, include_text: bool = True) -> dict[str, Any]:
    """Project both the task history and the metadata copy through one policy."""
    values = dict(metadata or {})
    if isinstance(metadata, dict) and "clarification_requests" in metadata:
        history = metadata["clarification_requests"]
        values["clarification_requests"] = (
            [
                public_question(item, include_text=include_text)
                for item in history
                if isinstance(item, dict)
            ]
            if isinstance(history, list)
            else []
        )
    return values


def shared_status(status: Any, data: Any) -> Any:
    """Shared events contain only IDs. The operator can fetch the scoped task."""
    if not isinstance(status, str) or not status.startswith("clarification_"):
        return data
    if not isinstance(data, dict):
        return {}
    result = {}
    for source in (data.get("clarification"), data):
        if isinstance(source, dict):
            for key in _STATUS_IDS:
                if isinstance(source.get(key), str):
                    result[key] = source[key]
    return result


def session_status(properties: dict[str, Any]) -> dict[str, Any]:
    """Filter both live status projections and pre-existing replay events."""
    status = properties.get("status")
    kind = status.get("type") if isinstance(status, dict) else status
    if not isinstance(kind, str) or not kind.startswith("clarification_"):
        return properties
    return {
        **{
            key: properties[key]
            for key in (
                "agentID",
                "agent_id",
                "directory",
                "sessionID",
                "session_id",
                "conversation_id",
            )
            if isinstance(properties.get(key), str)
        },
        "status": {"type": kind},
        "info": shared_status(kind, properties.get("info")),
    }
