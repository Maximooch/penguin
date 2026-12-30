"""Recovery contracts across independent cores using the real session store."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from penguin.multi.control import control_agent
from penguin.multi.controller import (
    agent_tree_for,
    agent_trees_for,
    shutdown_agent_trees,
)
from penguin.multi.executor import get_executor
from penguin.multi.observation import agent_status
from penguin.multi.records import AgentTaskRecord
from penguin.multi.spawn import AgentAdmissionService
from penguin.multi.store import AgentStore
from penguin.system.session_manager import SessionManager


@pytest.mark.asyncio
async def test_restart_restores_hierarchy_and_original_attempt_without_replay(
    core, core_factory, tmp_path
):
    request = {
        "id": "child",
        "initial_prompt": "original",
        "request_id": "admission-key",
        "shared_context_window_max_tokens": 800,
    }
    service = AgentAdmissionService(core)
    initial = await service.spawn(request)
    child = core.conversation_manager.agent_sessions["child"]
    child.add_message("user", "original transcript")
    assert child.save()
    saved_messages = [message.content for message in child.session.messages]
    nested = await service.spawn(
        {
            "id": "nested",
            "parent": "child",
            "initial_prompt": "audit",
            "default_tools": ["read_file"],
        }
    )
    second = await service.tree.executor.submit("child", "follow-up")
    await service.tree.executor.wait_for("child")
    core.set_agent_paused("child")
    await shutdown_agent_trees(core)

    fresh = core_factory()
    fresh.model_config.model = "different-parent-model"
    fresh.model_config.max_output_tokens = 999
    executor = get_executor(fresh, create=False)
    restored = executor.owner
    assert set(restored.runtimes) == {"child", "nested"}
    assert restored.runtimes["child"] == initial.spec
    assert restored.runtimes["nested"] == nested.spec
    assert restored.runtimes["nested"].parent_session_id == initial.spec.session_id
    assert executor.latest("child").task_id == second.task_id
    assert (
        agent_status(
            executor, {"task_id": initial.task.task_id, "include_result": True}
        )["agent"]["result"]
        == "ok"
    )
    assert executor.latest("child").task is None
    assert not restored.active
    assert fresh.is_agent_paused("child")
    assert fresh._agent_model_overrides["child"].model == "fake"
    assert fresh._agent_model_overrides["child"].max_output_tokens != 999
    assert fresh._agent_model_overrides["nested"].model == "fake"
    manager = fresh.conversation_manager
    assert manager.sub_agent_parent == {"child": "default", "nested": "child"}
    assert manager.agent_sessions["child"].session.id == initial.spec.session_id
    assert [
        msg.content for msg in manager.agent_sessions["child"].session.messages
    ] == saved_messages
    assert manager.agent_context_windows["child"].max_context_window_tokens == 800
    assert len(manager.agent_session_managers["child"].session_index) == 1
    same = await AgentAdmissionService(fresh).spawn(request)
    assert same.replayed and same.task.task_id == initial.task.task_id
    fresh.run_agent_prompt_in_session.assert_not_called()
    fresh.publish_sub_agent_session_created.assert_not_called()
    with restored.store.transaction() as db:
        db.execute(
            "UPDATE agent_tasks SET prompt='modified' WHERE task=?", (second.task_id,)
        )
    with pytest.raises(ValueError, match="original prompt"):
        await control_agent(fresh, "restart_agent_task", {"task_id": second.task_id})
    await control_agent(fresh, "resume_sub_agent", {"id": "child"})
    fresh.run_agent_prompt_in_session.assert_not_called()
    retry = await control_agent(
        fresh, "restart_agent_task", {"task_id": initial.task.task_id}
    )
    await executor.wait_for("child")
    assert retry["task_id"] not in {initial.task.task_id, second.task_id}
    assert fresh.run_agent_prompt_in_session.call_args.args == ("child", "original")
    assert (
        fresh.run_agent_prompt_in_session.call_args.kwargs["session_id"]
        == initial.spec.session_id
    )
    assert len(AgentStore(tmp_path).tasks()) == 4


@pytest.mark.asyncio
async def test_model_secrets_stay_local_and_endpoint_change_blocks_recovery(
    core, core_factory, tmp_path
):
    core.model_config.api_key = "never-store-this-model-credential"
    core.model_config.api_base = "https://private-project.invalid"
    await AgentAdmissionService(core).spawn({"id": "child"})
    store = AgentStore(tmp_path)
    serialized = json.dumps(store.runtimes()[0].to_dict())
    assert core.model_config.api_key not in serialized
    assert core.model_config.api_base not in serialized
    await shutdown_agent_trees(core)
    fresh = core_factory()
    fresh.model_config.api_base = "https://different-project.invalid"
    with pytest.raises(ValueError, match="endpoint"):
        agent_tree_for(fresh)
    assert agent_trees_for(fresh) == ()
    assert fresh.tool_manager.agent_policies.get("child") is None
    fresh.model_config.api_base = core.model_config.api_base
    fresh.model_config.api_key = "rotated-local-credential"
    assert agent_tree_for(fresh).runtimes["child"].agent_id == "child"
    assert fresh._agent_model_overrides["child"].api_key == fresh.model_config.api_key


@pytest.mark.asyncio
async def test_recovered_permissions_narrow_even_if_parent_and_persona_are_relaxed(
    core, core_factory
):
    core.tool_manager.agent_policies.register(
        "default", {"allowed_paths": ["src/*"], "denied_paths": ["credentials/*"]}
    )
    core.config.agent_personas["review"] = SimpleNamespace(
        name="review",
        default_tools=["read_file", "grep_search"],
        permissions={"mode": "read_only", "allowed_paths": ["src/public/*"]},
    )
    await AgentAdmissionService(core).spawn({"id": "child", "persona": "review"})
    await shutdown_agent_trees(core)
    fresh = core_factory()
    fresh.config.agent_personas["review"] = SimpleNamespace(
        name="review",
        default_tools=["read_file", "write_file"],
        permissions={"mode": "full", "denied_paths": ["more-secrets/*"]},
    )
    assert agent_tree_for(fresh)
    policies = fresh.tool_manager.agent_policies
    saved = policies.snapshot_permissions("child")
    assert saved["mode"] == "read_only"
    assert {tuple(group) for group in saved["parent_path_groups"]} == {
        ("src/*",),
        ("src/public/*",),
    }
    assert set(saved["denied_paths"]) == {"credentials/*", "more-secrets/*"}
    from penguin.security.tool_capabilities import ToolCapabilityPolicy

    assert policies.capabilities(
        "child", ToolCapabilityPolicy(None), require_registered=True
    ).allowed_names == frozenset({"read_file"})


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "wrong_parent", "engine", "policy"])
async def test_recovery_failure_rolls_back_every_service_without_deleting_history(
    core, core_factory, monkeypatch, tmp_path, fault
):
    service = AgentAdmissionService(core)
    await service.spawn({"id": "first"})
    last = await service.spawn({"id": "last", "parent": "first"})
    if fault == "wrong_parent":
        conv = core.conversation_manager.agent_sessions["last"]
        conv.session.metadata["parentID"] = "wrong-parent"
        conv._modified = True
        assert conv.save()
    await shutdown_agent_trees(core)
    fresh = core_factory()
    manager = fresh.conversation_manager
    saved = AgentStore(tmp_path).runtimes()

    def never(*args, **kwargs):
        pytest.fail("Recovery cannot create or delete a conversation")

    monkeypatch.setattr(SessionManager, "delete_session", never)
    monkeypatch.setattr(SessionManager, "create_session", never)
    if fault == "missing":
        original_load = SessionManager.load_session

        def load(sm, session_id, **kwargs):
            assert kwargs == {"require_existing_session": True}
            if session_id == last.spec.session_id:
                return None
            return original_load(sm, session_id, **kwargs)

        monkeypatch.setattr(SessionManager, "load_session", load)
    elif fault in {"engine", "policy"}:
        owner, method = (
            (fresh.engine, "register_agent")
            if fault == "engine"
            else (fresh.tool_manager.agent_policies, "register")
        )
        original = getattr(owner, method)

        def fail(*args, **kwargs):
            if (args[0] if args else kwargs["agent_id"]) == "last":
                original(*args, **kwargs)
                raise ValueError("injected registration failure")
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, method, fail)
    with pytest.raises(ValueError):
        agent_tree_for(fresh)
    assert manager.list_agents() == ["default"]
    assert not manager.sub_agent_parent
    assert not fresh.engine.agents
    assert not fresh._agent_api_clients
    assert fresh.tool_manager.agent_policies.get("first") is None
    assert fresh.tool_manager.agent_policies.get("last") is None
    assert agent_trees_for(fresh) == ()
    assert AgentStore(tmp_path).runtimes() == saved


@pytest.mark.asyncio
async def test_shared_restoration_requires_exact_open_parent(core, core_factory):
    original = await AgentAdmissionService(core).spawn(
        {"id": "child", "share_session": True}
    )
    await shutdown_agent_trees(core)
    fresh = core_factory()
    parent = fresh.conversation_manager.agent_sessions["default"]
    before = parent.session.id
    with pytest.raises(ValueError, match="original shared parent"):
        agent_tree_for(fresh)
    assert parent.session.id == before
    assert parent.load(original.spec.session_id, require_existing_session=True)
    assert agent_tree_for(fresh).runtimes["child"] == original.spec
    assert fresh.conversation_manager.agent_sessions["child"] is parent
    fresh.run_agent_prompt_in_session.assert_not_called()


@pytest.mark.asyncio
async def test_only_confirmed_owner_exit_can_settle_a_crashed_attempt(
    core, core_factory, monkeypatch, tmp_path
):
    receipt = await AgentAdmissionService(core).spawn({"id": "worker"})
    tree = agent_tree_for(core)
    # Simulate the last committed pending task with no surviving callback.
    pending = tree.executor.prepare("worker", "never auto-run me")
    snapshot = AgentTaskRecord.snapshot(pending, receipt.spec)
    tree.executor.discard(pending)
    await asyncio.gather(pending.task, return_exceptions=True)
    await shutdown_agent_trees(core)
    store = AgentStore(tmp_path)
    store.start_task(snapshot, "never auto-run me")
    assert store.settle_interrupted() == 0
    fresh = core_factory()
    with pytest.raises(ValueError, match="live or unconfirmed"):
        agent_tree_for(fresh)
    assert store.tasks()[0].state == "pending"
    monkeypatch.setattr("penguin.multi.store.owner_has_exited", lambda owner: True)
    restored = agent_tree_for(fresh)
    task = restored.executor.latest("worker")
    assert task.task_id == snapshot.task_id
    assert task.state.value == "unknown"
    assert task.stored_outcome.lifecycle == "outcome_uncertain"
    assert task.stored_outcome.error["retryable"] is False
    assert store.settle_interrupted() == 0
    fresh.run_agent_prompt_in_session.assert_not_called()
