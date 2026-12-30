"""Replayed cards must never attach to a recycled process identifier."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("acp")
from test_acp_sessions import PersistentCore

from penguin.integrations.acp.children import Child
from penguin.integrations.acp.server import PenguinACPAgent
from penguin.tools.process_runtime import (
    ManagedProcess,
    ProcessOutputEvent,
    ProcessRuntime,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.asyncio


def _install(
    runtime: ProcessRuntime, owner: tuple[str, str], cwd: Path, output: str
) -> ManagedProcess:
    record = ManagedProcess(
        process_id="proc_repeated",
        command="fixture",
        cwd=str(cwd),
        owner=owner,
        process=SimpleNamespace(poll=lambda: None),
    )
    record.events.append(ProcessOutputEvent(1, "stdout", output))
    runtime._processes[record.process_id] = record
    return record


def _agent(path: Path, runtime: ProcessRuntime) -> tuple[PenguinACPAgent, Any]:
    core = PersistentCore(path / "sessions")
    core.tool_manager = SimpleNamespace(_process_runtime=runtime)
    agent = PenguinACPAgent(core, allowed_roots=(path,))
    conn = AsyncMock()
    agent.on_connect(conn)
    return agent, conn


@pytest.mark.parametrize("child", [True, False])
@pytest.mark.parametrize(
    "changed", ["none", "supervisor", "instance", "agent", "cwd", "legacy"]
)
async def test_replay_verifies_one_live_owned_record_without_reading_a_replacement(
    tmp_path: Path, changed: str, child: bool
) -> None:
    runtime = ProcessRuntime(log_dir=tmp_path)
    first, _ = _agent(tmp_path, runtime)
    root = (await first.new_session(str(tmp_path))).session_id
    sid = "child-1" if child else root
    agent_id = "worker" if child else "agent"
    if child:
        first._children.children[sid] = Child(
            parent=root, root=root, agent=agent_id, cwd=tmp_path, active=False
        )
    record = _install(runtime, (sid, agent_id), tmp_path, "live tail")
    initial = runtime.status(record.process_id)
    if changed == "legacy":
        initial.pop("process_supervisor_id")
        initial.pop("process_instance_id")
    await first._processes.update(
        {**initial, "agent_id": agent_id, "session_id": sid}, completed=False
    )
    assert first._processes.unresolved(root)
    first.close()
    if changed == "supervisor":
        runtime = ProcessRuntime(log_dir=tmp_path)
        runtime._processes[record.process_id] = record
    elif changed == "instance":
        record = _install(runtime, (sid, agent_id), tmp_path, "live tail")
    elif changed == "agent":
        record.owner = (sid, "another")
    elif changed == "cwd":
        record.cwd = str(tmp_path.parent)
    if changed != "none":
        record.events.append(ProcessOutputEvent(2, "stdout", "replacement output"))
    second, conn = _agent(tmp_path, runtime)
    try:
        await second.load_session(str(tmp_path), root)
        updates = [
            call.kwargs["update"]
            for call in conn.session_update.call_args_list
            if getattr(call.kwargs["update"], "tool_call_id", "").endswith(
                "process:" + record.process_id
            )
        ]
        final = updates[-1]
        assert "replacement output" not in str(updates)
        assert not record.cursors and not record.completion_observed
        if changed == "none":
            assert final.status == "in_progress"
            assert "live tail" in final.content[0].content.text
            assert second._processes.unresolved(root)
        else:
            assert final.status == "failed"
            assert "outcome unknown" in final.content[0].content.text
            assert not second._processes.unresolved(root)
    finally:
        second.close()


async def test_late_completion_cannot_settle_another_generation(tmp_path: Path) -> None:
    runtime = ProcessRuntime(log_dir=tmp_path)
    agent, conn = _agent(tmp_path, runtime)
    root = (await agent.new_session(str(tmp_path))).session_id
    child_id = "child-1"
    agent._children.children[child_id] = Child(
        parent=root, root=root, agent="worker", cwd=tmp_path, active=False
    )
    record = _install(runtime, (child_id, "worker"), tmp_path, "still running")
    started = {
        **runtime.status(record.process_id),
        "agent_id": "worker",
        "session_id": child_id,
    }
    try:
        await agent._processes.update(started, completed=False)
        await agent.close_session(root)
        count = conn.session_update.call_count
        for change in (
            {"process_instance_id": "a" * 32},
            {"process_supervisor_id": "b" * 32},
            {"agent_id": "another"},
        ):
            await agent._processes.update(started | change, completed=True)
            assert agent._processes.unresolved(root)
        await agent._processes.update(started, completed=True)
        assert not agent._processes.unresolved(root)
        assert count == conn.session_update.call_count
        await agent.delete_session(root)
        assert not agent._processes.states
    finally:
        agent.close()


async def test_mismatched_metadata_does_not_adopt_a_foreign_session(
    tmp_path: Path,
) -> None:
    agent, _ = _agent(tmp_path, ProcessRuntime(log_dir=tmp_path))
    root = (await agent.new_session(str(tmp_path))).session_id
    try:
        for key, value in (("id", "other"), ("session", "other"), ("root", "other")):
            agent._processes.restore(
                root,
                SimpleNamespace(
                    tool_call_id="process:p",
                    field_meta={
                        "penguin_process": {"id": "p", "session": root, key: value}
                    },
                ),
            )
        assert not agent._processes.states
        assert not agent._children.children
    finally:
        agent.close()
