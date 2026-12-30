"""MCP client manager for consuming external MCP servers as Penguin tools."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import time
from builtins import BaseExceptionGroup
from concurrent.futures import Future
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from penguin.integrations.mcp.approval import MCPApproval, risk_label
from penguin.integrations.mcp.catalogs import (
    LIST_METHODS,
    MCPChange,
    MCPChangeFeed,
    collect_catalog,
    install_listeners,
)
from penguin.integrations.mcp.names import make_tool_name
from penguin.integrations.mcp.oauth_config import OAuthRequired

if TYPE_CHECKING:
    from collections.abc import Callable

    from penguin.integrations.mcp.catalogs import MCPList
    from penguin.integrations.mcp.config import MCPServerConfig

logger = logging.getLogger(__name__)

_RETRY_DELAYS = (1, 2, 4, 8, 16, 32, 60)

try:  # pragma: no cover - availability depends on optional extra
    from mcp import ClientSession, StdioServerParameters  # type: ignore
    from mcp.client.sse import sse_client  # type: ignore
    from mcp.client.stdio import stdio_client  # type: ignore
    from mcp.client.streamable_http import streamablehttp_client  # type: ignore

    HAS_MCP_SDK = True
except ImportError:  # pragma: no cover - exercised when extra is absent
    ClientSession = None  # type: ignore[assignment]
    StdioServerParameters = None  # type: ignore[assignment]
    sse_client = None  # type: ignore[assignment]
    stdio_client = None  # type: ignore[assignment]
    streamablehttp_client = None  # type: ignore[assignment]
    HAS_MCP_SDK = False


def _requires_login(error: BaseException) -> bool:
    """Recognize an auth failure wrapped in an SDK task group."""
    return isinstance(error, OAuthRequired) or (
        isinstance(error, BaseExceptionGroup)
        and any(_requires_login(child) for child in error.exceptions)
    )


class MCPServerStatus(str, Enum):
    """Lifecycle status for a configured MCP server."""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    FAILED = "failed"
    NEEDS_AUTH = "needs_auth"


@dataclass
class MCPToolDefinition:
    """A discovered MCP tool mapped onto Penguin's public tool surface."""

    public_name: str
    server_name: str
    raw_name: str
    description: str
    input_schema: dict[str, Any]
    approval: MCPApproval | None = None

    def __post_init__(self) -> None:
        """Give manually constructed definitions the conservative defaults."""
        if self.approval is None:
            self.approval = MCPApproval(
                self.server_name, self.raw_name, "stdio", "auto", "unknown"
            )

    def to_penguin_schema(self) -> dict[str, Any]:
        """Return ToolManager-compatible schema."""
        return {
            "name": self.public_name,
            "description": self.description,
            "input_schema": self.input_schema,
            "metadata": {
                "provider": "mcp",
                "mcp_server": self.server_name,
                "mcp_tool": self.raw_name,
                "mcp_approval": self.approval.labels() if self.approval else {},
            },
        }


@dataclass
class MCPServerState:
    """Runtime state for one MCP server connection."""

    config: MCPServerConfig
    status: MCPServerStatus = MCPServerStatus.DISCONNECTED
    tools: dict[str, MCPToolDefinition] = field(default_factory=dict)
    error: str | None = None
    session: Any = None
    stack: AsyncExitStack | None = None
    list_changed: bool = False
    revisions: dict[MCPList, int] = field(default_factory=dict)
    catalogs: dict[MCPList, tuple[int, list[Any]]] = field(default_factory=dict)
    last_changed_at: float | None = None
    failure_count: int = 0
    retry_at: float | None = None

    def cached(self, kind: MCPList) -> list[Any] | None:
        """Return a current listing without exposing stale or partial entries."""
        entry = self.catalogs.get(kind)
        return entry[1] if entry and entry[0] == self.revisions.get(kind, 0) else None

    def catalog_status(self) -> dict[str, Any]:
        """Status is passive. Keep project/resource metadata out of diagnostics."""
        return {
            kind: {
                "revision": self.revisions.get(kind, 0),
                "count": len(rows) if rows is not None else None,
            }
            for kind, rows in (
                ("tools", None if self.list_changed else self.tools),
                ("resources", self.cached("resources")),
                ("prompts", self.cached("prompts")),
            )
        }

    def needs_discovery(self, now: float) -> bool:
        """Retry only on demand, once the previous attempt's delay has elapsed."""
        if self.status == MCPServerStatus.FAILED:
            return self.retry_at is not None and now >= self.retry_at
        if self.status == MCPServerStatus.CONNECTED:
            return self.list_changed or self.session is None
        return self.status == MCPServerStatus.DISCONNECTED


class MCPClientManager:
    """Manage MCP client sessions and tool discovery."""

    def __init__(
        self,
        servers: list[MCPServerConfig],
        *,
        clock: Callable[[], float] = time.monotonic,
        changes: MCPChangeFeed | None = None,
    ) -> None:
        self._clock = clock
        self.changes = changes or MCPChangeFeed()
        self._actor_lock = threading.RLock()
        self._discovery_lock = asyncio.Lock()
        self._closed = False
        self._states = {
            server.name: MCPServerState(config=server)
            for server in servers
            if server.enabled and server.default_tools_approval_mode != "deny"
        }
        self._tool_index: dict[str, MCPToolDefinition] = {}
        # A permission grant names the public tool. Never reassign that name
        # to a different raw tool after a list change or reconnect.
        self._public_names: dict[tuple[str, str], str] = {}
        self._discovered = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._actor_queue: asyncio.Queue[tuple[Any, Future[Any]]] | None = None

    @property
    def available(self) -> bool:
        """Return whether the optional MCP SDK is importable."""
        return HAS_MCP_SDK

    def status(self) -> dict[str, Any]:
        """Return serializable MCP manager status."""
        return {
            "available": self.available,
            "discovered": self._discovered,
            "server_count": len(self._states),
            "tool_count": len(self._tool_index),
            "servers": {
                name: {
                    "status": state.status.value,
                    "transport": state.config.transport,
                    "default_tools_approval_mode": (
                        state.config.default_tools_approval_mode
                    ),
                    "catalogs": state.catalog_status(),
                    "tool_count": len(state.tools),
                    "error": state.error,
                    "tools": sorted(state.tools),
                    "list_changed": state.list_changed,
                    "last_changed_at": state.last_changed_at,
                    "failure_count": state.failure_count,
                    "retry_in_seconds": (
                        max(0.0, state.retry_at - self._clock())
                        if state.retry_at is not None
                        else None
                    ),
                    "output_token_limit": state.config.output_token_limit,
                }
                for name, state in self._states.items()
            },
        }

    def list_tools_sync(self) -> list[MCPToolDefinition]:
        """Discover MCP tools synchronously for ToolManager integration."""
        with self._actor_lock:
            if self._closed:
                return []
            if self._discovered and not any(
                state.needs_discovery(self._clock()) for state in self._states.values()
            ):
                return list(self._tool_index.values())
            return self._run_async(self.discover())

    def list_resources_sync(self, server_name: str) -> list[Any]:
        """List resource descriptors without reading resource contents."""
        return self._run_async(self.list_resources(server_name))

    def list_prompts_sync(self, server_name: str) -> list[Any]:
        """List prompt descriptors without retrieving a prompt."""
        return self._run_async(self.list_prompts(server_name))

    async def list_resources(self, server_name: str) -> list[Any]:
        """List resource descriptors, refreshing only the changed server."""
        return await self._list_catalog(server_name, "resources")

    async def list_prompts(self, server_name: str) -> list[Any]:
        """List prompt descriptors, refreshing only the changed server."""
        return await self._list_catalog(server_name, "prompts")

    async def _list_catalog(self, server_name: str, kind: MCPList) -> list[Any]:
        async with self._discovery_lock:
            if self._closed:
                raise RuntimeError("MCP client manager is closed")
            state = self._states.get(server_name)
            if state is None:
                raise ValueError("Unknown MCP server")
            if state.session is None and state.needs_discovery(self._clock()):
                await self._discover_server(state)
            session = state.session
            if session is None or state.status != MCPServerStatus.CONNECTED:
                raise RuntimeError("MCP server is unavailable")
            cached = state.cached(kind)
            if cached is not None:
                return list(cached)
            revision = state.revisions.get(kind, 0)
            try:
                rows = await collect_catalog(
                    session, kind, state.config.startup_timeout_sec
                )
            except Exception as exc:
                if state.session is session and self._connection_failed(exc):
                    await self._fail(state, exc)
                raise
            if state.session is not session:
                raise RuntimeError("MCP server was disconnected during discovery")
            # A concurrent notification must leave the next lookup dirty.
            state.catalogs[kind] = revision, rows
            return list(rows)

    def approval_for(self, public_name: str) -> MCPApproval | None:
        """Read the published catalog without performing I/O on the caller's loop."""
        tool = self._tool_index.get(public_name)
        return tool.approval if tool and not self._closed else None

    def call_tool_sync(
        self,
        public_name: str,
        arguments: dict[str, Any],
        *,
        expected: MCPApproval | None = None,
    ) -> Any:
        """Call an MCP tool synchronously for ToolManager integration."""
        return self._run_async(
            self.call_tool(public_name, arguments, expected=expected)
        )

    def refresh_sync(self) -> list[MCPToolDefinition]:
        """Force rediscovery synchronously."""
        return self._run_async(self.refresh())

    def reconnect_sync(self, server_name: str | None = None) -> dict[str, Any]:
        """Reconnect one or all MCP servers synchronously."""
        self._run_async(self.reconnect(server_name))
        return self.status()

    def close_sync(self) -> dict[str, Any]:
        """Close all MCP sessions synchronously."""
        with self._actor_lock:
            if self._closed:
                return self.status()
            try:
                if self._loop is not None:
                    self._run_async(self.close())
                else:
                    self._closed = True
            finally:
                self._stop_actor()
            return self.status()

    async def discover(self) -> list[MCPToolDefinition]:
        """Discover new, changed, or retryable servers without polling them."""
        async with self._discovery_lock:
            if self._closed:
                return []
            for state in self._states.values():
                if state.needs_discovery(self._clock()):
                    await self._discover_server(state)
            self._discovered = True
            return list(self._tool_index.values())

    async def _discover_server(self, state: MCPServerState) -> None:
        if not self.available:
            await self._disconnect(state)
            state.status = MCPServerStatus.FAILED
            state.error = "MCP SDK is not installed. Install with `penguin-ai[mcp]`."
            # Retrying cannot install a missing optional dependency.
            return
        await self._connect_and_list_tools(state, set(self._public_names.values()))

    async def refresh(self) -> list[MCPToolDefinition]:
        """Force immediate fresh connections, including during backoff."""
        await self.reconnect()
        return list(self._tool_index.values())

    async def reconnect(self, server_name: str | None = None) -> None:
        """Force rediscovery of just the selected server or all servers."""
        async with self._discovery_lock:
            if self._closed:
                raise RuntimeError("MCP client manager is closed")
            if server_name is not None and server_name not in self._states:
                raise ValueError(f"Unknown MCP server: {server_name}")
            for name, state in self._states.items():
                if server_name is None or server_name == name:
                    await self._disconnect(state)
                    await self._discover_server(state)
            self._discovered = True

    async def call_tool(
        self,
        public_name: str,
        arguments: dict[str, Any],
        *,
        expected: MCPApproval | None = None,
    ) -> Any:
        """Resolve changes before dispatch. A failed call is never replayed."""
        tool = self._tool_index.get(public_name)
        if (
            tool is None
            or self._states[tool.server_name].status != MCPServerStatus.CONNECTED
            or self._states[tool.server_name].needs_discovery(self._clock())
        ):
            await self.discover()
            tool = self._tool_index.get(public_name)
        if tool is None:
            raise ValueError(f"Unknown MCP tool: {public_name}")
        if expected is not None and tool.approval is not expected:
            raise ValueError("MCP tool changed during approval. Refresh and retry.")
        if tool.approval is None or (
            expected is None and tool.approval.prompt
        ):
            raise ValueError("This MCP tool requires approval through ToolManager.")
        state = self._states[tool.server_name]
        session = state.session
        if session is None or state.status != MCPServerStatus.CONNECTED:
            raise RuntimeError(f"MCP server '{tool.server_name}' is not connected")

        try:
            result = await asyncio.wait_for(
                session.call_tool(tool.raw_name, arguments or {}),
                timeout=state.config.tool_timeout_sec,
            )
        except Exception as exc:
            # A normal application error does not imply a dead transport.
            if state.session is session and self._connection_failed(exc):
                await self._fail(state, exc)
            raise
        return self._serialize_call_result(result, state.config.output_token_limit)

    @staticmethod
    def _connection_failed(exc: Exception) -> bool:
        """Recognize lost streams and the SDK's connection-closed response."""
        from anyio import BrokenResourceError, ClosedResourceError, EndOfStream

        return (
            isinstance(
                exc,
                (
                    OSError,
                    EOFError,
                    TimeoutError,
                    BrokenResourceError,
                    ClosedResourceError,
                    EndOfStream,
                ),
            )
            or _requires_login(exc)
            or getattr(getattr(exc, "error", None), "code", None) == -32000
        )

    async def close(self) -> None:
        """Permanently close all sessions and discard all tool definitions."""
        async with self._discovery_lock:
            self._closed = True
            for state in self._states.values():
                await self._disconnect(state)
            self._public_names.clear()
            self._discovered = False

    def _clear_server_tools(self, state: MCPServerState) -> None:
        """Remove only this server's tool definitions."""
        self._tool_index = {
            key: tool
            for key, tool in self._tool_index.items()
            if tool.server_name != state.config.name
        }
        state.tools = {}

    async def _disconnect(self, state: MCPServerState) -> None:
        """Detach handles before closing, even if cleanup itself fails."""
        stack, state.stack = state.stack, None
        state.session = None
        state.status = MCPServerStatus.DISCONNECTED
        state.list_changed = False
        state.last_changed_at = None
        state.catalogs.clear()
        state.error = None
        state.retry_at = None
        state.failure_count = 0
        self._clear_server_tools(state)
        if stack is not None:
            try:
                await stack.aclose()
            except Exception as exc:
                logger.warning("MCP cleanup failed (%s)", type(exc).__name__)

    async def _fail(self, state: MCPServerState, exc: Exception) -> None:
        """A failed server owns no connection and publishes no stale schemas."""
        failures = state.failure_count + 1
        await self._disconnect(state)
        self._record_failure(state, failures, exc)

    def _record_failure(
        self, state: MCPServerState, failures: int, exc: Exception
    ) -> None:
        """Schedule a future attempt without starting a timer or reconnecting."""
        state.failure_count = failures
        if _requires_login(exc):
            state.status = MCPServerStatus.NEEDS_AUTH
            state.error = "MCP OAuth sign-in required. Run penguin mcp login NAME."
            state.retry_at = None
            return
        state.status = MCPServerStatus.FAILED
        # Transport exceptions often include credential-bearing URLs or headers.
        state.error = type(exc).__name__
        delay = _RETRY_DELAYS[min(failures, len(_RETRY_DELAYS)) - 1]
        state.retry_at = self._clock() + delay
        logger.warning(
            "MCP server '%s' failed, retry eligible in %ss: %s",
            state.config.name,
            delay,
            state.error,
        )

    async def _connect_and_list_tools(
        self,
        state: MCPServerState,
        existing: set[str],
    ) -> None:
        state.status = MCPServerStatus.CONNECTING
        state.error = None
        try:
            session = await self._ensure_session(state)
            state.session = session
            install_listeners(
                session, lambda kind: self._mark_changed(state, session, kind)
            )
            # Clear before requesting the list. A notification during the
            # request remains pending for the next demand.
            state.list_changed = False
            definitions: dict[str, MCPToolDefinition] = {}
            names: dict[tuple[str, str], str] = {}
            tools = await collect_catalog(
                session, "tools", state.config.startup_timeout_sec
            )
            for raw_tool in tools:
                raw_name = str(getattr(raw_tool, "name", ""))
                if not raw_name or not state.config.allows_tool(raw_name):
                    continue
                key = state.config.name, raw_name
                if key in names:
                    raise ValueError(f"Duplicate MCP tool name '{raw_name}'")
                public_name = self._public_names.get(key) or make_tool_name(
                    state.config.name, raw_name, existing
                )
                names[key] = public_name
                existing.add(public_name)
                input_schema = getattr(raw_tool, "inputSchema", None) or getattr(
                    raw_tool,
                    "input_schema",
                    None,
                )
                if not isinstance(input_schema, dict):
                    input_schema = {"type": "object", "properties": {}}
                description = str(getattr(raw_tool, "description", "") or "")
                definition = MCPToolDefinition(
                    public_name=public_name,
                    server_name=state.config.name,
                    raw_name=raw_name,
                    description=(
                        description or f"MCP tool {raw_name} from {state.config.name}"
                    ),
                    input_schema=input_schema,
                    approval=MCPApproval(
                        state.config.name,
                        raw_name,
                        state.config.transport,
                        state.config.default_tools_approval_mode,
                        risk_label(
                            state.config.name, raw_name,
                            getattr(raw_tool, "annotations", None),
                        ),
                    ),
                )
                definitions[public_name] = definition
            # Publish only a complete list. Failed iteration must not leave a
            # partly updated index or retain tools removed by the server.
            if state.session is not session:
                return
            self._clear_server_tools(state)
            state.tools = definitions
            self._public_names.update(names)
            self._tool_index = {**self._tool_index, **definitions}
            state.status = MCPServerStatus.CONNECTED
            state.failure_count = 0
            state.retry_at = None
        except asyncio.CancelledError:
            await self._disconnect(state)
            raise
        except Exception as exc:
            if state.status not in {MCPServerStatus.FAILED, MCPServerStatus.NEEDS_AUTH}:
                await self._fail(state, exc)

    def _mark_changed(
        self, state: MCPServerState, session: Any, kind: MCPList
    ) -> None:
        if self._closed or state.session is not session:
            return
        revision = state.revisions.get(kind, 0) + 1
        state.revisions[kind] = revision
        if kind == "tools":
            state.list_changed = True
        else:
            state.catalogs.pop(kind, None)
        state.last_changed_at = time.time()
        self.changes.publish(MCPChange(state.config.name, kind, revision))

    async def _ensure_session(self, state: MCPServerState) -> Any:
        """Open or return a persistent MCP stdio session."""
        if state.session is not None:
            return state.session
        if not HAS_MCP_SDK:
            raise RuntimeError(
                "MCP SDK is not installed. Install with `penguin-ai[mcp]`."
            )

        from penguin.integrations.mcp.session_owner import owned_session

        def disconnected(session: Any, error: Exception) -> None:
            # The owner already unwound the resources. An old connection
            # finishing late must never tear down its replacement.
            if state.session is not session:
                return
            state.session = None
            state.stack = None
            state.list_changed = False
            state.catalogs.clear()
            self._clear_server_tools(state)
            self._record_failure(state, state.failure_count + 1, error)

        stack = AsyncExitStack()
        try:
            session = await stack.enter_async_context(
                owned_session(
                    lambda resources: self._open_session(state, resources),
                    state.config.startup_timeout_sec,
                    disconnected,
                )
            )
        except BaseException:
            await stack.aclose()
            raise
        state.stack = stack
        state.session = session
        return session

    async def _open_session(self, state: MCPServerState, stack: AsyncExitStack) -> Any:
        """Open SDK streams on their dedicated connection owner task."""
        if state.config.transport == "stdio":
            params = StdioServerParameters(  # type: ignore[misc]
                command=state.config.command,
                args=state.config.args,
                env=state.config.env or None,
                cwd=state.config.cwd,
            )
            read_stream, write_stream = await stack.enter_async_context(
                stdio_client(params)
            )
        elif state.config.oauth is not None:
            try:
                from penguin.integrations.mcp.oauth_client import open_oauth_streams
            except ImportError:
                raise OAuthRequired("MCP OAuth requires mcp>=1.30,<2") from None
            read_stream, write_stream = await open_oauth_streams(state.config, stack)
        elif state.config.transport == "streamable_http":
            if streamablehttp_client is None:
                raise RuntimeError("MCP streamable HTTP client is unavailable")
            read_stream, write_stream, _session_id = await stack.enter_async_context(
                streamablehttp_client(
                    state.config.url or "",
                    headers=state.config.resolved_http_headers or None,
                    timeout=state.config.startup_timeout_sec,
                    sse_read_timeout=state.config.tool_timeout_sec,
                )
            )
        elif state.config.transport == "sse":
            if sse_client is None:
                raise RuntimeError("MCP SSE client is unavailable")
            read_stream, write_stream = await stack.enter_async_context(
                sse_client(
                    state.config.url or "",
                    headers=state.config.resolved_http_headers or None,
                    timeout=state.config.startup_timeout_sec,
                    sse_read_timeout=state.config.tool_timeout_sec,
                )
            )
        else:
            raise ValueError(f"Unsupported MCP transport: {state.config.transport}")

        session = None

        async def on_message(message: Any) -> None:
            notification = getattr(message, "root", message)
            kind = LIST_METHODS.get(getattr(notification, "method", None))
            if session is not None and kind is not None:
                self._mark_changed(state, session, kind)

        # Older SDKs may only expose the callback attributes installed after
        # initialization. Do not mask exceptions from the session constructor.
        options = {}
        if "message_handler" in inspect.signature(ClientSession).parameters:
            options["message_handler"] = on_message
        session = await stack.enter_async_context(
            ClientSession(read_stream, write_stream, **options)
        )
        await session.initialize()
        return session

    @staticmethod
    def _cap_output(value: Any, output_limit: int | None) -> Any:
        """Return value or a capped/truncated MCP tool result payload."""
        if not output_limit:
            return value
        try:
            serialized = json.dumps(value, ensure_ascii=False)
        except TypeError:
            serialized = str(value)
        if len(serialized) <= output_limit:
            return value
        return {
            "truncated": True,
            "output_token_limit": output_limit,
            "content": serialized[:output_limit],
        }

    @staticmethod
    def _serialize_call_result(result: Any, output_limit: int | None = None) -> Any:
        """Convert MCP SDK result objects into capped JSON-ish data."""
        if hasattr(result, "model_dump"):
            serialized = result.model_dump()
        elif hasattr(result, "dict"):
            serialized = result.dict()
        elif hasattr(result, "content"):
            content = getattr(result, "content")
            serialized = [
                MCPClientManager._serialize_call_result(item) for item in content
            ]
        elif isinstance(result, (str, int, float, bool)) or result is None:
            serialized = result
        elif isinstance(result, list):
            serialized = [
                MCPClientManager._serialize_call_result(item) for item in result
            ]
        elif isinstance(result, dict):
            serialized = {
                key: MCPClientManager._serialize_call_result(value)
                for key, value in result.items()
            }
        else:
            try:
                serialized = json.loads(
                    json.dumps(
                        result,
                        default=lambda value: getattr(value, "__dict__", str(value)),
                    )
                )
            except Exception:
                serialized = str(result)
        return MCPClientManager._cap_output(serialized, output_limit)

    def _run_async(self, coro: Any) -> Any:
        """Run manager coroutines on one actor task.

        The actor serializes manager operations. Each connection has its own
        lifetime task so independent reconnects can close in any order.
        """
        if threading.current_thread() is self._loop_thread:
            coro.close()
            raise RuntimeError("MCP actor cannot block on itself")
        with self._actor_lock:
            try:
                if self._closed:
                    raise RuntimeError("MCP client manager is closed")
                loop, queue = self._ensure_actor()
                future: Future[Any] = Future()
                loop.call_soon_threadsafe(queue.put_nowait, (coro, future))
            except BaseException:
                coro.close()
                raise
            return future.result()

    def _ensure_actor(
        self,
    ) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[tuple[Any, Future[Any]]]]:
        """Serialize startup and publish the queue only after the loop runs."""
        with self._actor_lock:
            if self._closed:
                raise RuntimeError("MCP client manager is closed")
            return self._start_actor()

    def _start_actor(
        self,
    ) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[tuple[Any, Future[Any]]]]:
        if (
            self._loop is not None
            and self._loop.is_running()
            and self._actor_queue is not None
        ):
            return self._loop, self._actor_queue

        ready = threading.Event()
        loop = asyncio.new_event_loop()

        def run_loop() -> None:
            asyncio.set_event_loop(loop)
            self._actor_queue = asyncio.Queue()
            loop.call_soon(ready.set)
            try:
                loop.run_until_complete(self._actor_worker())
            finally:
                loop.close()

        thread = threading.Thread(
            target=run_loop,
            name="penguin-mcp-client-loop",
            daemon=True,
        )
        thread.start()
        if not ready.wait(timeout=5) or self._actor_queue is None:
            loop.call_soon_threadsafe(loop.stop)
            raise RuntimeError("MCP actor failed to start")
        self._loop = loop
        self._loop_thread = thread
        return loop, self._actor_queue

    async def _actor_worker(self) -> None:
        assert self._actor_queue is not None
        while True:
            coro, future = await self._actor_queue.get()
            if coro is None:
                future.set_result(None)
                return
            try:
                result = await coro
            except BaseException as exc:  # pragma: no cover - re-raised by caller
                future.set_exception(exc)
            else:
                future.set_result(result)

    def _stop_actor(self) -> None:
        if self._loop is None or self._actor_queue is None:
            return
        future: Future[Any] = Future()
        self._loop.call_soon_threadsafe(
            self._actor_queue.put_nowait,
            (None, future),
        )
        future.result(timeout=5)
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=5)
        self._loop = None
        self._loop_thread = None
        self._actor_queue = None


__all__ = [
    "HAS_MCP_SDK",
    "MCPClientManager",
    "MCPServerStatus",
    "MCPToolDefinition",
]
