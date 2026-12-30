"""User-owned authorization for bounded continuation outside the transcript."""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.core_runtime.session_goals import (
    GOAL_METADATA_KEY,
    GoalConflictError,
    GoalPersistenceError,
    GoalValidationError,
    normalize_goal,
)
from penguin.daemon.state import Layout, indirect
from penguin.security.scoped_paths import persisted_roots
from penguin.system.atomic_storage import atomic_write_text
from penguin.system.execution_context import get_current_execution_context
from penguin.system.session_paths import is_session_id, session_path

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.core_runtime.session_goal_store import SessionGoalRecord

__all__ = [
    "advance_checkpoint",
    "approved_session",
    "enroll",
    "pending_sessions",
    "resolve_goal_agent_id",
    "revoke",
    "validate_enrollment",
]

logger = logging.getLogger(__name__)
_SCOPE_KEYS = (
    "agent_id",
    "agentID",
    "agent_mode",
    "_opencode_agent_mode_v1",
    "_opencode_model_id_v1",
    "model_id",
    "modelID",
    "_opencode_provider_id_v1",
    "provider_id",
    "providerID",
    "_opencode_variant_v1",
    "variant",
    "execution_allowed_roots",
)


def _layout(core: Any) -> Layout | None:
    manager = getattr(core, "conversation_manager", None)
    workspace = getattr(manager, "workspace_path", None) or getattr(
        getattr(core, "config", None), "workspace_path", None
    )
    if not isinstance(workspace, (str, Path)) or not workspace:
        base = getattr(getattr(manager, "session_manager", None), "base_path", None)
        if not isinstance(base, (str, Path)) or Path(base).name != "conversations":
            return None
        workspace = Path(base).parent
    return Layout.for_workspace(Path(workspace).expanduser())


def _path(layout: Layout, session_id: str) -> Path:
    if not is_session_id(session_id):
        raise GoalValidationError("Invalid session ID for continuation")
    digest = hashlib.sha256(session_id.encode()).hexdigest()
    path = layout.directory / f"goal-{digest}.json"
    if indirect(layout.directory) or indirect(path):
        raise GoalPersistenceError("Unsafe goal authorization path")
    return path


def _directory(record: SessionGoalRecord) -> Path:
    directory = record.session.metadata.get("directory")
    if not isinstance(directory, str) or not Path(directory).is_absolute():
        raise GoalValidationError(
            "Timed goals require a saved absolute working directory"
        )
    path = Path(directory).resolve()
    if not path.is_dir() or Path(directory) != path:
        raise GoalValidationError("The saved goal directory is unavailable or indirect")
    try:
        roots = persisted_roots(record.session.metadata.get("execution_allowed_roots"))
    except ValueError as exc:
        raise GoalValidationError("Invalid goal execution roots") from exc
    if roots is not None and not any(path.is_relative_to(root) for root in roots):
        raise GoalValidationError("The goal is outside its execution roots")
    return path


def resolve_goal_agent_id(core: Any, manager: Any, metadata: dict[str, Any]) -> str:
    """Resolve a saved actor against the manager that owns this session."""
    conversation_manager = getattr(core, "conversation_manager", None)
    agent_managers = getattr(conversation_manager, "agent_session_managers", {})
    metadata_agent = next(
        (
            value.strip()
            for key in ("agent_id", "agentID")
            if isinstance(value := metadata.get(key), str) and value.strip()
        ),
        None,
    )
    if metadata_agent and isinstance(agent_managers, dict) and agent_managers:
        if metadata_agent not in agent_managers:
            raise GoalValidationError(
                f"Persisted session agent {metadata_agent} is no longer available"
            )
        bound_manager = agent_managers.get(metadata_agent)
        if bound_manager is not None and bound_manager is not manager:
            raise GoalValidationError(
                f"Session agent {metadata_agent} does not own the persisted session"
            )
    if metadata_agent:
        return metadata_agent
    if isinstance(agent_managers, dict):
        for agent_id, candidate in agent_managers.items():
            if candidate is manager and isinstance(agent_id, str) and agent_id:
                return agent_id
    current = getattr(conversation_manager, "current_agent_id", None)
    if isinstance(current, str) and current:
        return current
    return str(getattr(getattr(core, "engine", None), "default_agent_id", "default"))


def validate_enrollment(core: Any, record: SessionGoalRecord) -> None:
    """Ensure unattended work cannot inherit a one-turn grant or edit its permit."""
    caller = get_current_execution_context()
    if caller is not None and (
        caller.approval_policy is not None or caller.permission_mode is not None
    ):
        raise GoalConflictError(
            "A request-specific policy cannot authorize future work"
        )
    directory = _directory(record)
    if caller is not None:
        metadata = record.session.metadata
        agent_id = resolve_goal_agent_id(core, record.manager, metadata)
        mode = (
            metadata.get("_opencode_agent_mode_v1")
            or metadata.get("agent_mode")
            or "build"
        )
        if (
            (caller.session_id and caller.session_id != record.session.id)
            or (caller.agent_id and caller.agent_id != agent_id)
            or (caller.agent_mode and caller.agent_mode != mode)
            or (
                caller.allowed_roots is not None
                and not any(
                    directory.is_relative_to(root) for root in caller.allowed_roots
                )
            )
        ):
            raise GoalConflictError("The goal is outside the calling execution scope")
    layout = _layout(core)
    if layout is not None:
        if any(
            layout.directory.is_relative_to(root)
            for root in (layout.workspace, directory)
        ):
            raise GoalConflictError(
                "Store daemon controls outside the workspace and project"
            )
        layout.prepare()


def _binding(core: Any, record: SessionGoalRecord, goal: dict[str, Any]) -> str:
    """Bind authority to this objective and immutable execution scope."""
    md = record.session.metadata
    directory = _directory(record)
    stat = directory.stat()
    scope = {
        "session_id": record.session.id,
        "agent_id": resolve_goal_agent_id(core, record.manager, md),
        "directory": str(directory),
        "directory_identity": [stat.st_dev, stat.st_ino],
        "goal": {
            key: goal.get(key)
            for key in (
                "id",
                "objective",
                "time_budget_seconds",
                "time_budget_deadline",
                "token_budget",
            )
        },
        "scope": {key: md.get(key) for key in _SCOPE_KEYS},
    }
    if not any(md.get(key) for key in ("model_id", "modelID", "_opencode_model_id_v1")):
        config = getattr(core, "model_config", None)
        scope["default_model"] = [
            str(getattr(config, key, "") or "") for key in ("provider", "model")
        ]
    return hashlib.sha256(
        json.dumps(
            scope, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def _read(path: Path) -> dict[str, Any] | None:
    if indirect(path) or not path.is_file():
        return None
    try:
        with path.open("rb") as handle:
            data = json.loads(handle.read(4096))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _checkpoint(goal: dict[str, Any]) -> str:
    """Fingerprint progress, ownership and accounting without persisting prose."""
    return hashlib.sha256(
        json.dumps(
            goal, sort_keys=True, allow_nan=False, separators=(",", ":")
        ).encode()
    ).hexdigest()


def _permit(core: Any, session_id: str) -> dict[str, Any] | None:
    layout = _layout(core)
    if layout is None:
        return getattr(core, "_local_goal_permits", {}).get(session_id)
    return _read(_path(layout, session_id))


def _write(core: Any, permit: dict[str, Any]) -> None:
    session_id = permit["session_id"]
    layout = _layout(core)
    if layout is None:
        # An in-memory integration has no authority after a restart.
        if not hasattr(core, "_local_goal_permits"):
            core._local_goal_permits = {}
        core._local_goal_permits[session_id] = permit
        return
    try:
        atomic_write_text(_path(layout, session_id), json.dumps(permit))
    except OSError as exc:
        raise GoalPersistenceError(
            "Unable to authorize automatic goal continuation"
        ) from exc


@contextmanager
def advance_checkpoint(
    core: Any, record: SessionGoalRecord, updated: dict[str, Any]
) -> Iterator[None]:
    """A crash between writes can leave only the prior or prepared state valid.

    A workspace edit cannot reset accounting or strip a live owner. No permit
    is minted here. Only the user mutation path can enroll a goal.
    """
    before = record.goal
    if (
        not before
        or not before.get("time_budget_seconds")
        or updated["status"] != "active"
    ):
        yield
        return
    permit = _permit(core, record.session.id)
    if (
        not permit
        or permit.get("session_id") != record.session.id
        or permit.get("goal_id") != before["id"]
        or _checkpoint(before) not in (permit.get("checkpoint"), permit.get("prepared"))
    ):
        yield
        return
    previous = _checkpoint(before)
    prepared = _checkpoint(updated)
    _write(core, {**permit, "checkpoint": previous, "prepared": prepared})
    yield
    # The new primary is durable. Drop the old state's authority. If the
    # final write fails, the next attempt can still match the prepared state.
    try:
        _write(core, {**permit, "checkpoint": prepared, "prepared": None})
    except GoalPersistenceError:
        logger.warning("Could not retire prior goal checkpoint", exc_info=True)


def pending_sessions(layout: Layout) -> Iterator[str]:
    """Read only local approvals. An active goal in workspace JSON grants nothing."""
    if indirect(layout.directory):
        raise GoalPersistenceError("Unsafe goal authorization directory")
    for path in layout.directory.glob("goal-*.json"):
        record = _read(path)
        session_id = record.get("session_id") if record else None
        if is_session_id(session_id) and path == _path(layout, session_id):
            yield session_id


def enroll(core: Any, record: SessionGoalRecord, goal: dict[str, Any]) -> None:
    """Called only after an explicit local time budget or timed-goal resume."""
    if goal["status"] != "active":
        return
    session_id = record.session.id
    caller = get_current_execution_context()
    permit = {
        "session_id": session_id,
        "goal_id": goal["id"],
        "checkpoint": _checkpoint(goal),
        "binding": _binding(core, record, goal),
        "subagents_enabled": caller.subagents_enabled if caller else None,
    }
    _write(core, permit)


def revoke(core: Any, session_id: str, goal_id: str) -> None:
    """Remove only a matching permit. Durable status remains the first guard."""
    layout = _layout(core)
    if layout is None:
        permits = getattr(core, "_local_goal_permits", {})
        if permits.get(session_id, {}).get("goal_id") == goal_id:
            permits.pop(session_id, None)
        return
    try:
        path = _path(layout, session_id)
        if (_read(path) or {}).get("goal_id") == goal_id:
            path.unlink(missing_ok=True)
    except (OSError, GoalPersistenceError):
        logger.warning("Unable to remove inactive goal authorization", exc_info=True)


def approved_session(core: Any, session_id: str) -> dict[str, Any] | None:
    """Revalidate the private grant and the current primary before every attempt."""
    from penguin.core_runtime.session_goal_store import SessionGoalRecord
    from penguin.core_runtime.session_lookup import find_session_store

    def read_primary(manager: Any, key: str) -> Any:
        reader = getattr(manager, "read_session", None)
        if callable(reader):
            result = reader(key, refresh=True)
            if result.status == "loaded":
                return result.session
        return None

    session, manager = find_session_store(core, session_id, load_session=read_primary)
    if session is None or session.id != session_id:
        return None
    record = SessionGoalRecord(
        session, manager, normalize_goal(session.metadata.get(GOAL_METADATA_KEY))
    )
    goal = record.goal
    if not goal or goal["status"] != "active" or not goal.get("time_budget_seconds"):
        return None
    session_id = record.session.id
    permit = _permit(core, session_id)
    if (
        not permit
        or permit.get("session_id") != session_id
        or permit.get("goal_id") != goal["id"]
        or _checkpoint(goal) not in (permit.get("checkpoint"), permit.get("prepared"))
        or permit.get("binding") != _binding(core, record, goal)
    ):
        return None
    base = getattr(record.manager, "base_path", None)
    if base is not None:
        # Do not resurrect deleted work from a live cache or a recovery backup.
        from penguin.system.state import Session

        path = session_path(Path(base), session_id)
        if not path.is_file() or indirect(Path(base)):
            return None
        disk = Session.from_json(path.read_text(encoding="utf-8"))
        if (
            disk.id != session_id
            or normalize_goal(disk.metadata.get(GOAL_METADATA_KEY)) != goal
        ):
            return None
        if any(
            disk.metadata.get(key) != record.session.metadata.get(key)
            for key in ("directory", *_SCOPE_KEYS)
        ):
            return None
    return permit
