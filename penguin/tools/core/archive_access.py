"""Authorize transcript lookups without accepting an archive root from a model."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from penguin.memory.access import private_agent
from penguin.security.approval_owner import approval_owner
from penguin.security.session_access import bind_tool_scope
from penguin.system.execution_context import get_current_execution_context_dict

__all__ = ["archive_tool_allowed", "execute_archive_tool"]

_SEARCH = "conversation_search"
_OPEN = "conversation_open"


def archive_tool_allowed(
    manager: Any, name: str, context: dict[str, Any] | None = None
) -> bool:
    """Permit local history only within the live caller's workspace and roots."""
    if name not in (_SEARCH, _OPEN):
        return True
    # These local JSON transcripts predate per-user ownership. No request
    # parameter or session metadata proves an authenticated principal owns one.
    if approval_owner() is not None:
        return False
    current = get_current_execution_context_dict()
    try:
        active = bind_tool_scope(current, context)
        session = active.get("session_id") or active.get("conversation_id")
        if private_agent(
            getattr(manager, "_core", None),
            active.get("agent_id") or "default",
            session,
        ):
            return False
        workspace = Path(manager.workspace_root).expanduser().resolve()
        bound = current.get("workspace_root")
        if bound and Path(bound).expanduser().resolve() != workspace:
            return False
        roots = active.get("allowed_roots")
        return roots is None or any(
            (workspace / "conversations").is_relative_to(
                Path(root).expanduser().resolve()
            )
            for root in roots
        )
    except (TypeError, ValueError, OSError, RuntimeError):
        return False


def execute_archive_tool(
    manager: Any,
    name: str,
    params: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Recheck identity and the captured read target immediately before lookup."""
    from penguin.tools.core.conversation_archive import open_session, search

    workspace = Path(manager.workspace_root).expanduser().absolute()
    if params.get("_archive_root") != str(
        workspace / "conversations"
    ) or not archive_tool_allowed(manager, name, context):
        return {"error": "permission_denied", "tool": name}
    if name == _SEARCH:
        return search(
            workspace,
            params["query"],
            limit=params.get("limit", 10),
            agent_id=params.get("agent_id"),
            session_id=params.get("session_id"),
            case_sensitive=params.get("case_sensitive", False),
            date_from=params.get("date_from"),
            date_to=params.get("date_to"),
            roles=params.get("roles"),
        )
    if name != _OPEN:
        raise ValueError("Unknown conversation archive operation")
    return open_session(
        workspace,
        params["session_id"],
        agent_id=params.get("agent_id"),
        message_start=params.get("message_start", 0),
        message_end=params.get("message_end"),
        around_message=params.get("around_message"),
        context_messages=params.get("context_messages", 5),
        include_metadata=params.get("include_metadata", True),
        limit=params.get("limit"),
    )
