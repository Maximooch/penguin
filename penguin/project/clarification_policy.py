"""Waiting deadlines and time accounting for project clarifications."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from .exceptions import ValidationError

if TYPE_CHECKING:
    from .models import Blueprint, BlueprintItem, Task

__all__ = [
    "DEFAULT_WAIT_SECONDS",
    "blueprint_wait_policy",
    "deadline",
    "open_question",
    "parse_utc",
    "shift_phase_start",
    "wait_seconds",
]

DEFAULT_WAIT_SECONDS = 24 * 60 * 60


def _seconds(value: Any) -> int:
    if type(value) is not int or not 0 < value <= 2**31 - 1:
        raise ValidationError(
            "Clarification timeout must be a positive integer in seconds"
        )
    return value


def blueprint_wait_policy(item: BlueprintItem, blueprint: Blueprint) -> dict[str, int]:
    """Store authoring defaults separately from operator-supplied task overrides."""
    value = item.clarification_timeout_seconds
    if value is None:
        value = blueprint.clarification_timeout_seconds
    if value is None:
        return {}
    return {"blueprint_clarification_timeout_seconds": _seconds(value)}


def wait_seconds(task: Task) -> int:
    """Prefer the task setting, then its blueprint policy, then one day."""
    for key in (
        "clarification_timeout_seconds",
        "blueprint_clarification_timeout_seconds",
    ):
        value = (task.metadata or {}).get(key)
        if value is not None:
            return _seconds(value)
    return DEFAULT_WAIT_SECONDS


def parse_utc(value: str) -> datetime:
    """Task timestamps written before the UTC offset migration are UTC."""
    if not isinstance(value, str):
        raise ValueError("Missing UTC timestamp")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (
        stamp.astimezone(timezone.utc)
        if stamp.tzinfo
        else stamp.replace(tzinfo=timezone.utc)
    )


def open_question(task: Task) -> dict[str, Any] | None:
    """Return the most recent pending question without mutating the task."""
    requests = (task.metadata or {}).get("clarification_requests") or []
    if not isinstance(requests, list):
        raise ValidationError("Invalid task clarification history")
    return next(
        (
            q
            for q in reversed(requests)
            if isinstance(q, dict) and q.get("status") == "open"
        ),
        None,
    )


def deadline(task: Task, question: dict[str, Any]) -> datetime:
    """Freeze a threshold at request time. Handle older records without deadlines."""
    if question.get("due_at"):
        return parse_utc(question["due_at"])
    return parse_utc(question["requested_at"]) + timedelta(seconds=wait_seconds(task))


def shift_phase_start(value: str | None, waited: float) -> str | None:
    """Preserve the active phase duration across one wait and escalation."""
    if not value:
        return None
    stamp = parse_utc(value) + timedelta(seconds=waited)
    return stamp.replace(tzinfo=None).isoformat()
