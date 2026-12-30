"""User-selected access modes for local sessions in this backend process."""

from __future__ import annotations

import logging
from threading import RLock
from typing import Any, Literal

from penguin.security.approval_owner import approval_owner

logger = logging.getLogger(__name__)

AccessMode = Literal["workspace", "full_access"]
_full_access_sessions: set[tuple[str | None, str]] = set()
_lock = RLock()


class ToolScopeMismatch(ValueError):
    """A nested tool attempted to replace a live caller's identity or policy."""


def _session_alias(context: dict[str, Any]) -> str | None:
    selected = None
    for key in ("session_id", "conversation_id"):
        value = context.get(key)
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not value.strip():
            raise ToolScopeMismatch("A valid tool session ID is required.")
        if selected is not None and selected != value:
            raise ToolScopeMismatch("Tool session and conversation IDs disagree.")
        selected = value
    return selected


def bind_tool_scope(
    current: dict[str, Any], supplied: dict[str, Any] | None
) -> dict[str, Any]:
    """Resolve both session aliases before applying local permission settings."""
    supplied = supplied if isinstance(supplied, dict) else {}
    active = _session_alias(current)
    requested = _session_alias(supplied)
    if active and requested and active != requested:
        raise ToolScopeMismatch("Tool context conflicts with the active session.")
    merged = {**current, **supplied}
    if session := active or requested:
        merged["session_id"] = merged["conversation_id"] = session
    if active or current.get("approval_policy") is not None:
        if merged.get("approval_policy") != current.get("approval_policy"):
            raise ToolScopeMismatch("Tool context conflicts with the approval policy.")
        # A cached local overlay must be recalculated under the current
        # credential. An explicit full-access field is never proof of consent.
        if (
            merged.get("permission_mode") == "full_access"
            and current.get("permission_mode") != "full_access"
            and not merged.get("_session_access_override")
        ):
            raise ToolScopeMismatch("Tool context cannot grant full access.")
    if current.get("permission_mode") and merged.get("permission_mode") != "read_only":
        merged["permission_mode"] = current["permission_mode"]
    if current.get("subagents_enabled") is False:
        merged["subagents_enabled"] = False
    if current.get("agent_mode") == "plan":
        merged["agent_mode"] = "plan"
    if current.get("agent_id"):
        merged["agent_id"] = current["agent_id"]
    roots = ("directory", "project_root", "workspace_root", "allowed_roots")
    if any(current.get(key) is not None for key in roots):
        for key in roots:
            merged[key] = current.get(key)
    return apply_session_access(merged)


def get_session_access(session_id: str) -> AccessMode:
    """Read a session's access mode; new sessions start in workspace mode."""
    with _lock:
        key = (approval_owner(), session_id)
        return "full_access" if key in _full_access_sessions else "workspace"


def set_session_access(session_id: str, mode: AccessMode) -> None:
    """Change only the selected session's mode, until the backend exits."""
    if not session_id:
        raise ValueError("A session ID is required")
    if mode not in {"workspace", "full_access"}:
        raise ValueError("Access mode must be workspace or full_access")
    with _lock:
        if mode == "full_access":
            _full_access_sessions.add((approval_owner(), session_id))
        else:
            _full_access_sessions.discard((approval_owner(), session_id))
    logger.info("Session access changed: session=%s mode=%s", session_id, mode)


def apply_session_access(context: dict[str, Any]) -> dict[str, Any]:
    """Apply local access without replacing an external execution policy."""
    result = dict(context)
    # Remove our earlier overlay before re-reading a setting changed mid-turn.
    if result.pop("_session_access_override", False):
        if result.get("permission_mode") == "full_access":
            result.pop("permission_mode", None)
    if result.get("permission_mode") or result.get("approval_policy") is not None:
        return result
    session_id = result.get("session_id") or result.get("conversation_id")
    if session_id and get_session_access(session_id) == "full_access":
        result["permission_mode"] = "full_access"
        result["_session_access_override"] = True
    return result


__all__ = [
    "AccessMode",
    "ToolScopeMismatch",
    "apply_session_access",
    "bind_tool_scope",
    "get_session_access",
    "set_session_access",
]
