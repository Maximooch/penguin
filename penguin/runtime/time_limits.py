"""Monotonic invocation limits and the durable budget of an individual attempt."""

from __future__ import annotations

import asyncio
import math
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import AsyncIterator

    from penguin.project.models import Task

__all__ = [
    "MAX_MINUTES",
    "InvocationExpired",
    "InvocationLimit",
    "attempt_seconds",
    "invocation",
    "invocation_expired",
    "remaining_seconds",
    "validate_minutes",
]

# The whole-minute inputs must fit both timedelta and SQLite seconds.
MAX_MINUTES = timedelta.max.days * 24 * 60
_CURRENT: ContextVar[InvocationLimit | None] = ContextVar(
    "runmode_deadline", default=None
)


class InvocationExpired(TimeoutError):
    """The outer operator or project limit, distinct from provider timeouts."""


def validate_minutes(value: int | None) -> int | None:
    """Validate optional whole minutes before creating durable state."""
    if value is not None and (type(value) is not int or not 1 <= value <= MAX_MINUTES):
        from penguin.project.exceptions import ValidationError

        raise ValidationError(
            "Expected a positive whole number of minutes", field="budget_minutes"
        )
    return value


@dataclass
class InvocationLimit:
    """Share one monotonic deadline across all selections in the invocation."""

    started: float = field(default_factory=time.monotonic)
    end: float | None = None
    source: str = "time_limit_reached"
    timer: asyncio.Timeout | None = None

    def narrow(self, seconds: float, source: str) -> None:
        """Measure from original entry, including work done to resolve the project."""
        end = self.started + seconds
        if self.end is not None and self.end <= end:
            return
        self.end, self.source = end, source
        if self.timer is not None:
            self.timer.reschedule(asyncio.get_running_loop().time() + self.remaining())

    def remaining(self) -> float:
        return (
            max(0.0, self.end - time.monotonic()) if self.end is not None else math.inf
        )

    async def include_project(self, manager: Any, project_id: str | None) -> None:
        """Only trusted project records can contribute stored limits."""
        from penguin.project.manager import ProjectManager

        if project_id and isinstance(manager, ProjectManager):
            project = await manager.get_project_async(project_id)
            if project and (minutes := validate_minutes(project.budget_minutes)):
                self.narrow(minutes * 60, "project_budget_reached")


def remaining_seconds() -> float | None:
    """Return the currently active invocation's unspent time, if limited."""
    limit = _CURRENT.get()
    return limit.remaining() if limit is not None and limit.end is not None else None


def invocation_expired() -> bool:
    """Distinguish a local deadline from external cancellation."""
    limit = _CURRENT.get()
    return bool(limit and limit.timer and limit.timer.expired())


@asynccontextmanager
async def invocation(
    manager: Any,
    project_id: str | None,
    explicit: timedelta | None,
) -> AsyncIterator[InvocationLimit]:
    """Bound the entire invocation, including selection, backoffs and live work."""
    limit = InvocationLimit()
    if explicit is not None:
        limit.narrow(explicit.total_seconds(), "time_limit_reached")
    token = _CURRENT.set(limit)
    try:
        async with asyncio.timeout(remaining_seconds()) as timer:
            limit.timer = timer
            await limit.include_project(manager, project_id)
            yield limit
    except TimeoutError as exc:
        if not invocation_expired():
            raise
        raise InvocationExpired(limit.source) from exc
    else:
        # Do not accept a result returned after a worker suppressed cancellation.
        if invocation_expired():
            raise InvocationExpired(limit.source)
    finally:
        _CURRENT.reset(token)


def attempt_seconds(db: sqlite3.Connection, task: Task) -> int | None:
    """Capture the smallest active cap at claim time, in whole seconds."""
    limits = []
    if minutes := validate_minutes(task.budget_minutes):
        limits.append(minutes * 60)
    if task.project_id:
        row = db.execute(
            "SELECT budget_minutes FROM projects WHERE id=?", (task.project_id,)
        ).fetchone()
        if row and (minutes := validate_minutes(row[0])):
            limits.append(minutes * 60)
    if (remaining := remaining_seconds()) is not None:
        limits.append(max(1, math.ceil(remaining)))
    return min(limits, default=None)
