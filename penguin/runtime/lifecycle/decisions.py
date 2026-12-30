"""Run decisions operate on supplied state, process observations and a UTC clock."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite
from typing import Protocol

from .review import evaluate_review_readiness

__all__ = [
    "Decision",
    "LifecyclePolicy",
    "active_seconds",
    "evaluate_cancel_request",
    "evaluate_review_readiness",
    "evaluate_run_staleness",
    "evaluate_run_timeout",
    "next_heartbeat",
    "remaining_budget",
]


class _State(Protocol):
    status: str
    started_at: str
    updated_at: str
    heartbeat_at: str | None
    timeout_seconds: int | None
    waiting_seconds: float
    cancel_requested: bool
    cancel_requested_at: str | None


@dataclass(frozen=True)
class LifecyclePolicy:
    """Local thresholds. A missing execution budget sets no elapsed-time limit."""

    stale_seconds: int = 300
    cancellation_grace_seconds: int = 60
    heartbeat_seconds: float = 5
    timeout_seconds: int | None = None

    def __post_init__(self) -> None:
        intervals = [
            self.stale_seconds,
            self.cancellation_grace_seconds,
            self.heartbeat_seconds,
        ]
        if self.timeout_seconds is not None:
            intervals.append(self.timeout_seconds)
        if any(not isfinite(interval) or interval <= 0 for interval in intervals):
            raise ValueError("Lifecycle intervals must be positive")


@dataclass(frozen=True)
class Decision:
    """The proposed state change and a stable, non-sensitive reason code."""

    status: str
    reason: str


_ACTIVE = {"pending", "queued", "starting", "running"}
_CANCELLING = {"cancelling", "cancel_requested"}


def _elapsed(text: str, now: datetime) -> float | None:
    try:
        recorded = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    if recorded.tzinfo is None:
        recorded = recorded.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (now - recorded).total_seconds()


def evaluate_run_timeout(
    run: _State, policy: LifecyclePolicy, now: datetime
) -> Decision | None:
    """Only charge an active attempt with an explicit limit."""
    if run.status in _ACTIVE and remaining_budget(run, policy, now) == 0:
        return Decision("timed_out", "execution_deadline")
    return None


def active_seconds(run: _State, now: datetime) -> float | None:
    """Exclude persisted waits while preserving time spent executing earlier turns."""
    elapsed = _elapsed(run.started_at, now)
    if elapsed is None:
        return None
    waited = getattr(run, "waiting_seconds", 0.0)
    if type(waited) not in (float, int) or not isfinite(waited) or waited < 0:
        waited = 0.0
    return max(0.0, elapsed - waited)


def remaining_budget(
    run: _State, policy: LifecyclePolicy, now: datetime
) -> float | None:
    """Resolve persisted active time before switching to the process clock."""
    limit = min(
        (value for value in (run.timeout_seconds, policy.timeout_seconds) if value),
        default=None,
    )
    age = active_seconds(run, now)
    if not limit or age is None:
        return None
    return max(0.0, limit - age)


def next_heartbeat(run: _State, policy: LifecyclePolicy, now: datetime) -> float:
    """Bound polling by the unspent portion of the task's active budget."""
    left = remaining_budget(run, policy, now)
    return (
        policy.heartbeat_seconds
        if left is None
        else min(policy.heartbeat_seconds, left)
    )


def evaluate_cancel_request(
    run: _State, *, owner_exited: bool, policy: LifecyclePolicy, now: datetime
) -> Decision | None:
    """Ask a live executor to stop. Only settle an absent owner's pending request."""
    if run.status in _ACTIVE and not run.cancel_requested:
        return Decision("cancelling", "cancel_requested")
    if run.status in _CANCELLING or (run.status in _ACTIVE and run.cancel_requested):
        age = _elapsed(run.cancel_requested_at or run.updated_at, now)
        if (
            owner_exited
            and age is not None
            and age >= policy.cancellation_grace_seconds
        ):
            return Decision("cancelled", "owner_exited_after_cancel")
    return None


def evaluate_run_staleness(
    run: _State, policy: LifecyclePolicy, now: datetime, *, owner_exited: bool
) -> Decision | None:
    """A missed heartbeat alone cannot authorize another executor to take over."""
    if run.status not in _ACTIVE | _CANCELLING:
        return None
    if run.status in _CANCELLING or run.cancel_requested:
        return evaluate_cancel_request(
            run, owner_exited=owner_exited, policy=policy, now=now
        )
    age = _elapsed(run.heartbeat_at or run.updated_at, now)
    if not owner_exited or age is None or age < policy.stale_seconds:
        return None
    return evaluate_run_timeout(run, policy, now) or Decision("stale", "owner_exited")
