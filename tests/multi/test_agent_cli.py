"""Public agent CLI against durable records and a separate live owner."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import pytest

from penguin.cli.entrypoint import main
from penguin.multi.administration import AgentAdministration
from penguin.multi.control_monitor import AgentControlMonitor
from penguin.multi.controller import shutdown_agent_trees
from penguin.multi.spawn import AgentAdmissionService


@pytest.fixture
def cli(tmp_path, capsys):
    """Route actual CLI arguments and require parseable, unwrapped JSON."""

    def run(*args: str, succeeds: bool = True):
        capsys.readouterr()
        code = main(["agent", *args, "--workspace", str(tmp_path), "--json"])
        out = capsys.readouterr()
        if not succeeds:
            assert code != 0
            return out.err
        assert code == 0, out.err
        return json.loads(out.out)

    return run


def test_empty_workspace_is_observable_without_provider_or_setup(cli, tmp_path):
    assert cli("list") == []
    assert cli("tasks") == {"tasks": [], "stats": {}}
    assert cli("tree") == {"roots": {}}
    assert "Unknown child" in cli("pause", "absent", succeeds=False)
    assert not (tmp_path / "agent-runtime.sqlite3").exists()


@pytest.mark.asyncio
async def test_cli_reads_durable_roster_tree_and_history_without_reopening(core, cli):
    core.run_agent_prompt_in_session.return_value = {
        "assistant_response": "private result from provider"
    }
    service = AgentAdmissionService(core)
    one = await service.spawn({"id": "child", "initial_prompt": "private assignment"})
    await service.spawn({"id": "nested", "parent": "child", "share_session": True})
    await shutdown_agent_trees(core)
    assert [row["id"] for row in cli("list")] == ["default", "child", "nested"]
    tree = cli("tree", "--root-session", "parent-chat")
    assert tree["hierarchy"] == {"default": ["child"], "child": ["nested"]}
    assert tree["context_sharing"]["nested"]["share_session"]
    history = cli("tasks", "--agent", "child")
    assert history["stats"] == {"completed": 1}
    assert history["tasks"][0]["task_id"] == one.task.task_id
    assert "private" not in json.dumps(history)
    assert cli("status", "child")[0]["state"] == "completed"
    assert cli("cancel", one.task.task_id)["status"] == "already_settled"
    assert "children" in cli("delete", "child", succeeds=False)
    assert cli("delete", "nested")["status"] == "deleted"
    assert cli("delete", "child")["status"] == "deleted"
    assert cli("list") == []
    assert cli("tasks") == history
    core.run_agent_prompt_in_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_owner_consumes_cancellation_once_and_retires_cli_deleted_child(
    core, cli, monkeypatch
):
    monkeypatch.setattr(AgentControlMonitor, "interval", 0.04)
    service = AgentAdmissionService(core)
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    released = asyncio.Event()

    async def work(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    unregister = core.engine.unregister_agent

    def release(agent):
        unregister(agent)
        released.set()

    core.engine.unregister_agent = release
    core.run_agent_prompt_in_session.side_effect = work
    receipt = await service.spawn(
        {"id": "child", "initial_prompt": "running", "background": True}
    )
    await asyncio.wait_for(entered.wait(), 2)
    assert cli("pause", "child")["status"] == "paused"
    assert core.is_agent_paused("child")
    assert cli("tasks")["tasks"][0]["state"] == "running"
    assert "active tasks" in cli("delete", "child", succeeds=False)
    assert cli("resume", "child")["status"] == "resumed"
    assert not core.is_agent_paused("child")
    assert cli("cancel", receipt.task.task_id)["status"] == "cancel_requested"
    assert cli("cancel", receipt.task.task_id)["status"] == "cancel_requested"
    await asyncio.wait_for(cancelled.wait(), 2)
    await service.tree.executor.wait_for_records([receipt.task], timeout=2)
    assert cli("tasks")["tasks"][0]["state"] == "cancelled"
    assert cli("cancel", receipt.task.task_id)["status"] == "already_settled"
    assert service.tree.store.controls("parent-chat")[1] == set()
    assert cli("delete", "child")["status"] == "deleted"
    await asyncio.wait_for(released.wait(), 2)
    assert not service.tree.runtimes
    assert not core.tool_manager.agent_policies.get("child")
    assert "child" not in core.conversation_manager.agent_sessions
    await shutdown_agent_trees(core)


@pytest.mark.asyncio
async def test_root_selection_and_generation_prevent_ambiguous_mutations(core, cli):
    service = AgentAdmissionService(core)
    child = await service.spawn({"id": "child"})
    other = replace(
        child.spec, root_session_id="other-root", runtime_id="other-runtime"
    )
    service.tree.store.add(other)
    assert "Specify --root-session" in cli("pause", "child", succeeds=False)
    assert cli("pause", "child", "--root-session", "other-root")["status"] == "paused"
    assert not core.is_agent_paused("child")
    assert set(cli("tree")["roots"]) == {"parent-chat", "other-root"}
    assert cli("delete", "child", "--root-session", "other-root")["status"] == "deleted"
    assert service.tree.store.runtimes() == [child.spec]


@pytest.mark.asyncio
async def test_reconciliation_does_not_detach_new_admissions(
    core, tmp_path, monkeypatch
):
    service = AgentAdmissionService(core)
    initial = await service.spawn({"id": "first"})
    tree = service.tree
    admin = AgentAdministration(tmp_path)
    admin.update("delete", "first")
    from threading import Event

    started = asyncio.Event()
    unblock = Event()
    loop = asyncio.get_running_loop()
    read = tree.store.controls

    def paused_read(root):
        result = read(root)
        loop.call_soon_threadsafe(started.set)
        assert unblock.wait(3)
        return result

    monkeypatch.setattr(tree.store, "controls", paused_read)
    monitor = asyncio.create_task(tree.control_monitor.apply())
    try:
        await asyncio.wait_for(started.wait(), 2)
        second = await service.spawn({"id": "second"})
    finally:
        unblock.set()
    await monitor
    assert initial.spec.agent_id not in tree.runtimes
    assert tree.runtimes == {"second": second.spec}
    await shutdown_agent_trees(core)
