"""Status and lifecycle controls for Penguin as an MCP client."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response

from penguin.web.routes import get_core
from penguin.web.schemas.mcp import MCPHostStatus
from penguin.web.services.mcp import host_operation

__all__ = ["mcp_router"]


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Authorization, Cookie, X-API-Key"


mcp_router = APIRouter(
    prefix="/api/v1/mcp", tags=["mcp"], dependencies=[Depends(_private)]
)


@mcp_router.get("", response_model=MCPHostStatus)
async def get_mcp_status(
    request: Request, refresh: bool = False, core: Any = Depends(get_core)
) -> MCPHostStatus:
    """Inspect this caller's catalog. A refresh can start external programs."""
    return await host_operation(core, request, "refresh" if refresh else "status")


@mcp_router.post("/refresh", response_model=MCPHostStatus)
async def refresh_mcp(request: Request, core: Any = Depends(get_core)) -> MCPHostStatus:
    """Refresh the caller's active MCP catalog."""
    return await host_operation(core, request, "refresh")


@mcp_router.post("/reconnect", response_model=MCPHostStatus)
async def reconnect_mcp(
    request: Request,
    server_name: str | None = Query(None, min_length=1, max_length=256),
    core: Any = Depends(get_core),
) -> MCPHostStatus:
    """Reconnect one or all servers, reopening a closed catalog explicitly."""
    return await host_operation(core, request, "reconnect", server_name)


@mcp_router.post("/close", response_model=MCPHostStatus)
async def close_mcp(request: Request, core: Any = Depends(get_core)) -> MCPHostStatus:
    """Retire all MCP transports owned by the current credential."""
    return await host_operation(core, request, "close")
