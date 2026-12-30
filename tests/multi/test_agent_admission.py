"""Fault-injection coverage for root-local, atomic sub-agent admission."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.core_runtime import agent_lifecycle
from penguin.core_runtime.agent_lifecycle_facade import AgentLifecycleCoreFacade
from penguin.llm.model_config import ModelConfig
from penguin.multi.controller import agent_tree_for, pending_agents
from penguin.multi.spawn import AgentAdmissionService
from penguin.multi.store import AgentStore
from penguin.system.conversation import ConversationSystem
from penguin.system.conversation_manager import ConversationManager
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.state import Message, MessageCategory
from penguin.tools.tool_manager import ToolManager
from penguin.utils.parser import ActionExecutor
from penguin.web.services.agent_admission import AgentSpawnRequest, create_agent

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[AgentLifecycleCoreFacade]:
    """Use real session and policy management with a local provider double."""
    core = AgentLifecycleCoreFacade()
    core.config = SimpleNamespace(agent_personas={}, model_configs={})
    core.model_config = ModelConfig(model="fake", provider="openai")
    core.conversation_manager = ConversationManager(
        model_config=core.model_config,
        workspace_path=tmp_path,
        checkpoint_config=SimpleNamespace(enabled=False),
        auto_save_interval=0,
    )
    core.tool_manager = ToolManager(
        {"workspace_path": str(tmp_path)}, lambda *_: None, fast_startup=True
    )
    core.tool_manager.set_core(core)
    core.emit_ui_event = AsyncMock()
    core.project_manager = Mock()
    core.runtime_config = SimpleNamespace()
    core.publish_sub_agent_session_created = AsyncMock(return_value=None)
    core.run_agent_prompt_in_session = AsyncMock(
        return_value={"assistant_response": "ok"}
    )
    monkeypatch.setattr(agent_lifecycle, "APIClient", Mock())

    agents = {}
    core.engine = SimpleNamespace(
        agents=agents,
        get_agent=agents.get,
        register_agent=lambda **kw: agents.update({kw["agent_id"]: kw}),
        unregister_agent=lambda agent_id: agents.pop(agent_id, None),
    )
    with execution_context_scope(
        ExecutionContext(session_id="parent-chat", agent_id="default")
    ):
        try:
            yield core
        finally:
            for store in set(core.conversation_manager.agent_session_managers.values()):
                store.close()


def _request(**overrides):
    return {
        "id": "child",
        "initial_prompt": "read",
        "background": True,
        "default_tools": ["read_file"],
        **overrides,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "../outside"},
        {"parent": "../outside"},
        {"id": "NUL"},
        {"id": "default"},
        {"model_overrides": {"api_base": "https://invalid.example"}},
        {"model_overrides": {"max_tokens": True}},
        {"model_overrides": {"reasoning": {"enabled": "no"}}},
        {"unsupported": True},
        {"request_id": ""},
        {"share_session": "true"},
    ],
)
def test_invalid_requests_never_mutate_the_graph(core, changes):
    service = AgentAdmissionService(core)
    with pytest.raises(ValueError):
        service.admit(_request(**changes))
    assert service.tree.runtimes == {}
    assert service.tree.executor.get_all_status() == {}
    assert core.conversation_manager.list_agents() == ["default"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage",
    [
        "allocate",
        "provider",
        "link",
        "metadata",
        "engine",
        "policy",
        "ledger",
        "publish",
        "register",
    ],
)
@pytest.mark.parametrize("shared", [False, True])
async def test_admission_rolls_back_at_every_boundary(
    core, tmp_path, monkeypatch, stage, shared
):
    service = AgentAdmissionService(core)
    tree = service.tree
    manager = core.conversation_manager
    parent = manager.agent_sessions["default"]
    parent_id = parent.session.id
    parent.session.metadata["agent_profiles"] = {"older": {"persona": "reader"}}
    parent._modified = True
    assert parent.save()
    options = _request(share_session=shared, shared_context_window_max_tokens=300)
    policies = core.tool_manager.agent_policies

    def fail(*args, **kwargs):
        raise OSError("injected failure")

    with monkeypatch.context() as patch:
        if stage == "allocate":
            patch.setattr(tree.executor, "prepare", fail)
        elif stage == "provider":
            patch.setattr(agent_lifecycle, "APIClient", fail)
        elif stage in {"link", "metadata"}:
            original = ConversationSystem.save

            def save(conversation):
                metadata = conversation.session.metadata
                if (shared and "child" in metadata.get("agent_profiles", {})) or (
                    not shared
                    and metadata.get("agent_id") == "child"
                    and (stage == "link" or "model" in metadata)
                ):
                    return False
                return original(conversation)

            patch.setattr(ConversationSystem, "save", save)
        elif stage == "engine":
            patch.setattr(core.engine, "register_agent", fail)
        elif stage == "policy":
            patch.setattr(policies, "register", fail)
        elif stage == "ledger":
            patch.setattr(tree.store, "add", fail)
        elif stage == "publish":
            original = tree.publish

            def publish(spec):
                original(spec)
                fail()

            patch.setattr(tree, "publish", publish)
        else:
            patch.setattr(tree.executor, "register", fail)
        with pytest.raises(OSError):
            await service.spawn(options)
    assert pending_agents(core) == frozenset()
    assert tree.runtimes == {}
    assert tree.executor.get_all_status() == {}
    assert tree.store.runtimes() == []
    assert manager.list_agents() == ["default"]
    assert manager.sub_agent_parent == manager.parent_sub_agents == {}
    assert not core.engine.agents
    assert policies.get("child") is None
    assert all(
        "child" not in getattr(core, attr, {})
        for attr in (
            "_agent_api_clients",
            "_agent_model_overrides",
            "_agent_tool_defaults",
        )
    )
    core.publish_sub_agent_session_created.assert_not_awaited()
    core.run_agent_prompt_in_session.assert_not_awaited()
    assert parent.session.id == parent_id
    assert parent.session.metadata["agent_profiles"] == {"older": {"persona": "reader"}}
    assert not any(
        m.metadata.get("type") == "cw_clamp_notice" for m in parent.session.messages
    )
    directory = tmp_path / "conversations" / "child"
    assert not [p for p in directory.glob("*.json") if "index" not in p.name]
    receipt = await service.spawn(options)
    assert receipt.task is not None
    await tree.executor.wait_for("child")
    core.run_agent_prompt_in_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_idempotent_replay_and_collision_across_all_surfaces(core, tmp_path):
    request = _request(
        request_id="same-call", display_name="Audit", parent="default", background=False
    )
    first = json.loads(await core.tool_manager._execute_spawn_sub_agent(request))
    assert first["state"] == "completed"
    replay = await create_agent(core, AgentSpawnRequest(**request))
    assert replay["admission"]["replayed"]
    assert replay["admission"]["task_id"] == first["task_id"]
    action = ActionExecutor(
        core.tool_manager, None, SimpleNamespace(core=core, current_agent_id="default")
    )
    assert "Spawned sub-agent" in await action._spawn_sub_agent(json.dumps(request))
    core.publish_sub_agent_session_created.assert_awaited_once()
    core.run_agent_prompt_in_session.assert_awaited_once()
    service = AgentAdmissionService(core)
    with pytest.raises(ValueError, match="Conflicting"):
        await service.spawn({**request, "initial_prompt": "different"})
    second = await service.spawn({**request, "id": "other", "request_id": "new-call"})
    assert second.spec.runtime_id != first["runtime_id"]
    assert first["task_id"] not in {first["agent_id"], first["runtime_id"]}
    records = AgentStore(tmp_path).runtimes("parent-chat")
    assert [r.display_name for r in records] == ["Audit", "Audit"]
    assert {r.agent_id for r in records} == {"child", "other"}
    assert all(
        r.tool_policy == ("read_file",) and r.model["model"] == "fake" for r in records
    )
    assert all("initial_prompt" not in r.options for r in records)


@pytest.mark.asyncio
async def test_staged_child_is_not_listed_and_duplicate_names_publish_once(
    core, monkeypatch
):
    service = AgentAdmissionService(core)
    original = service.tree.store.add

    def inspect(spec):
        assert not core.get_agent_profile(spec.agent_id)
        assert all(
            entry["id"] != spec.agent_id and spec.agent_id not in entry["children"]
            for entry in core.get_agent_roster()
        )
        assert service.tree.executor.get_status(spec.agent_id) is None
        original(spec)

    monkeypatch.setattr(service.tree.store, "add", inspect)
    published = asyncio.Event()
    release = asyncio.Event()

    async def notify(*args, **kwargs):
        published.set()
        await release.wait()

    core.publish_sub_agent_session_created = notify
    first = asyncio.create_task(service.spawn(_request()))
    await asyncio.wait_for(published.wait(), timeout=2)
    try:
        with pytest.raises(ValueError, match="already exists"):
            await service.spawn(_request())
        core.run_agent_prompt_in_session.assert_not_awaited()
    finally:
        release.set()
    await first
    await service.tree.executor.wait_for("child")
    assert len(service.tree.runtimes) == 1
    core.run_agent_prompt_in_session.assert_awaited_once()


def test_python_facade_uses_the_same_tree(core):
    core.create_sub_agent("child", parent_agent_id="default", share_session=False)
    tree = agent_tree_for(core)
    assert tree.runtimes["child"].parent_agent_id == "default"
    with pytest.raises(ValueError, match="already exists"):
        core.create_sub_agent("child", parent_agent_id="default")


@pytest.mark.parametrize("step", ["window", "context", "persist"])
def test_context_failure_leaves_no_owned_session(core, monkeypatch, tmp_path, step):
    cm = core.conversation_manager
    closed = []
    original_close = type(cm.session_manager).close

    def close(store):
        closed.append(store)
        original_close(store)

    def fail(*args, **kwargs):
        raise OSError("context unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(type(cm.session_manager), "close", close)
        if step == "window":
            patch.setattr(
                "penguin.system.conversation_manager.ContextWindowManager", fail
            )
        elif step == "context":
            patch.setattr(cm, "partial_share_context", fail)
        else:
            patch.setattr(cm, "_link_sub_agent_session_metadata", fail)
        with pytest.raises(OSError, match="context unavailable"):
            core.create_sub_agent(
                "child",
                parent_agent_id="default",
                share_session=False,
                share_context_window=False,
            )
    assert len(closed) == 1 and closed[0] is not cm.session_manager
    assert closed[0].session_index == {}
    assert cm.list_agents() == ["default"]
    assert AgentStore(tmp_path).runtimes() == []


def test_audit_child_has_narrow_context_and_effective_token_limit(core):
    cm = core.conversation_manager
    parent = cm.agent_sessions["default"]
    parent.session.messages.extend(
        [
            Message("system", "instructions", MessageCategory.SYSTEM),
            Message("system", "parent evidence", MessageCategory.CONTEXT),
            Message("user", "private task", MessageCategory.DIALOG),
        ]
    )
    core.config.agent_personas["audit"] = SimpleNamespace(name="audit")
    receipt = AgentAdmissionService(core).admit(
        {"id": "worker", "persona": "audit", "shared_context_window_max_tokens": 800}
    )
    assert receipt.spec.options["context_policy"] == "task"
    child = cm.agent_sessions["worker"]
    messages = [msg.content for msg in child.session.messages]
    assert "instructions" in messages
    assert "parent evidence" not in messages
    assert "private task" not in messages
    assert child.context_window.max_context_window_tokens == 800
    assert "parent evidence" in [msg.content for msg in parent.session.messages]
