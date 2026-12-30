"""Durable session-goal persistence with compare-and-set semantics."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.core_runtime import goal_authorization, session_lookup
from penguin.core_runtime.goal_budget import live_budget
from penguin.core_runtime.session_goals import (
    GOAL_METADATA_KEY,
    UNFINISHED_GOAL_STATUSES,
    GoalConflictError,
    GoalNotFoundError,
    GoalPersistenceError,
    GoalValidationError,
    create_goal,
    normalize_goal,
    remaining_goal_seconds,
    set_goal_time_budget,
    transition_goal_status,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "SessionGoalRecord",
    "clear_session_goal",
    "get_session_goal_lock",
    "goal_write_guard",
    "load_session_goal",
    "load_session_goal_record",
    "save_session_goal",
    "set_session_goal",
    "sync_goal_authorization",
]


@dataclass(frozen=True)
class SessionGoalRecord:
    """A validated goal with its persisted session and owning manager."""

    session: Any
    manager: Any
    goal: dict[str, Any] | None


def get_session_goal_lock(core: Any, session_id: str) -> asyncio.Lock:
    """Return the in-process mutation lock for one session goal."""

    locks = getattr(core, "_goal_run_locks", None)
    if not isinstance(locks, dict):
        locks = {}
        core._goal_run_locks = locks
    lock = locks.get(session_id)
    if not isinstance(lock, asyncio.Lock):
        lock = asyncio.Lock()
        locks[session_id] = lock
    return lock


def _load_without_switching(manager: Any, session_id: str) -> Any | None:
    previous = getattr(manager, "current_session", None)
    try:
        loader = getattr(manager, "load_session", None)
        session = loader(session_id) if callable(loader) else None
        if session is None or str(getattr(session, "id", "")) != session_id:
            return None
        return session
    finally:
        if hasattr(manager, "current_session"):
            manager.current_session = previous


def _session_store(core: Any, session_id: str) -> tuple[Any, Any]:
    session, manager = session_lookup.find_session_store(
        core,
        session_id,
        load_session=_load_without_switching,
    )
    if session is None or manager is None:
        raise GoalNotFoundError(f"Session {session_id} not found")
    return session, manager


def _metadata(session: Any) -> dict[str, Any]:
    metadata = getattr(session, "metadata", None)
    if isinstance(metadata, dict):
        return metadata
    metadata = {}
    session.metadata = metadata
    return metadata


def _goal_from_metadata(
    metadata: dict[str, Any],
    *,
    require_goal: bool,
) -> dict[str, Any] | None:
    if GOAL_METADATA_KEY not in metadata:
        if require_goal:
            raise GoalNotFoundError("Session goal not found")
        return None
    goal = normalize_goal(metadata.get(GOAL_METADATA_KEY))
    if goal is None:
        raise GoalPersistenceError("Stored session goal is corrupt")
    return goal


def load_session_goal(
    core: Any,
    session_id: str,
    *,
    require_goal: bool = False,
) -> dict[str, Any] | None:
    """Load and validate the goal belonging to ``session_id``."""

    session, _manager = _session_store(core, session_id)
    return _goal_from_metadata(_metadata(session), require_goal=require_goal)


def load_session_goal_record(
    core: Any,
    session_id: str,
    *,
    require_goal: bool = False,
    allow_corrupt_goal: bool = False,
) -> SessionGoalRecord:
    """Load a goal together with its owning persisted session and manager."""

    session, manager = _session_store(core, session_id)
    try:
        goal = _goal_from_metadata(_metadata(session), require_goal=require_goal)
    except GoalPersistenceError:
        if not allow_corrupt_goal:
            raise
        goal = None
    return SessionGoalRecord(session=session, manager=manager, goal=goal)


def _persist_metadata_goal(
    session: Any,
    manager: Any,
    goal: dict[str, Any] | None,
) -> None:
    metadata = _metadata(session)
    previous_present = GOAL_METADATA_KEY in metadata
    previous = deepcopy(metadata.get(GOAL_METADATA_KEY))
    if goal is None:
        metadata.pop(GOAL_METADATA_KEY, None)
    else:
        metadata[GOAL_METADATA_KEY] = deepcopy(goal)

    try:
        manager.mark_session_modified(session.id)
        saved = manager.save_session(session)
        if saved is False:
            raise GoalPersistenceError(f"Failed to save session goal for {session.id}")
    except Exception as exc:
        if previous_present:
            metadata[GOAL_METADATA_KEY] = previous
        else:
            metadata.pop(GOAL_METADATA_KEY, None)
        if isinstance(exc, GoalPersistenceError):
            raise
        raise GoalPersistenceError(
            f"Failed to save session goal for {session.id}: {exc}"
        ) from exc


@contextmanager
def goal_write_guard(
    record: SessionGoalRecord, *, adding_budget: bool = False
) -> Iterator[None]:
    """Check the native primary under the same lock used to commit changes.

    A second process may retain an old in-memory session while the daemon has
    claimed, paused or completed a timed goal. Never let that cache overwrite
    the current checkpoint or resurrect a deleted primary.
    """
    transaction = getattr(record.manager, "transaction", None)
    if not callable(transaction):
        yield
        return
    from penguin.system.session_paths import session_path
    from penguin.system.state import Session

    timed = adding_budget or (record.goal or {}).get("time_budget_seconds")
    with transaction():
        try:
            path = session_path(record.manager.base_path, record.session.id)
            disk = Session.from_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            if timed or record.goal is not None:
                raise GoalConflictError("Goal session no longer exists") from exc
        except (OSError, ValueError, TypeError) as exc:
            raise GoalPersistenceError("Could not verify current session goal") from exc
        else:
            persisted = normalize_goal(disk.metadata.get(GOAL_METADATA_KEY))
            if disk.id != record.session.id or persisted != record.goal:
                raise GoalConflictError("Session goal changed in another process")
            if timed and disk.metadata.get("directory") != record.session.metadata.get(
                "directory"
            ):
                raise GoalConflictError("Session goal directory changed")
        yield


def save_session_goal(
    core: Any,
    session_id: str,
    goal: dict[str, Any],
    *,
    expected_goal_id: str | None = None,
    expected_revision: int | None = None,
    expected_run_id: str | None = None,
) -> bool:
    """Persist ``goal`` when all supplied compare-and-set fields still match."""

    normalized = normalize_goal(goal)
    if normalized is None:
        raise GoalValidationError("goal is invalid")
    session, manager = _session_store(core, session_id)
    current = _goal_from_metadata(_metadata(session), require_goal=True)
    assert current is not None

    if expected_goal_id is not None and current["id"] != expected_goal_id:
        return False
    if expected_revision is not None and current["revision"] != expected_revision:
        return False
    if expected_run_id is not None and current.get("active_run_id") != expected_run_id:
        return False

    record = SessionGoalRecord(session, manager, current)
    try:
        with goal_write_guard(record):
            with goal_authorization.advance_checkpoint(core, record, normalized):
                _persist_metadata_goal(session, manager, normalized)
            if current.get("time_budget_seconds") and normalized["status"] != "active":
                goal_authorization.revoke(core, session_id, current["id"])
    except GoalConflictError:
        return False
    return True


def sync_goal_authorization(
    core: Any, record: SessionGoalRecord, updated: dict[str, Any] | None
) -> None:
    """Reconcile a user mutation after its transcript and goal are durable."""
    previous = record.goal
    if updated and updated.get("time_budget_seconds") and updated["status"] == "active":
        goal_authorization.enroll(core, record, updated)
    elif previous and previous.get("time_budget_seconds"):
        goal_authorization.revoke(core, record.session.id, previous["id"])


def set_session_goal(
    core: Any,
    session_id: str,
    *,
    objective: str | None = None,
    status: str | None = None,
    replace: bool = False,
    token_budget: int | None = None,
    time_budget_seconds: int | None = None,
    metadata: dict[str, Any] | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Create, replace, pause, or resume a session goal.

    ``persist=False`` stages the validated goal on the session so a caller can
    commit it atomically with other session metadata in one checked save.
    """

    session, manager = _session_store(core, session_id)
    session_metadata = _metadata(session)
    current = _goal_from_metadata(session_metadata, require_goal=False)
    record = SessionGoalRecord(session=session, manager=manager, goal=current)
    active_window = None

    if objective is not None and status is not None:
        raise GoalValidationError("objective and status cannot be updated together")
    if status is not None and time_budget_seconds is not None:
        raise GoalValidationError("status and time budget cannot be updated together")

    if objective is not None:
        if current is not None and current.get("active_run_id"):
            raise GoalConflictError("Goal is currently running")
        if (
            current is not None
            and current["status"] in UNFINISHED_GOAL_STATUSES
            and not replace
        ):
            raise GoalConflictError("unfinished goal requires replace=true")
        next_revision = current["revision"] + 1 if current is not None else 1
        goal = create_goal(
            objective,
            revision=next_revision,
            token_budget=token_budget,
            time_budget_seconds=time_budget_seconds,
            metadata=metadata,
        )
    elif status is not None:
        if current is None:
            raise GoalNotFoundError("Session goal not found")
        normalized_status = (
            status.strip().lower() if isinstance(status, str) else status
        )
        if current.get("active_run_id") and normalized_status not in {
            current["status"],
            "paused",
        }:
            raise GoalConflictError("Goal is currently running")
        goal = transition_goal_status(current, status, actor="user")
        if goal["status"] == "active" and remaining_goal_seconds(goal) == 0:
            raise GoalConflictError("Set a new time budget before resuming this goal")
    elif time_budget_seconds is not None:
        if current is None:
            raise GoalNotFoundError("Session goal not found")
        active_window = live_budget(core, session_id, current)
        goal = set_goal_time_budget(current, time_budget_seconds)
    else:
        raise GoalValidationError(
            "objective, status or time_budget_seconds is required"
        )

    if goal.get("time_budget_seconds") and goal["status"] == "active":
        goal_authorization.validate_enrollment(core, record)
    if persist:
        with goal_write_guard(record, adding_budget=time_budget_seconds is not None):
            _persist_metadata_goal(session, manager, goal)
            try:
                sync_goal_authorization(core, record, goal)
            except (GoalPersistenceError, GoalValidationError, OSError):
                _persist_metadata_goal(session, manager, current)
                raise
            if active_window is not None:
                active_window.arm(goal)
    else:
        session_metadata[GOAL_METADATA_KEY] = deepcopy(goal)
    return goal


def clear_session_goal(
    core: Any,
    session_id: str,
    *,
    persist: bool = True,
) -> bool:
    """Remove a non-running goal, including explicitly corrupt stored state."""

    session, manager = _session_store(core, session_id)
    metadata = _metadata(session)
    if GOAL_METADATA_KEY not in metadata:
        raise GoalNotFoundError("Session goal not found")
    current = normalize_goal(metadata.get(GOAL_METADATA_KEY))
    if current is not None and current.get("active_run_id"):
        raise GoalConflictError("Goal is currently running")
    if persist:
        record = SessionGoalRecord(session, manager, current)
        with goal_write_guard(record):
            _persist_metadata_goal(session, manager, None)
            sync_goal_authorization(core, record, None)
    else:
        metadata.pop(GOAL_METADATA_KEY, None)
    return True
