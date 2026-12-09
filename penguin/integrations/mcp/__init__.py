"""Model Context Protocol integration package for Penguin."""

from __future__ import annotations

from penguin.integrations.mcp.config import MCPServerConfig, load_mcp_server_configs
from penguin.integrations.mcp.names import (
    MCP_TOOL_PREFIX,
    is_mcp_tool_name,
    make_tool_name,
    sanitize_part,
)

_MANAGER_EXPORTS = {
    "HAS_MCP_SDK",
    "MCPClientManager",
    "MCPServerStatus",
    "MCPToolDefinition",
}


def __getattr__(name: str):
    if name in _MANAGER_EXPORTS:
        from penguin.integrations.mcp import manager

        return getattr(manager, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "HAS_MCP_SDK",
    "MCPClientManager",
    "MCPServerConfig",
    "MCPServerStatus",
    "MCPToolDefinition",
    "MCP_TOOL_PREFIX",
    "is_mcp_tool_name",
    "load_mcp_server_configs",
    "make_tool_name",
    "sanitize_part",
]
