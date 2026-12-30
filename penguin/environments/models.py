"""Execution substrates and review state are independent of task success."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any

from penguin.utils.errors import PenguinError

__all__ = [
    "CheckoutReview",
    "EnvironmentConflict",
    "EnvironmentFailure",
    "EnvironmentMissing",
    "EnvironmentStatus",
    "ExecutionEnvironment",
    "allowed_transition",
]


class EnvironmentFailure(PenguinError):
    """An execution environment could not be created or safely verified."""

    def __init__(self, message: str, *, code: str = "ENVIRONMENT_UNAVAILABLE") -> None:
        super().__init__(message, code=code, suggested_action="inspect_environment")


class EnvironmentConflict(EnvironmentFailure):
    """The state or owner no longer matches the requested operation."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="ENVIRONMENT_CONFLICT")


class EnvironmentMissing(EnvironmentFailure):
    """The requested environment does not exist in this workspace."""

    def __init__(self) -> None:
        super().__init__("Environment not found", code="ENVIRONMENT_NOT_FOUND")


class EnvironmentStatus(str, Enum):
    """Substrate lifecycle. Completion of a task releases a healthy checkout."""

    PENDING = "pending"
    SPAWNING = "spawning"
    CONNECTING = "connecting"
    READY = "ready"
    RUNNING = "running"
    STALE = "stale"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


_TRANSITIONS = {
    "pending": {"spawning", "failed", "stale"},
    "spawning": {"connecting", "failed", "stale"},
    "connecting": {"ready", "failed", "stale"},
    "ready": {"running", "stale", "stopping", "stopped"},
    "running": {"ready", "stale"},
    "stale": {"connecting", "stopping", "stopped"},
    "failed": {"stopped"},
    "stopping": {"stale", "stopped"},
    "stopped": {"stopping"},
}


def allowed_transition(before: EnvironmentStatus, after: EnvironmentStatus) -> bool:
    """Return whether the requested transition is part of the public contract."""
    return after in _TRANSITIONS[before]


@dataclass(frozen=True)
class CheckoutReview:
    """Bounded metadata about changes against the original commit."""

    tracked: int = 0
    untracked: int = 0
    ignored: int = 0
    head_changed: bool = False
    detached: bool = True
    inspected: bool = False

    @property
    def clean(self) -> bool:
        """Even ignored files require manual review before removing a worktree."""
        return (
            self.inspected
            and self.detached
            and not (
                self.head_changed or self.tracked or self.untracked or self.ignored
            )
        )

    def view(self) -> dict[str, Any]:
        """Project counts only. File names and contents stay in the local checkout."""
        return {**asdict(self), "clean": self.clean}


@dataclass(frozen=True)
class ExecutionEnvironment:
    """One checkout identity, private provenance and single active run lease."""

    environment_id: str
    provider: str
    source: str
    directory: str
    status: EnvironmentStatus
    created_at: float
    updated_at: float
    owner_host: str | None = None
    owner_pid: int | None = None
    revision: int = 1
    run_id: str | None = None
    parent_environment_id: str | None = None
    runtime_binding: str | None = None
    base_commit: str | None = None
    source_dirty: bool = False
    source_identity: str | None = None
    directory_identity: str | None = None
    git_identity: str | None = None
    review: CheckoutReview = field(default_factory=CheckoutReview)
    removed: bool = False
    reason: str | None = None

    def public_view(self) -> dict[str, Any]:
        """Expose lifecycle and review status without host paths or credentials."""
        return {
            "environment_id": self.environment_id,
            "provider": self.provider,
            "status": self.status.value,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "parent_environment_id": self.parent_environment_id,
            "run_id": self.run_id,
            "source_dirty": self.source_dirty,
            "review": self.review.view(),
            "removed": self.removed,
            "reason": self.reason,
        }

    def local_view(self) -> dict[str, Any]:
        """Include local paths only for the owning user's CLI."""
        return {
            **self.public_view(),
            "directory": self.directory,
            "source": self.source,
            "base_commit": self.base_commit,
        }

    @classmethod
    def restore(cls, data: dict[str, Any]) -> ExecutionEnvironment:
        """Decode only an environment previously recorded by the manager."""
        return cls(
            **{
                **data,
                "status": EnvironmentStatus(data["status"]),
                "review": CheckoutReview(**data["review"]),
            }
        )
