"""Demand-driven discovery and transport ownership, without remote servers."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.integrations.mcp import manager as mcp
from penguin.integrations.mcp.config import MCPServerConfig
from penguin.integrations.mcp.manager import MCPClientManager, MCPServerStatus
from penguin.security.approval import get_approval_manager
from penguin.tools.providers.mcp import MCPToolProvider
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AsyncExitStack
    from pathlib import Path


class _Session:
    def __init__(self, server: str, transport: _Transport) -> None:
        self.server = server
        self.transport = transport
        self.on_tools_list_changed: Callable[[], None] = lambda: None
        self.list_calls = 0
        self.tool_calls: list[str] = []
        self.closed = False
        self.owner = asyncio.current_task()
        self.call_error: Exception | None = None
        self.notify_during_list = False
        self.partial_failure = False

    async def list_tools(self) -> SimpleNamespace:
        self.list_calls += 1
        if self.transport.failures[self.server]:
            self.transport.failures[self.server] -= 1
            raise ConnectionError("not ready")
        if self.notify_during_list:
            self.notify_during_list = False
            self.on_tools_list_changed()

        def tools() -> Iterator[SimpleNamespace]:
            for name in self.transport.names[self.server]:
                yield SimpleNamespace(name=name)
                if self.partial_failure:
                    raise ValueError("invalid second tool")

        return SimpleNamespace(tools=tools())

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, str]:
        self.tool_calls.append(name)
        if self.call_error is not None:
            raise self.call_error
        return {"called": name}

    async def close(self) -> None:
        self.transport.closes.append(
            (self.server, asyncio.current_task() is self.owner)
        )
        self.closed = True


class _Transport:
    def __init__(self) -> None:
        self.now = 100.0
        self.failures: Counter[str] = Counter()
        self.names = {"flaky": ["ping"], "healthy": ["ok"]}
        self.sessions: dict[str, list[_Session]] = defaultdict(list)
        self.closes: list[tuple[str, bool]] = []
        self.opens: list[int] = []

    async def open(self, state: Any, stack: AsyncExitStack) -> _Session:
        self.opens.append(threading.get_ident())
        server = state.config.name
        session = _Session(server, self)
        self.sessions[server].append(session)
        stack.push_async_callback(session.close)
        return session


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> _Transport:
    monkeypatch.setattr(mcp, "HAS_MCP_SDK", True)
    monkeypatch.delenv("PENGUIN_MCP_SERVERS_JSON", raising=False)
    return _Transport()


@pytest.fixture
def provider(transport: _Transport) -> Iterator[MCPToolProvider]:
    provider = MCPToolProvider(
        {"mcp": {"enabled": True, "servers": {"local": {"command": "fake"}}}}
    )
    manager = MCPClientManager(
        [MCPServerConfig(name=n, command="fake") for n in transport.names],
        clock=lambda: transport.now,
    )
    manager._open_session = transport.open
    provider._manager = manager
    try:
        yield provider
    finally:
        provider.close()
        assert manager._loop_thread is None
        assert all(same_task for _, same_task in transport.closes)
        assert all(s.closed for stream in transport.sessions.values() for s in stream)


def _names(provider: MCPToolProvider) -> set[str]:
    return {schema["name"] for schema in provider.get_tool_schemas()}


def test_capped_retry_only_on_demand_and_only_for_the_failed_server(
    provider: MCPToolProvider, transport: _Transport
) -> None:
    delays = [1, 2, 4, 8, 16, 32, 60, 60]
    transport.failures["flaky"] = len(delays)
    manager = provider.manager
    state = manager._states["flaky"]
    for attempt, delay in enumerate(delays, start=1):
        assert _names(provider) == {"mcp__healthy__ok"}
        assert state.session is state.stack is None
        assert state.tools == {}
        assert transport.sessions["flaky"][-1].closed
        status = provider.status()["servers"]["flaky"]
        assert status["status"] == "failed"
        assert status["failure_count"] == attempt
        assert status["retry_in_seconds"] == delay
        transport.now += delay - 0.25
        assert _names(provider) == {"mcp__healthy__ok"}
        with pytest.raises(ValueError, match="Unknown MCP tool"):
            manager.call_tool_sync("mcp__flaky__ping", {})
        transport.now += 0.25
        assert provider.status()["servers"]["flaky"]["retry_in_seconds"] == 0
        assert len(transport.sessions["flaky"]) == attempt
    assert _names(provider) == {"mcp__healthy__ok", "mcp__flaky__ping"}
    assert state.failure_count == 0 and state.retry_at is None
    assert len(transport.sessions["healthy"]) == 1
    assert transport.sessions["healthy"][0].list_calls == 1


def test_manual_reconnect_bypasses_delay_without_touching_peers(
    provider: MCPToolProvider, transport: _Transport
) -> None:
    transport.failures["flaky"] = 1
    assert _names(provider) == {"mcp__healthy__ok"}
    assert provider.reconnect("flaky")["tool_count"] == 2
    healthy = transport.sessions["healthy"][0]
    first = transport.sessions["flaky"][-1]
    provider.reconnect("flaky")
    assert first.closed and not healthy.closed
    first.on_tools_list_changed()
    assert not provider.status()["servers"]["flaky"]["list_changed"]
    with pytest.raises(ValueError, match="Unknown MCP server"):
        provider.reconnect("missing")
    assert len(provider.refresh()) == 2
    assert healthy.closed


def test_notification_consumption_never_loses_a_concurrent_change(
    provider: MCPToolProvider, transport: _Transport
) -> None:
    assert len(_names(provider)) == 2
    session = transport.sessions["flaky"][0]
    transport.names["flaky"] = ["updated"]
    session.notify_during_list = True
    session.on_tools_list_changed()
    session.on_tools_list_changed()
    assert session.list_calls == 1
    # A change also invalidates an old tool name used without listing again.
    with pytest.raises(ValueError, match="Unknown MCP tool"):
        provider.manager.call_tool_sync("mcp__flaky__ping", {})
    assert session.tool_calls == []
    assert session.list_calls == 2
    assert provider.status()["servers"]["flaky"]["list_changed"]
    assert _names(provider) == {"mcp__healthy__ok", "mcp__flaky__updated"}
    assert not provider.status()["servers"]["flaky"]["list_changed"]
    assert session.list_calls == 3 and not session.closed
    assert transport.sessions["healthy"][0].list_calls == 1


def test_list_change_cannot_retarget_a_public_name(
    provider: MCPToolProvider, transport: _Transport
) -> None:
    transport.names["flaky"] = ["read-file", "read_file"]
    _names(provider)
    session = transport.sessions["flaky"][0]
    transport.names["flaky"] = ["read_file"]
    session.on_tools_list_changed()
    with pytest.raises(ValueError, match="Unknown MCP tool"):
        provider.manager.call_tool_sync("mcp__flaky__read_file", {})
    assert session.tool_calls == []
    assert provider.manager.call_tool_sync("mcp__flaky__read_file_2", {}) == {
        "called": "read_file"
    }
    provider.reconnect("flaky")
    assert _names(provider) == {"mcp__healthy__ok", "mcp__flaky__read_file_2"}


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [True, False])
async def test_approval_resumes_only_the_original_mcp_tool(
    provider: MCPToolProvider,
    transport: _Transport,
    monkeypatch: pytest.MonkeyPatch,
    removed: bool,
) -> None:
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    manager = ToolManager({}, lambda *_: None, fast_startup=True)
    manager._mcp_provider = provider
    transport.names["flaky"] = ["read-file", "read_file"]
    _names(provider)
    session = transport.sessions["flaky"][0]
    approvals = get_approval_manager()
    approvals.reset()
    pending: asyncio.Queue[Any] = asyncio.Queue()
    approvals.on_request_created(pending.put_nowait)
    task = asyncio.create_task(
        manager.execute_tool_async(
            "mcp__flaky__read_file",
            {"value": "test"},
            {"session_id": "demo", "approval_policy": {"network": "ask"}},
        )
    )
    try:
        request = await asyncio.wait_for(pending.get(), timeout=3)
        assert request.operation == "network.post" and session.tool_calls == []
        if removed:
            transport.names["flaky"] = ["read_file"]
            session.on_tools_list_changed()
        approvals.approve(request.id)
        result = json.loads(await asyncio.wait_for(task, timeout=3))
        if removed:
            assert result["error"] == "mcp_tool_error"
            assert session.tool_calls == []
        else:
            assert result["status"] == "ok"
            assert session.tool_calls == ["read-file"]
        assert pending.empty() and not approvals.get_pending()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        approvals.reset()


def test_partial_list_failure_drops_old_and_new_tools(
    provider: MCPToolProvider, transport: _Transport
) -> None:
    _names(provider)
    session = transport.sessions["flaky"][0]
    transport.names["flaky"] = ["first", "second"]
    session.partial_failure = True
    session.on_tools_list_changed()
    assert _names(provider) == {"mcp__healthy__ok"}
    assert session.closed
    state = provider.manager._states["flaky"]
    assert state.status == MCPServerStatus.FAILED and not state.tools
    assert state.session is state.stack is None
    transport.now += 1
    assert len(_names(provider)) == 3


@pytest.mark.parametrize("error", [ConnectionError("ended"), TimeoutError()])
def test_transport_failure_never_replays_the_call(
    provider: MCPToolProvider,
    transport: _Transport,
    error: Exception,
) -> None:
    _names(provider)
    manager = provider.manager
    session = transport.sessions["flaky"][0]
    session.call_error = error
    with pytest.raises(type(error)):
        manager.call_tool_sync("mcp__flaky__ping", {})
    assert session.closed and session.tool_calls == ["ping"]
    assert _names(provider) == {"mcp__healthy__ok"}
    transport.now += 1
    assert manager.call_tool_sync("mcp__flaky__ping", {}) == {"called": "ping"}
    assert len(transport.sessions["flaky"]) == 2
    assert transport.sessions["flaky"][1].tool_calls == ["ping"]


def test_application_error_keeps_the_connection(
    provider: MCPToolProvider, transport: _Transport
) -> None:
    _names(provider)
    session = transport.sessions["flaky"][0]
    session.call_error = ValueError("invalid arguments")
    with pytest.raises(ValueError, match="invalid arguments"):
        provider.manager.call_tool_sync("mcp__flaky__ping", {})
    assert not session.closed
    assert len(_names(provider)) == 2 and session.list_calls == 1


def test_no_sdk_does_not_trigger_retries(
    provider: MCPToolProvider,
    transport: _Transport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp, "HAS_MCP_SDK", False)
    assert not _names(provider)
    transport.now += 9999
    status = provider.status()["servers"]["flaky"]
    assert status["status"] == "failed" and status["retry_in_seconds"] is None
    assert not _names(provider) and not transport.opens


def test_concurrent_first_use_has_one_actor_and_close_is_terminal(
    provider: MCPToolProvider, transport: _Transport
) -> None:
    manager = provider.manager
    barrier = threading.Barrier(8)

    def query() -> tuple[int, set[str]]:
        barrier.wait(timeout=5)
        loop, _ = manager._ensure_actor()
        return id(loop), _names(provider)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = [pool.submit(query) for _ in range(8)]
        outcomes = [f.result(timeout=10) for f in results]
    assert len({loop for loop, _ in outcomes}) == 1
    assert all(len(names) == 2 for _, names in outcomes)
    assert len(transport.opens) == 2 and len(set(transport.opens)) == 1
    thread = manager._loop_thread
    assert thread is not None
    closed = provider.close()
    assert not thread.is_alive() and not closed["discovered"]
    assert closed["tool_count"] == 0
    assert all(row["status"] == "disconnected" for row in closed["servers"].values())
    assert not provider.refresh() and not _names(provider)
    assert manager.list_tools_sync() == []
    with pytest.raises(RuntimeError, match="closed"):
        manager.call_tool_sync("mcp__flaky__ping", {})
    assert len(transport.opens) == 2


def test_provider_creates_only_one_manager_on_concurrent_first_use(
    monkeypatch: pytest.MonkeyPatch, transport: _Transport
) -> None:
    provider = MCPToolProvider(
        {"mcp": {"enabled": True, "servers": {"flaky": {"command": "fake"}}}}
    )
    managers: list[MCPClientManager] = []
    barrier = threading.Barrier(8)

    def create() -> MCPClientManager:
        manager = MCPClientManager([MCPServerConfig("flaky", command="fake")])
        manager._open_session = transport.open
        managers.append(manager)
        return manager

    monkeypatch.setattr(provider, "_create_manager", create)

    def get() -> set[str]:
        barrier.wait(timeout=5)
        return _names(provider)

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = [pool.submit(get) for _ in range(8)]
            assert all(f.result(timeout=10) == {"mcp__flaky__ping"} for f in results)
        assert len(managers) == 1
        assert len(transport.opens) == 1
    finally:
        provider.close()


@pytest.mark.asyncio
async def test_startup_timeout_releases_the_partial_connection(
    transport: _Transport,
) -> None:
    manager = MCPClientManager(
        [MCPServerConfig("flaky", command="fake", startup_timeout_sec=0.05)],
        clock=lambda: transport.now,
    )

    async def blocked(state: Any, stack: AsyncExitStack) -> None:
        await transport.open(state, stack)
        await asyncio.Event().wait()

    manager._open_session = blocked
    assert not await asyncio.wait_for(manager.discover(), timeout=3)
    state = manager._states["flaky"]
    assert state.status == MCPServerStatus.FAILED
    assert state.session is state.stack is None
    assert state.error == "TimeoutError"
    assert state.retry_at == transport.now + 1
    assert transport.closes == [("flaky", True)]
    await manager.close()


@pytest.mark.asyncio
async def test_cancelled_startup_closes_partial_transport(
    transport: _Transport,
) -> None:
    manager = MCPClientManager([MCPServerConfig("flaky", command="fake")])
    entered = asyncio.Event()

    async def blocked(state: Any, stack: AsyncExitStack) -> None:
        await transport.open(state, stack)
        entered.set()
        await asyncio.Event().wait()

    manager._open_session = blocked
    task = asyncio.create_task(manager.discover())
    await asyncio.wait_for(entered.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = manager._states["flaky"]
    assert state.status == MCPServerStatus.DISCONNECTED
    assert state.session is state.stack is None
    assert transport.closes == [("flaky", True)]
    await manager.close()


def test_real_stdio_change_then_reconnect_keeps_other_session(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Exercise SDK notifications and closing the first of two live transports."""
    pytest.importorskip("mcp.server.fastmcp")
    script = tmp_path / "mutable.py"
    script.write_text(
        """from mcp.server.fastmcp import Context, FastMCP

server = FastMCP("mutable")

def added() -> str:
    return "new"

@server.tool()
async def change(ctx: Context) -> str:
    server.add_tool(added)
    await ctx.session.send_tool_list_changed()
    return "updated"

server.run(transport="stdio")
""",
        encoding="utf-8",
    )
    manager = MCPClientManager(
        [
            MCPServerConfig(name, command=sys.executable, args=[str(script)])
            for name in ("one", "two")
        ]
    )
    try:
        assert {s.public_name for s in manager.list_tools_sync()} == {
            "mcp__one__change",
            "mcp__two__change",
        }
        second = manager._states["two"].session
        manager.call_tool_sync("mcp__one__change", {})
        assert manager.status()["servers"]["one"]["list_changed"]
        assert "mcp__one__added" in {s.public_name for s in manager.list_tools_sync()}
        assert not manager.status()["servers"]["one"]["list_changed"]
        manager.reconnect_sync("one")
        assert manager._states["two"].session is second
        assert "mcp__one__added" not in {
            s.public_name for s in manager.list_tools_sync()
        }
        manager.call_tool_sync("mcp__two__change", {})
        assert "mcp__two__added" in {s.public_name for s in manager.list_tools_sync()}
    finally:
        manager.close_sync()
    assert "cleanup failed" not in caplog.text
