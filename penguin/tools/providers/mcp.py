"""ToolManager provider for MCP-hosted tools."""

from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from penguin.integrations.mcp.catalogs import MCPChangeFeed
from penguin.integrations.mcp.config import load_mcp_server_configs
from penguin.integrations.mcp.names import is_mcp_tool_name
from penguin.integrations.mcp.operator import operator_access
from penguin.security.mcp_isolation import isolated_mcp_config

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.config_schema import Config
    from penguin.integrations.mcp.approval import MCPApproval
    from penguin.integrations.mcp.config import MCPServerConfig
    from penguin.integrations.mcp.manager import MCPClientManager
    from penguin.integrations.mcp.operator import _Access

logger = logging.getLogger(__name__)

_SESSION_PROVIDERS: ContextVar[dict[int, Any]] = ContextVar(
    "mcp_session_providers", default={}
)


@contextmanager
def mcp_provider_scope(owner: Any, provider: Any) -> Iterator[None]:
    """Bind MCP configuration to one tool manager and inherited request tasks."""
    token = _SESSION_PROVIDERS.set({**_SESSION_PROVIDERS.get(), id(owner): provider})
    try:
        yield
    finally:
        _SESSION_PROVIDERS.reset(token)


def active_mcp_provider(owner: Any, default: Any) -> Any:
    """Resolve a request-owned provider without mutating shared configuration."""
    return _SESSION_PROVIDERS.get().get(id(owner), default)


class MCPToolProvider:
    """Expose external MCP server tools through Penguin's ToolManager."""

    def __init__(
        self,
        config: dict[str, Any] | Config | MCPToolProvider | None = None,
        *,
        disabled: bool = False,
        operator: _Access | None = None,
    ) -> None:
        self._operator = operator
        if disabled:
            self.config = {}
        elif isinstance(config, MCPToolProvider):
            # Each caller gets fresh transports with the startup configuration.
            self.config = config.config
        else:
            data = (
                config
                if isinstance(config, dict)
                else {"mcp": getattr(config, "mcp", {})}
            )
            self.config = isolated_mcp_config(data)
        self.changes = MCPChangeFeed()
        self._manager: MCPClientManager | None = None
        self._manager_lock = threading.RLock()
        # Closed for good: a provider owned by a closed ACP session must not
        # reconnect (and spawn servers nothing will close) for a background
        # agent that inherited it.
        self._closed = disabled

    @property
    def closed(self) -> bool:
        """Return whether this provider has been permanently retired."""
        return self._closed

    def _authorized(self) -> bool:
        return self._operator is None or operator_access() is self._operator

    def servers(self) -> list[MCPServerConfig]:
        """Desktop grants are visible only to the original operator scope."""
        if not self._authorized():
            return []
        return [
            server for server in load_mcp_server_configs(self.config)
            if server.oauth is None or self._operator is not None
        ]

    @property
    def enabled(self) -> bool:
        """Return whether MCP has enabled server config."""
        return bool(self.servers())

    @property
    def manager(self) -> MCPClientManager:
        """Create the client manager lazily."""
        with self._manager_lock:
            if self._closed or not self._authorized():
                raise RuntimeError("MCP provider is closed")
            if self._manager is None:
                self._manager = self._create_manager()
            return self._manager

    def _create_manager(self) -> MCPClientManager:
        from penguin.integrations.mcp.manager import MCPClientManager

        return MCPClientManager(self.servers(), changes=self.changes)

    def is_mcp_tool(self, tool_name: str) -> bool:
        """Return whether a public tool name belongs to this provider."""
        return is_mcp_tool_name(tool_name)

    def approval_for(self, tool_name: str) -> MCPApproval | None:
        """Return a published definition without connecting to a server."""
        manager = self._manager
        if self._closed or manager is None or not self._authorized():
            return None
        return manager.approval_for(tool_name)

    def _has_mcp_sdk(self) -> bool:
        from penguin.integrations.mcp.manager import HAS_MCP_SDK

        return bool(HAS_MCP_SDK)

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        """Return ToolManager-compatible schemas for discovered MCP tools."""
        with self._manager_lock:
            if self._closed or not self.enabled:
                return []
            manager = self.manager
        # The manager alone owns discovery freshness, pending changes and
        # retry deadlines. A second cache here would mask those transitions.
        return [
            definition.to_penguin_schema() for definition in manager.list_tools_sync()
        ]

    def execute_tool(
        self,
        tool_name: str,
        tool_input: dict[str, Any] | None = None,
        *,
        expected: MCPApproval | None = None,
    ) -> str:
        """Execute an MCP tool and return a JSON string payload."""
        if self._closed:
            return json.dumps(
                {
                    "error": "mcp_provider_closed",
                    "tool": tool_name,
                    "message": "The MCP servers for this session were closed.",
                }
            )
        if not self.enabled:
            return json.dumps(
                {
                    "error": "mcp_disabled",
                    "tool": tool_name,
                    "message": "MCP is not enabled in Penguin config.",
                }
            )
        try:
            result = self.manager.call_tool_sync(
                tool_name, tool_input or {}, expected=expected
            )
            return json.dumps({"status": "ok", "result": result}, indent=2)
        except (ValueError, RuntimeError) as exc:
            logger.debug("MCP tool '%s' failed (%s)", tool_name, type(exc).__name__)
            return json.dumps(
                {
                    "error": "mcp_tool_error",
                    "tool": tool_name,
                    "message": "MCP tool invocation failed.",
                },
                indent=2,
            )
        except Exception as exc:
            logger.warning("MCP tool '%s' failed (%s)", tool_name, type(exc).__name__)
            return json.dumps(
                {
                    "error": "internal_mcp_error",
                    "tool": tool_name,
                    "message": "internal error",
                },
                indent=2,
            )

    def refresh(self) -> list[dict[str, Any]]:
        """Force rediscovery and return fresh ToolManager-compatible schemas."""
        with self._manager_lock:
            if self._closed or not self.enabled:
                return []
            return [tool.to_penguin_schema() for tool in self.manager.refresh_sync()]

    def reconnect(self, server_name: str | None = None) -> dict[str, Any]:
        """Reconnect one or all MCP servers and invalidate cached schemas."""
        with self._manager_lock:
            if self._closed or not self.enabled:
                return self.status()
            result = self.manager.reconnect_sync(server_name)
            return {"enabled": self.enabled, "initialized": True, **result}

    def close(self) -> dict[str, Any]:
        """Close MCP sessions and return diagnostics."""
        with self._manager_lock:
            if self._closed or self._manager is None:
                self._closed = True
                return self.status()
            self._closed = True
            result = self._manager.close_sync()
            return {"enabled": self.enabled, "initialized": True, **result}

    def status(self) -> dict[str, Any]:
        """Return serializable provider diagnostics."""
        if self._manager is None or not self._authorized():
            return {
                "enabled": self.enabled,
                "initialized": False,
                "available": bool(self._has_mcp_sdk()),
                "discovered": False,
                "server_count": len(self.servers()),
                "tool_count": 0,
                "servers": {},
            }
        return {
            "enabled": self.enabled,
            "initialized": True,
            **self._manager.status(),
        }


__all__ = ["MCPToolProvider", "active_mcp_provider", "mcp_provider_scope"]
