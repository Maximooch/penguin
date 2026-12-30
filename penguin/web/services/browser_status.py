"""Passive browser setup and last observed connection, scoped to one caller."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from penguin.security.approval_owner import approval_owner
from penguin.tools.browser_backend import select_browser

if TYPE_CHECKING:
    from penguin.tools.tool_manager import ToolManager


__all__ = ["browser_status"]

_HINTS = {
    "connected": "Last browser action succeeded. Refresh for newer observations.",
    "action_completed": "The last PyDoll action completed. Connection was not probed.",
    "debugging_denied": (
        "Review Chrome permissions at chrome://inspect/#remote-debugging."
    ),
    "daemon_unavailable": "Check that Chrome is running and allows remote debugging.",
    "identity_mismatch": "Return to the original session and agent and check BU_NAME.",
    "stopped": "Daemon stopped. With permission, use browser_status to reconnect.",
    "timeout": "Inspect the current tab before repeating a navigation that timed out.",
    "action_failed": "Check browser_status and debugging permissions before retrying.",
}


def browser_status(
    manager: ToolManager | None,
    auth_method: str | None,
    session_id: str | None,
    agent_id: str | None,
) -> dict[str, Any]:
    """Read metadata without attaching to Chrome or inspecting a page."""
    if (
        auth_method not in {"api_key", "startup_token", "session", "jwt"}
        or not approval_owner()
    ):
        raise HTTPException(403, "A local Penguin credential is required")
    if (session_id is None) != (agent_id is None):
        raise HTTPException(422, "Provide both session_id and agent_id, or neither")
    if manager is None:
        raise HTTPException(503, "Browser settings are unavailable")
    if not manager.tool_capability_policy.allows("browser_status", "browser_status"):
        raise HTTPException(403, "Browser status is disabled for this runtime")
    row = manager.browser_observations.latest(session_id, agent_id)
    if row and not manager.effective_tool_policy({"agent_id": row.agent_id}).allows(
        "browser_status", "browser_status"
    ):
        row = None
    if row is None and session_id is not None:
        raise HTTPException(
            404, "No recent browser observation for this session and agent"
        )
    settings = manager.browser_config
    selection = select_browser(
        settings.backend, harness_enabled=settings.harness_enabled
    )
    state = row.state if row else "not_checked"
    return {
        **selection.public(),
        "connection_state": state,
        "observed_at": row.observed_at if row else None,
        "observed_backend": row.backend if row else None,
        "bu_name": row.bu_name if row else None,
        "session_id": row.session_id if row else None,
        "agent_id": row.agent_id if row else None,
        "hint": _HINTS.get(state, selection.hint),
    }
