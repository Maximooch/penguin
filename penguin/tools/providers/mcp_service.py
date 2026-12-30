"""Resolve authenticated MCP catalogs and own the lifetime of web transports."""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from penguin.integrations.mcp.operator import delegated_mcp_scope, operator_access
from penguin.security.approval_owner import approval_owner
from penguin.tools.providers.mcp import MCPToolProvider, active_mcp_provider

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.security.tool_capabilities import ToolCapabilityPolicy
    from penguin.tools.tool_manager import ToolManager

__all__ = ["MCPService", "mcp_web_scope", "web_mcp_owner"]

logger = logging.getLogger(__name__)
_WEB_OWNER: ContextVar[str | None] = ContextVar("mcp_web_owner", default=None)
_LOCAL_METHODS = frozenset({"api_key", "startup_token", "session", "jwt"})
_MAX_WEB_OWNERS = 32


@contextmanager
def mcp_web_scope(method: str | None) -> Iterator[None]:
    """Bind only verified local principals and preserve scope across async work."""
    key = None
    if method not in {None, "anonymous"}:
        # A recognized web request without a verified local owner fails closed.
        key = (approval_owner() or "") if method in _LOCAL_METHODS else ""
    token = _WEB_OWNER.set(key)
    try:
        with delegated_mcp_scope():
            yield
    finally:
        _WEB_OWNER.reset(token)


def web_mcp_owner() -> str | None:
    """A delegated task with a new principal cannot reuse its caller's servers."""
    key = _WEB_OWNER.get()
    return key if key and key == approval_owner() else None


class MCPService:
    """Own local and web providers. Negotiated ACP providers belong to ACP."""

    def __init__(self, owner: ToolManager) -> None:
        self._owner = owner
        self._lock = threading.RLock()
        self._web: dict[str, MCPToolProvider] = {}
        self._disabled = MCPToolProvider(disabled=True)
        self._stopped = False

    def provider(self, *, create: bool = True) -> MCPToolProvider:
        """Select a provider without connecting or reading its tool catalog."""
        with self._lock:
            if self._stopped:
                return self._disabled
            session = active_mcp_provider(self._owner, None)
            if session is not None:
                return session
            default = self._owner._mcp_provider
            if default is None:
                default = self._owner._mcp_provider = MCPToolProvider(
                    self._owner.config
                )
            if _WEB_OWNER.get() is None and approval_owner() is None:
                operator = operator_access()
                return operator.provider(default) if operator is not None else default
            key = web_mcp_owner()
            if key is None or not default.enabled:
                return self._disabled
            if key not in self._web:
                if len(self._web) >= _MAX_WEB_OWNERS:
                    return self._disabled
                if not create:
                    return MCPToolProvider(default)
                self._web[key] = MCPToolProvider(default)
            return self._web[key]

    def get_tool_schemas(self, policy: ToolCapabilityPolicy) -> list[dict[str, Any]]:
        """Do not start external servers for an agent with no MCP capabilities."""
        provider = self.provider()
        if policy.allowed_names is not None and not any(
            provider.is_mcp_tool(name) and policy.allows(name, name)
            for name in policy.allowed_names
        ):
            return []
        return provider.get_tool_schemas()

    def status(self) -> dict[str, Any]:
        """Inspect one provider without connecting."""
        provider = self.provider(create=False)
        if provider is self._disabled and web_mcp_owner() and not self._stopped:
            if self._owner._mcp_provider.enabled:
                return {**provider.status(), "error": "mcp_owner_limit"}
        return {**provider.status(), "closed": provider.closed}

    def refresh(self) -> list[dict[str, Any]]:
        """Refresh only the active provider."""
        return self.provider().refresh()

    def reconnect(self, server_name: str | None = None) -> dict[str, Any]:
        """Explicitly reopen a web catalog, never a retired ACP session."""
        with self._lock:
            provider = self.provider()
            key = web_mcp_owner()
            if key and self._web.get(key) is provider and provider.closed:
                if server_name is not None and not any(
                    server.name == server_name
                    for server in provider.servers()
                ):
                    raise ValueError("Unknown MCP server")
                new = MCPToolProvider(provider)
                new.changes = provider.changes
                self._web[key] = provider = new
        return provider.reconnect(server_name)

    def close(self) -> dict[str, Any]:
        """Retire only the caller's current catalog."""
        return self.provider().close()

    async def shutdown(self) -> None:
        """Stop all owned transports after background work has drained."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            owned = [*self._web.values(), self._owner._mcp_provider]
            self._web.clear()
        for provider in owned:
            if provider is not None:
                try:
                    await asyncio.to_thread(provider.close)
                except Exception as exc:
                    logger.warning(
                        "MCP provider cleanup failed (%s)", type(exc).__name__
                    )
