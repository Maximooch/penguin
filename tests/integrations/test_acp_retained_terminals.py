"""Opt-in client handles, lifecycle and negative ownership contracts."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("acp")
from acp import RequestError
from acp.helpers import text_block
from test_acp_client_terminals import setup

from penguin.integrations.acp.client_terminals import ClientTerminals

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.asyncio


class Harness:
    """Issue calls through real permission checks and the ACP request scope."""

    def __init__(self, core: Any, agent: Any, conn: Any, sid: str) -> None:
        self.core, self.agent, self.conn, self.sid = core, agent, conn, sid
        self.done = asyncio.Event()
        self.waiting = asyncio.Event()
        self.conn.wait_for_terminal_exit.side_effect = self._wait

    async def _wait(self, **kwargs: Any) -> Any:
        self.waiting.set()
        await self.done.wait()
        return SimpleNamespace(exit_code=0, signal=None)

    async def call(
        self, name: str, *, request_id: str | None = None, **values: Any
    ) -> dict[str, Any]:
        replies = []

        async def process(*args: Any, **kwargs: Any) -> dict[str, str]:
            context = {"tool_call_id": request_id} if request_id else None
            result = await self.core.tool_manager.execute_tool_async(
                name, values, context
            )
            replies.append(json.loads(result) if isinstance(result, str) else result)
            return {"assistant_response": "done"}

        self.core.process = process
        outcome = await self.agent.prompt(self.sid, [text_block("execute")])
        if outcome.stop_reason == "cancelled":
            return {"cancelled": True}
        assert len(replies) == 1
        return replies[0]

    def client(self) -> ClientTerminals:
        return ClientTerminals(self.agent, self.sid, "sh", managed=True)


@pytest.fixture
async def host(tmp_path: Path) -> AsyncIterator[Harness]:
    h = Harness(*(await setup(tmp_path)))
    await h.agent.set_config_option(h.sid, "client_terminal", "managed")
    try:
        yield h
    finally:
        await h.agent.aclose()


@pytest.mark.parametrize("tool", ["execute_command", "process_start"])
async def test_managed_handle_survives_turn_and_polls_bounded_tail(
    host: Harness, tool: str
) -> None:
    started = await host.call(tool, command="build", yield_time_ms=0)
    assert started["process_status"] == "running"
    handle = started["process_id"]
    assert handle.startswith("client_") and handle != "terminal-1"
    await host.agent._processes.on_event(
        "action_result", {"session_id": host.sid, "result": started}
    )
    assert not host.agent._processes.unresolved(host.sid)
    for _ in range(2):
        polled = await host.call(
            "process_poll", process_id=handle, wait_ms=0, max_chars=6
        )
        assert polled["output"] == "client" and polled["truncated"]
        assert polled["execution_host"] == "client"
    status = await host.call("process_status", process_id=handle)
    assert "output" not in status
    host.done.set()
    ended = await host.call(
        "process_poll", process_id=handle, wait_ms=1000, max_chars=3
    )
    assert ended["process_status"] == "exited" and ended["returncode"] == 0
    assert ended["output"] == "ent" and ended["truncated"]
    again = await host.call("process_poll", process_id=handle, max_chars=0)
    assert again["output"] == "" and again["truncated"]
    host.conn.release_terminal.assert_awaited_once()
    host.conn.kill_terminal.assert_not_called()
    assert host.core.tool_manager._process_runtime is None


async def test_tool_replay_returns_same_handle_and_rejects_different_command(
    host: Harness,
) -> None:
    first = await host.call("process_start", command="build", request_id="request-1")
    replay = await host.call("process_start", command="build", request_id="request-1")
    assert replay["process_id"] == first["process_id"]
    conflict = await host.call("process_start", command="test", request_id="request-1")
    assert conflict["error"] == "client_terminal_request_conflict"
    host.conn.create_terminal.assert_awaited_once()


async def test_root_agent_connection_and_reopened_session_cannot_adopt_handle(
    host: Harness, tmp_path: Path
) -> None:
    handle = (await host.call("process_start", command="build"))["process_id"]
    args = {"process_id": handle}
    client = host.client()
    for sid, agent_id in (("foreign-root", "agent"), (host.sid, "another-agent")):
        value = await client.execute(
            "process_stop", args, {"session_id": sid, "agent_id": agent_id}
        )
        assert json.loads(value)["error"] == "unknown_process_id"
    host.conn.kill_terminal.assert_not_called()
    with pytest.raises(RequestError):
        await host.agent.set_config_option(host.sid, "file_access", "local")
    with pytest.raises(RequestError):
        await host.agent.delete_session(host.sid)
    with pytest.raises(RequestError):
        await host.agent.resume_session(str(tmp_path), host.sid)
    await host.agent.close_session(host.sid)
    host.conn.kill_terminal.assert_awaited_once()
    host.conn.release_terminal.assert_awaited_once()
    resumed = await host.agent.resume_session(str(tmp_path), host.sid)
    selected = next(o for o in resumed.config_options if o.id == "client_terminal")
    assert selected.current_value == "managed"
    assert (await host.call("process_status", **args))["error"] == "unknown_process_id"
    assert (
        json.loads(await client.execute("process_status", args, {}))["error"]
        == "client_session_closed"
    )


async def test_reconnect_does_not_send_old_handles_to_new_host(host: Harness) -> None:
    client = host.client()
    handle = (await host.call("process_start", command="build"))["process_id"]
    replacement = AsyncMock()
    host.agent.on_connect(replacement)
    stale = await client.execute(
        "process_stop", {"process_id": handle}, {"session_id": host.sid}
    )
    assert json.loads(stale)["error"] == "client_session_closed"
    assert (await host.call("process_status", process_id=handle))[
        "error"
    ] == "unknown_process_id"
    await host.agent.aclose()
    host.conn.kill_terminal.assert_awaited_once()
    host.conn.release_terminal.assert_awaited_once()
    replacement.kill_terminal.assert_not_called()
    replacement.release_terminal.assert_not_called()


async def test_bounded_admission_and_kill_only_without_false_exit(
    host: Harness,
) -> None:
    host.conn.create_terminal.side_effect = [
        SimpleNamespace(terminal_id=str(i)) for i in range(5)
    ]
    identifiers = [
        (await host.call("process_start", command="build"))["process_id"]
        for _ in range(4)
    ]
    assert (await host.call("process_start", command="build"))[
        "error"
    ] == "client_terminal_capacity"
    handle = identifiers[0]
    rejected = await host.call("process_stop", process_id=handle, mode="terminate")
    assert rejected["error"] == "client_terminal_supports_kill_only"
    for _ in range(2):
        stopped = await host.call("process_stop", process_id=handle)
        assert stopped["process_status"] == "unknown"
        assert stopped["error"] == "client_terminal_stopped"
    host.conn.kill_terminal.assert_awaited_once()
    host.conn.release_terminal.assert_awaited_once()
    assert "process_id" in await host.call("process_start", command="build")
    await host.agent.aclose()
    assert (
        host.conn.kill_terminal.await_count
        == host.conn.release_terminal.await_count
        == 5
    )


async def test_no_stdin_or_cursor_contract_and_no_local_fallback(host: Harness) -> None:
    assert host.client().schema({"name": "process_write_stdin"}) is None
    for field in ({"stdin": True}, {"yield_time_ms": -1}, {"timeout_seconds": 610}):
        invalid = await host.call("execute_command", command="build", **field)
        assert "error" in invalid
    host.conn.create_terminal.assert_not_called()
    handle = (await host.call("process_start", command="build"))["process_id"]
    for field in ({"since_sequence": 0}, {"max_chars": 65537}, {"wait_ms": True}):
        invalid = await host.call("process_poll", process_id=handle, **field)
        assert invalid["error"] == "invalid_client_terminal_poll"
    rejected = await host.call("process_write_stdin", process_id=handle, text="bad")
    assert "error" in rejected
    assert host.core.tool_manager._process_runtime is None


async def test_timeout_cleanup_failures_are_explicit_and_terminal(
    host: Harness,
) -> None:
    host.conn.kill_terminal.side_effect = OSError("disconnected")
    host.conn.release_terminal.side_effect = OSError("disconnected")
    result = await host.call("execute_command", command="build", timeout_seconds=0.01)
    assert result["process_status"] == "unknown"
    assert result["error"] == "client_terminal_timeout"
    assert result["cleanup_errors"] == ["kill_failed", "release_failed"]
    assert not host.agent._terminals.active(host.sid)


async def test_empty_terminal_id_never_targets_kill_or_release(host: Harness) -> None:
    host.conn.create_terminal.return_value = SimpleNamespace(terminal_id="")
    result = await host.call("process_start", command="build")
    assert result["error"] == "client_terminal_failed"
    assert result["cleanup_errors"] == ["terminal_creation_outcome_unknown"]
    host.conn.kill_terminal.assert_not_called()
    host.conn.release_terminal.assert_not_called()


@pytest.mark.parametrize("phase", ["create", "yield"])
async def test_prompt_cancel_before_handoff_drains_late_creation(
    host: Harness, phase: str
) -> None:
    created = asyncio.Event()
    release = asyncio.Event()

    async def late(**kwargs: Any) -> Any:
        created.set()
        await release.wait()
        return SimpleNamespace(terminal_id="late")

    if phase == "create":
        host.conn.create_terminal.side_effect = late
    task = asyncio.create_task(
        host.call("execute_command", command="build", yield_time_ms=60000)
    )
    await asyncio.wait_for((created if phase == "create" else host.waiting).wait(), 2)
    await host.agent.cancel(host.sid)
    release.set()
    assert await asyncio.wait_for(task, 3) == {"cancelled": True}
    host.conn.kill_terminal.assert_awaited_once()
    host.conn.release_terminal.assert_awaited_once()
    assert not host.agent._terminals.active(host.sid)


async def test_failed_control_persistence_keeps_prior_backend(
    host: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = host.agent._registry
    saved = registry.get(host.sid)
    before = saved.metadata.copy()
    monkeypatch.setattr(registry, "get", lambda _: saved)

    def fail(_: Any) -> None:
        raise OSError("write failed")

    monkeypatch.setattr(registry, "save", fail)
    with pytest.raises(OSError):
        await host.agent.set_config_option(host.sid, "client_terminal", "disabled")
    assert host.agent.sessions[host.sid].managed_terminal
    assert saved.metadata == before
