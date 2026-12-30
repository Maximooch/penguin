"""Cancellable session setup and atomic replay on the ACP request transport."""

from __future__ import annotations

import asyncio
import json
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("acp")
from acp import RequestError
from acp.helpers import text_block
from acp.schema import ToolCallStart
from test_acp_isolation import setup
from test_acp_sessions import PersistentCore

from penguin.integrations.acp.server import PenguinACPAgent
from penguin.integrations.acp.stdio import ProtocolTransport
from penguin.integrations.mcp.manager import MCPClientManager

if TYPE_CHECKING:
    from pathlib import Path


class Wire:
    """Pump actual protocol frames and keep the original request ID types."""

    def __init__(self, agent: Any) -> None:
        self.reader = asyncio.StreamReader()
        self.frames: list[dict[str, Any]] = []
        self.block = False
        self.sent = asyncio.Event()
        self.release = asyncio.Event()
        self.transport = ProtocolTransport(self.reader, self)
        self.transport.register_setup(agent)
        agent._transport = self.transport
        self.transport.after_session_response = agent._send_commands

    def write(self, data: bytes) -> None:
        self.frames.append(json.loads(data))

    async def drain(self) -> None:
        self.sent.set()
        if self.block:
            await self.release.wait()

    def close(self) -> None:
        self.reader.feed_eof()

    async def send(
        self, method: str, params: dict[str, Any], rid: str | int | None = None
    ) -> None:
        frame = {"jsonrpc": "2.0", "method": method, "params": params}
        if rid is not None:
            frame["id"] = rid
        self.reader.feed_data((json.dumps(frame) + '\n{"method":"fixture"}\n').encode())
        assert (await self.transport.receive())["method"] == "fixture"

    async def cancel(self, rid: str | int) -> None:
        await self.send("$/cancel_request", {"requestId": rid})
        await asyncio.sleep(0)

    async def settle(self) -> None:
        async with asyncio.timeout(6):
            await asyncio.gather(*self.transport.tasks)
        assert not self.transport.pending


async def _create(tmp_path: Path) -> tuple[PenguinACPAgent, Wire]:
    core = PersistentCore(tmp_path / "store")
    core.tool_manager = SimpleNamespace(config={})
    agent = PenguinACPAgent(core, allowed_roots=(tmp_path,))
    agent.on_connect(AsyncMock())
    await agent.initialize(1)
    return agent, Wire(agent)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/new", "session/load", "session/resume"])
async def test_cancel_held_gate_preserves_other_requests(
    tmp_path: Path, method: str
) -> None:
    agent, wire = await _create(tmp_path)
    params = {"cwd": str(tmp_path), "mcpServers": []}
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        original = agent.sessions[sid]
        if method != "session/new":
            params["sessionId"] = sid
        async with agent._process_gate:
            await wire.send(method, params, "7")
            await wire.cancel(7)
            assert "7" in wire.transport.pending
            await wire.cancel("7")
            await wire.cancel("7")
            await wire.settle()
        assert len(wire.frames) == 1
        assert wire.frames[0]["error"]["code"] == -32800
        assert agent.sessions == {sid: original}
        assert list(agent.core.store.session_index) == [sid]
        await wire.cancel("7")
        await wire.send("session/resume", {**params, "sessionId": sid}, 8)
        await wire.settle()
        assert wire.frames[-1]["id"] == 8 and "result" in wire.frames[-1]
    finally:
        await wire.transport.close()
        agent.close()


@pytest.mark.asyncio
async def test_mcp_discovery_is_stopped_on_its_actor_and_joined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("mcp")
    agent, wire = await _create(tmp_path)
    entered, exited = Event(), Event()
    managers = []

    async def held(manager: MCPClientManager, state: Any) -> None:
        managers.append(manager)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            exited.set()

    monkeypatch.setattr(MCPClientManager, "_ensure_session", held)
    try:
        server = {"name": "held", "command": "fixture", "args": [], "env": []}
        await wire.send(
            "session/new", {"cwd": str(tmp_path), "mcpServers": [server]}, 9
        )
        assert await asyncio.to_thread(entered.wait, 5)
        await wire.cancel(9)
        await wire.settle()
        assert exited.is_set() and managers[0]._loop_thread is None
        assert wire.frames[0]["error"]["code"] == -32800
        assert not agent.sessions and not agent.core.store.session_index
        await wire.send("session/new", {"cwd": str(tmp_path), "mcpServers": []}, 10)
        await wire.settle()
        assert wire.frames[-1]["result"]["sessionId"] in agent.sessions
    finally:
        await wire.transport.close()
        agent.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("previously_open", [True, False])
async def test_replay_cancel_does_not_install_roots_or_close_prior_provider(
    tmp_path: Path, previously_open: bool
) -> None:
    agent, wire = await _create(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    arriving, previous = SimpleNamespace(close=Mock()), SimpleNamespace(close=Mock())
    try:
        sid = (await agent.new_session(str(project))).session_id
        agent._registry.record(
            sid,
            ToolCallStart(
                session_update="tool_call",
                tool_call_id="call-1",
                title="Read",
                status="in_progress",
            ),
        )
        agent._registry.checkpoint(sid)
        old = agent.sessions[sid]
        if previously_open:
            old.mcp_provider = previous
            agent._grants.volatile[sid] = [{"prior": True}]
        else:
            await agent.close_session(sid)
        before = agent._registry._records(agent._registry.get(sid))
        entered = asyncio.Event()

        async def wait_for_cancel(**kwargs: Any) -> None:
            entered.set()
            await asyncio.Event().wait()

        agent._new_mcp_provider = AsyncMock(return_value=arriving)
        agent._connection.session_update.side_effect = wait_for_cancel
        await wire.send(
            "session/load",
            {
                "sessionId": sid,
                "cwd": str(project),
                "mcpServers": [],
                "additionalDirectories": [str(sibling)],
            },
            2,
        )
        await asyncio.wait_for(entered.wait(), 3)
        with pytest.raises(RequestError):
            await agent.prompt(sid, [text_block("must not run")])
        with pytest.raises(RequestError):
            await agent.close_session(sid)
        await wire.cancel(2)
        await wire.settle()
        assert wire.frames[0]["error"]["code"] == -32800
        arriving.close.assert_called_once_with()
        previous.close.assert_not_called()
        if previously_open:
            assert agent.sessions[sid] is old and not old.busy
            assert agent._grants.volatile[sid] == [{"prior": True}]
        else:
            assert sid not in agent.sessions
        saved = agent._registry.get(sid)
        assert saved.metadata["acp_additional_directories"] == []
        assert agent._registry._records(saved) == before
        assert sid not in agent._children.replay_known
    finally:
        await wire.transport.close()
        agent.close()


@pytest.mark.asyncio
async def test_cancellation_after_commit_does_not_drop_a_successful_response(
    tmp_path: Path,
) -> None:
    agent, wire = await _create(tmp_path)
    try:
        wire.block = True
        await wire.send("session/new", {"cwd": str(tmp_path), "mcpServers": []}, 3)
        await asyncio.wait_for(wire.sent.wait(), 2)
        await wire.cancel(3)
        wire.release.set()
        await wire.settle()
        assert len(wire.frames) == 1
        assert wire.frames[0]["result"]["sessionId"] in agent.sessions
        agent._connection.session_update.assert_awaited_once()
    finally:
        wire.release.set()
        await wire.transport.close()
        agent.close()


@pytest.mark.asyncio
async def test_cancelling_an_isolated_root_allocation_disposes_the_finished_runtime(
    tmp_path: Path,
) -> None:
    router, _, created = await setup(tmp_path)
    wire = Wire(router)
    original = router.factory
    entered, release = asyncio.Event(), asyncio.Event()

    async def allocate() -> Any:
        runtime = await original()
        entered.set()
        await release.wait()
        return runtime

    router.factory = allocate
    try:
        await wire.send("session/new", {"cwd": str(tmp_path), "mcpServers": []}, 1)
        await asyncio.wait_for(entered.wait(), 5)
        await wire.cancel(1)
        release.set()
        await wire.settle()
        assert wire.frames[0]["error"]["code"] == -32800
        assert not router.roots and created[-1].agent._closed
        assert not router.catalog.agent._closed
    finally:
        release.set()
        await wire.transport.close()
        await router.aclose()


@pytest.mark.asyncio
async def test_cancelled_new_session_callback_restores_native_selection(
    tmp_path: Path,
) -> None:
    agent, wire = await _create(tmp_path)
    prior = (await agent.new_session(str(tmp_path))).session_id
    selected = agent.core.store.current_session
    agent._transport = None
    entered = asyncio.Event()
    pending = SimpleNamespace(close=Mock())

    async def hold(**kwargs: Any) -> None:
        entered.set()
        await asyncio.Event().wait()

    agent._new_mcp_provider = AsyncMock(return_value=pending)
    agent._connection.session_update.side_effect = hold
    try:
        creating = asyncio.create_task(agent.new_session(str(tmp_path)))
        await asyncio.wait_for(entered.wait(), 3)
        creating.cancel()
        with pytest.raises(asyncio.CancelledError):
            await creating
        assert list(agent.sessions) == [prior]
        assert list(agent.core.store.session_index) == [prior]
        assert agent.core.store.current_session is selected
        pending.close.assert_called_once()
        assets = agent.core.store.base_path / "acp-assets"
        assert [path.name for path in assets.iterdir()] == [prior]
    finally:
        await wire.transport.close()
        agent.close()


@pytest.mark.asyncio
async def test_failure_saving_replayed_roots_rolls_back_terminal_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, wire = await _create(tmp_path)
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        prior = agent.sessions[sid]
        agent._registry.record(
            sid,
            ToolCallStart(
                session_update="tool_call",
                tool_call_id="unfinished",
                title="Read",
                status="in_progress",
            ),
        )
        saved = agent._registry.get(sid)
        before = agent._registry._records(saved)
        other = tmp_path / "extra"
        other.mkdir()
        monkeypatch.setattr(agent._registry, "save", Mock(side_effect=OSError))
        await wire.send(
            "session/load",
            {
                "sessionId": sid,
                "cwd": str(tmp_path),
                "mcpServers": [],
                "additionalDirectories": [str(other)],
            },
            7,
        )
        await wire.settle()
        assert "error" in wire.frames[0]
        assert agent.sessions[sid] is prior and not prior.busy
        assert agent._registry._records(saved) == before
        assert saved.metadata["acp_additional_directories"] == []
    finally:
        await wire.transport.close()
        agent.close()
