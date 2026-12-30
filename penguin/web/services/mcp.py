"""Credential-bound diagnostics and explicit MCP lifecycle operations."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal

from fastapi import HTTPException

from penguin.tools.providers.mcp_service import MCPService, web_mcp_owner
from penguin.web.schemas.mcp import MCPHostStatus

if TYPE_CHECKING:
    from fastapi import Request

    from penguin.core import PenguinCore

__all__ = ["host_operation", "visible_mcp_service"]

_Action = Literal["status", "refresh", "reconnect", "close"]


def visible_mcp_service(core: PenguinCore) -> MCPService | None:
    """Startup capability restrictions apply to diagnostics and controls too."""
    manager = getattr(core, "tool_manager", None)
    service = getattr(manager, "mcp_service", None)
    if not isinstance(service, MCPService):
        return None
    policy = manager.tool_capability_policy
    if policy.allowed_names is not None and not any(
        name.startswith("mcp__") and policy.allows(name, name)
        for name in policy.allowed_names
    ):
        return None
    return service


def _authorize(request: Request, action: _Action) -> bool:
    """Return whether individual server details are authorized for this request."""
    config = getattr(request.app.state, "auth_config", None)
    if getattr(config, "auth_enabled", None) is False and action == "status":
        return False
    if not getattr(request.state, "authenticated", False) or not web_mcp_owner():
        raise HTTPException(403, "MCP control requires a local Penguin credential")
    if request.state.auth_method == "session" and action != "status":
        # A cross-site link or form must not be able to start configured programs.
        origin = request.headers.get("origin")
        trusted = (
            origin == f"{request.url.scheme}://{request.url.netloc}"
            if origin
            else request.headers.get("sec-fetch-site") == "same-origin"
        )
        if not trusted:
            raise HTTPException(403, "MCP control requires a same-origin request")
    return True


def _perform(
    service: MCPService, action: _Action, server_name: str | None
) -> MCPHostStatus:
    """Run a blocking SDK operation in the caller's copied context."""
    try:
        if action == "refresh":
            service.refresh()
        elif action == "reconnect":
            service.reconnect(server_name)
        elif action == "close":
            service.close()
        status = service.status()
        if status.get("error") == "mcp_owner_limit":
            raise HTTPException(503, "MCP credential limit reached")
        return MCPHostStatus.model_validate(status)
    except ValueError as exc:
        if str(exc).startswith("Unknown MCP server"):
            raise HTTPException(404, "Unknown MCP server") from None
        raise HTTPException(422, "Invalid MCP server configuration") from None
    except (OSError, RuntimeError):
        raise HTTPException(503, "MCP control unavailable") from None


async def host_operation(
    core: PenguinCore, request: Request, action: _Action, server_name: str | None = None
) -> MCPHostStatus:
    """Expose only the caller's transport. Anonymous status is aggregate-only."""
    details = _authorize(request, action)
    service = visible_mcp_service(core)
    if service is None:
        if action != "status":
            raise HTTPException(403, "MCP is unavailable for this runtime")
        return MCPHostStatus(enabled=False, initialized=False)
    result = await asyncio.to_thread(_perform, service, action, server_name)
    if not details:
        result.servers.clear()
    else:
        policy = core.tool_manager.tool_capability_policy
        if policy.restricted:
            for row in result.servers.values():
                row.tools = [name for name in row.tools if policy.allows(name, name)]
                row.tool_count = len(row.tools)
                if "tools" in row.catalogs and not row.list_changed:
                    row.catalogs["tools"].count = row.tool_count
            result.tool_count = sum(row.tool_count for row in result.servers.values())
    return result
