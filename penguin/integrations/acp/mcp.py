"""Per-session MCP providers supplied by an ACP client."""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from acp import RequestError

from penguin.integrations.mcp.config import MCPServerConfig, load_mcp_server_configs
from penguin.integrations.mcp.manager import MCPClientManager
from penguin.tools.providers.mcp import MCPToolProvider

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.integrations.mcp.manager import MCPToolDefinition

__all__ = ["session_provider"]


class _SessionManager(MCPClientManager):
    """Interrupt discovery on its own loop before waiting for the actor lock."""

    def __init__(self, configs: list[MCPServerConfig]) -> None:
        super().__init__(configs)
        self._shutdown_requested = threading.Event()
        self._discovering: asyncio.Task[list[MCPToolDefinition]] | None = None

    async def discover(self) -> list[MCPToolDefinition]:
        """Keep the actor alive to unwind connection stacks on cancellation."""
        if self._shutdown_requested.is_set():
            return []
        pending = asyncio.create_task(super().discover())
        self._discovering = pending
        try:
            return await pending
        finally:
            self._discovering = None

    def _interrupt(self) -> None:
        pending = self._discovering
        if pending is not None and not pending.cancelling():
            pending.cancel()

    def close_sync(self) -> dict[str, Any]:
        """Signal the session's pending discovery, then join its actor."""
        self._shutdown_requested.set()
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._interrupt)
        return super().close_sync()


class _SessionProvider(MCPToolProvider):
    def __init__(self, configs: list[MCPServerConfig]) -> None:
        super().__init__()
        self.configs = configs

    @property
    def enabled(self) -> bool:
        return bool(self.configs)

    def _create_manager(self) -> MCPClientManager:
        return _SessionManager(self.configs)


def session_provider(
    servers: list[Any], cwd: Path, config: dict[str, Any]
) -> MCPToolProvider:
    """Validate client descriptors without shell parsing or environment expansion."""
    configured = load_mcp_server_configs(config)
    names = {item.name for item in configured}
    configs = [item for item in configured if item.oauth is None]
    try:
        for server in servers:
            name = server.name
            if not isinstance(name, str) or not name or name in names:
                raise ValueError("MCP server name is missing or duplicate")
            names.add(name)
            kind = getattr(server, "type", "stdio")
            if kind == "stdio":
                if not server.command:
                    raise ValueError("MCP command is empty")
                env = {entry.name: entry.value for entry in server.env}
                configs.append(
                    MCPServerConfig(
                        name=name,
                        command=server.command,
                        args=list(server.args),
                        env=env,
                        cwd=str(cwd),
                    )
                )
            elif kind in {"http", "sse"}:
                url = urlsplit(server.url)
                if url.scheme not in {"http", "https"} or not url.netloc:
                    raise ValueError("MCP URL must be HTTP(S)")
                headers = {header.name: header.value for header in server.headers}
                if any(
                    "\n" in str(value) or "\r" in str(value)
                    for pair in headers.items()
                    for value in pair
                ):
                    raise ValueError("Invalid MCP header")
                configs.append(
                    MCPServerConfig(
                        name=name,
                        url=server.url,
                        transport="streamable_http" if kind == "http" else "sse",
                        http_headers=headers,
                    )
                )
            else:
                raise ValueError("Unsupported MCP transport")
    except (AttributeError, TypeError, ValueError):
        raise RequestError.invalid_params(
            {"reason": "Invalid client MCP configuration"}
        ) from None
    return _SessionProvider(configs)
