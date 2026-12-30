"""Lifecycle state, ownership, dispatch and bounded subprocess shutdown."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi import HTTPException

from penguin.multi.control import control_agent
from penguin.multi.controller import agent_tree_for, shutdown_agent_trees
from penguin.multi.outcomes import AgentState
from penguin.multi.policy import AGENT_CONTROL_TOOLS
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.utils.parser import ActionExecutor, ActionType, CodeActAction
from penguin.web.routes import AgentControlRequest, control_child_agent, delete_agent
from tests.tools.process_commands import WAIT_FOR_INPUT


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
async def test_pause_closes_admission_only_and_resume_never_replays(core, shared):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await release.wait()
        return {"assistant_response": "finished"}

    core.run_agent_prompt_in_session.side_effect = slow
    receipt = await AgentAdmissionService(core).spawn(
        {
            "id": "child",
            "initial_prompt": "task",
            "share_session": shared,
            "background": True,
        }
    )
    await asyncio.wait_for(started.wait(), 2)
    tree = agent_tree_for(core)
    task = receipt.task
    core.set_agent_paused("child", True)
    assert core.is_agent_paused("child")
    assert not core.is_agent_paused("default")
    assert tree.store.paused(receipt.spec.runtime_id)
    assert task.state == AgentState.RUNNING
    assert tree.executor.get_status("child")["paused"]
    release.set()
    await tree.executor.wait_for("child")
    assert task.state == AgentState.COMPLETED
    with pytest.raises(ValueError, match="paused"):
        await tree.executor.submit("child", "not allowed")
    result = await control_agent(core, "resume_sub_agent", {"id": "child"})
    assert not result["paused"]
    assert not tree.store.paused(receipt.spec.runtime_id)
    core.run_agent_prompt_in_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_resume_and_explicit_restart_keep_separate_attempts(core):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await release.wait()
        return {"assistant_response": "done"}

    core.run_agent_prompt_in_session.side_effect = slow
    receipt = await AgentAdmissionService(core).spawn(
        {
            "id": "child",
            "initial_prompt": "exact assignment",
            "background": True,
            "execution_timeout": 60,
        }
    )
    await asyncio.wait_for(started.wait(), 2)
    tree = agent_tree_for(core)
    original = receipt.task
    first = {"task_id": original.task_id}
    with pytest.raises(ValueError, match="finish"):
        await control_agent(core, "restart_agent_task", first)
    with pytest.raises(ValueError, match="active task"):
        await control_agent(core, "delete_sub_agent", {"id": "child"})
    cancelled = await control_agent(core, "cancel_agent_task", first)
    assert cancelled["cancelled"] and cancelled["state"] == "cancelled"
    assert not tree.executor.is_paused("child")
    core.set_agent_paused("child", True)
    with pytest.raises(ValueError, match="paused"):
        await control_agent(core, "restart_agent_task", first)
    core.set_agent_paused("child", False)
    assert tree.executor.latest("child") is original
    new = await control_agent(core, "restart_agent_task", first)
    assert new["restarts_task_id"] == original.task_id
    assert new["task_id"] != original.task_id
    assert not (await control_agent(core, "cancel_agent_task", first))["cancelled"]
    release.set()
    await tree.executor.wait_for("child")
    attempts = tree.store.tasks("parent-chat")
    assert [item.state for item in attempts] == ["cancelled", "completed"]
    assert attempts[1].restarts_task_id == attempts[0].task_id
    assert attempts[1].execution_timeout == 60
    assert {
        call.args[1] for call in core.run_agent_prompt_in_session.await_args_list
    } == {"exact assignment"}


@pytest.mark.asyncio
async def test_cancel_wins_when_provider_swallows_signal_during_cleanup(core):
    started = asyncio.Event()

    async def swallow(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return {"assistant_response": "partial text"}

    core.run_agent_prompt_in_session.side_effect = swallow
    receipt = await AgentAdmissionService(core).spawn(
        {"id": "child", "initial_prompt": "prompt", "background": True}
    )
    await asyncio.wait_for(started.wait(), 2)
    result = await control_agent(
        core, "cancel_agent_task", {"task_id": receipt.task.task_id}
    )
    assert result["state"] == "cancelled"
    assert receipt.task.raw_result is None


@pytest.mark.asyncio
async def test_retire_leaf_releases_policy_and_preserves_attempts(core):
    service = AgentAdmissionService(core)
    parent = await service.spawn({"id": "parent", "initial_prompt": "write note"})
    child = await service.spawn({"id": "child", "parent": "parent"})
    with pytest.raises(ValueError, match="child agents first"):
        await control_agent(core, "delete_sub_agent", {"id": "parent"})
    assert await delete_agent("child", core) == {"removed": True}
    result = await control_agent(core, "delete_sub_agent", {"id": "parent"})
    assert result["deleted"] and result["history_preserved"]
    tree = service.tree
    assert tree.store.runtimes() == []
    assert [p.task_id for p in tree.store.tasks()] == [parent.task.task_id]
    assert tree.executor.task_by_id(parent.task.task_id).state == AgentState.COMPLETED
    assert tree.runtimes == {}
    assert not tree.retiring
    for name in ("parent", "child"):
        assert name not in core.conversation_manager.agent_sessions
        assert name not in core.engine.agents
        assert name not in core._agent_api_clients
        assert core.tool_manager.agent_policies.get(name) is None
    replacement = await service.spawn({"id": "parent"})
    assert replacement.spec.runtime_id != parent.spec.runtime_id
    with pytest.raises(ValueError, match="no longer matches"):
        await control_agent(
            core, "restart_agent_task", {"task_id": parent.task.task_id}
        )
    with pytest.raises(ValueError, match="no longer matches"):
        await control_agent(
            core,
            "delete_sub_agent",
            {"id": "parent", "runtime_id": child.spec.runtime_id},
        )
    assert tree.runtimes["parent"] is replacement.spec


@pytest.mark.asyncio
async def test_control_rejects_cross_root_sibling_ancestor_and_forged_metadata(core):
    service = AgentAdmissionService(core)
    await service.spawn({"id": "one"})
    await service.spawn({"id": "two"})
    await service.spawn({"id": "nested", "parent": "one"})
    with execution_context_scope(
        ExecutionContext(session_id="other", agent_id="default")
    ):
        with pytest.raises(ValueError, match="Unknown child"):
            await control_agent(core, "pause_sub_agent", {"id": "one"})
        with pytest.raises(ValueError, match="Unknown child"):
            core.set_agent_paused("one", True)
    with execution_context_scope(
        ExecutionContext(session_id="parent-chat", agent_id="one")
    ):
        with pytest.raises(ValueError, match="Only a parent"):
            await control_agent(core, "pause_sub_agent", {"id": "two"})
        with pytest.raises(ValueError, match="Unknown agent control option"):
            await control_agent(
                core, "pause_sub_agent", {"id": "two", "parent": "default"}
            )
        assert (await control_agent(core, "pause_sub_agent", {"id": "nested"}))[
            "paused"
        ]
    with execution_context_scope(
        ExecutionContext(session_id="parent-chat", agent_id="nested")
    ):
        with pytest.raises(ValueError, match="Only a parent"):
            await control_agent(core, "pause_sub_agent", {"id": "one"})
    assert not core.is_agent_paused("one")
    assert not core.is_agent_paused("two")


@pytest.mark.asyncio
async def test_tool_xml_and_http_share_lifecycle_and_scope(core):
    receipt = await AgentAdmissionService(core).spawn(
        {"id": "child", "initial_prompt": "check"}
    )
    manager = core.tool_manager
    schemas = {schema["name"]: schema for schema in manager.get_tools()}
    for name, (selector, _) in AGENT_CONTROL_TOOLS.items():
        assert schemas[name]["input_schema"]["required"] == [selector]
    paused = await manager.execute_tool_async("pause_sub_agent", {"id": "child"})
    assert json.loads(paused)["paused"] is True
    parser = ActionExecutor(manager, core.project_manager)
    resumed = await parser.execute_action(
        CodeActAction(ActionType.RESUME_SUB_AGENT, '{"id": "child"}')
    )
    assert json.loads(resumed)["paused"] is False
    request = AgentControlRequest(action="restart", task_id=receipt.task.task_id)
    with pytest.raises(HTTPException) as mismatch:
        await control_child_agent("different", request, core)
    assert mismatch.value.status_code == 409
    restart = await control_child_agent("child", request, core)
    assert restart["restarts_task_id"] == receipt.task.task_id
    await agent_tree_for(core).executor.wait_for("child")
    stopped = await manager.execute_tool_async("stop_sub_agent", {"id": "child"})
    assert json.loads(stopped)["deprecated"] is True
    assert core.is_agent_paused("child")


@pytest.mark.asyncio
async def test_detached_child_cannot_launch_parent_shell(core):
    service = AgentAdmissionService(core)
    receipt = await service.spawn({"id": "isolated", "share_session": False})
    tools = core.tool_manager.process_tools
    owner = {"agent_id": "isolated", "session_id": receipt.spec.session_id}
    try:
        result = tools.execute("process_start", {"command": "denied"}, owner)
        assert result["status"] == "error"
        assert "isolated agents" in result["error"]
        assert not tools.runtime.list_processes()
    finally:
        await shutdown_agent_trees(core)


@pytest.mark.asyncio
async def test_process_cleanup_is_attempt_scoped_and_shutdown_releases_other_owners(
    core,
):
    service = AgentAdmissionService(core)
    receipt = await service.spawn({"id": "child", "share_session": True})
    spec = receipt.spec
    tools = core.tool_manager.process_tools
    owner = {"agent_id": "child", "session_id": spec.session_id}
    args = {"command": WAIT_FOR_INPUT, "stdin": True}
    earlier = tools.execute("process_start", args, owner)["process_id"]
    started = asyncio.Event()
    handles = []

    async def work(*args_, **kwargs):
        launched = await asyncio.to_thread(tools.execute, "process_start", args, owner)
        handles.append(launched["process_id"])
        started.set()
        await asyncio.Event().wait()

    core.run_agent_prompt_in_session.side_effect = work
    try:
        task = await service.tree.executor.submit("child", "launch and wait")
        await asyncio.wait_for(started.wait(), 10)
        assert set(tools.runtime.list_processes(agent_task_id=task.task_id)) == set(
            handles
        )
        await control_agent(core, "cancel_agent_task", {"task_id": task.task_id})
        assert tools.runtime.list_processes()[earlier] == "running"
        assert tools.runtime.list_processes()[handles[0]] == "exited"
        await asyncio.gather(shutdown_agent_trees(core), shutdown_agent_trees(core))
        assert tools.runtime.list_processes()[earlier] == "exited"
        assert service.tree.store.runtimes() == [spec]
        assert service.tree.runtimes == {}
        assert core.tool_manager.agent_policies.get("child") is None
    finally:
        tools.close()
