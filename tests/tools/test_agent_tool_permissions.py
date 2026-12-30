"""Agent authorization across schemas, dispatch, legacy actions and lifecycle."""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.config import AgentPersonaConfig
from penguin.core_runtime import agent_lifecycle
from penguin.engine import Engine
from penguin.llm.model_config import ModelConfig
from penguin.security.approval import ApprovalScope, get_approval_manager
from penguin.security.permission_engine import PermissionEnforcer, PermissionResult
from penguin.security.tool_approval import ToolGrant
from penguin.security.tool_permissions import check_tool_permission, get_tool_operations
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.tools.dispatch_authorization import prepare_tool_call
from penguin.tools.tool_manager import ToolManager
from penguin.utils.parser import ActionExecutor

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> ToolManager:
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    monkeypatch.delenv("PENGUIN_TOOL_ALLOWLIST_JSON", raising=False)
    manager = ToolManager({}, lambda *_: None, fast_startup=True)
    manager._execute_file_operation = Mock(return_value="read")
    manager._get_mcp_provider().get_tool_schemas = Mock(return_value=[])
    return manager


def test_all_builtins_have_an_explicit_classification(manager: ToolManager) -> None:
    tools = set(manager._tool_registry) | {t["name"] for t in manager.get_tools()}
    assert not [
        n for n in tools if not get_tool_operations(manager._canonical_tool_name(n))
    ]


def test_fail_closed_without_request_policy(manager: ToolManager) -> None:
    enforcer = PermissionEnforcer(yolo=False)
    assert check_tool_permission("new_tool", {}, enforcer)[0] == PermissionResult.DENY
    assert (
        check_tool_permission("read_file", {}, enforcer, {"agent_id": "ghost"})[0]
        == PermissionResult.DENY
    )
    for agent in (None, "default"):
        ctx = {"agent_id": agent}
        assert (
            check_tool_permission("read_file", {}, enforcer, ctx)[0]
            == PermissionResult.ALLOW
        )
        assert manager.execute_tool("read_file", {"path": "ok"}, ctx) == "read"

    manager.check_tool_permission = Mock(return_value=(None, None))
    failure = json.loads(manager.execute_tool("read_file", {"path": "no"}))
    assert failure["error"] == "permission_denied"
    assert manager._execute_file_operation.call_count == 2


@pytest.mark.asyncio
async def test_unknown_agent_cannot_invoke_or_discover_tools(
    manager: ToolManager,
) -> None:
    with execution_context_scope(ExecutionContext(agent_id="ghost")):
        assert manager.get_tools() == manager.get_responses_tools() == []
        with pytest.raises(PermissionError):
            manager.get_tool("read_file")
        for result in (
            manager.execute_tool("read_file", {"path": "x"}),
            await manager.execute_tool_async("read_file", {"path": "x"}),
        ):
            assert json.loads(result)["error"] == "permission_denied"
    manager._execute_file_operation.assert_not_called()
    manager._get_mcp_provider().get_tool_schemas.assert_not_called()


@pytest.mark.asyncio
async def test_alias_and_parent_restrictions_apply_to_every_entry(
    manager: ToolManager,
) -> None:
    manager.agent_policies.register(
        "reviewer", default_tools=["enhanced_read", "list_files"]
    )
    manager.agent_policies.register(
        "child",
        parent_agent_id="reviewer",
        persona_tools=["read_file", "write_file"],
        default_tools=["enhanced_read", "write_file", "list_files"],
    )
    with execution_context_scope(ExecutionContext(agent_id="child")):
        assert manager.get_available_tool_names() == {"read_file", "enhanced_read"}
        assert manager.get_tool_aliases() == {"enhanced_read": "read_file"}
        assert not manager.has_tool("write_to_file")
        assert [s.get("name") for s in manager.get_responses_tools()] == ["read_file"]
        assert manager.execute_tool("enhanced_read", {"path": "ok"}) == "read"
        with pytest.raises(PermissionError):
            manager.get_tool("write_file")
        executor = ActionExecutor(manager, Mock())
        assert executor.capability_denial("enhanced_read") is None
        denied = executor.capability_denial("finish_task")
        assert denied and json.loads(denied)["error"] == "tool_capability_denied"
        for result in (
            manager.execute_tool("write_to_file", {}, {"agent_id": "default"}),
            await manager.execute_tool_async("list_files", {}, {"agent_id": None}),
        ):
            assert json.loads(result)["error"] == "tool_capability_denied"
    assert manager._execute_file_operation.call_count == 1
    assert "write_file" in manager.get_available_tool_names()


def test_startup_policy_and_empty_agent_lists_are_intersections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_TOOL_ALLOWLIST_JSON", '["read_file"]')
    monkeypatch.setenv("PENGUIN_YOLO", "true")
    manager = ToolManager({}, lambda *_: None, fast_startup=True)
    manager.agent_policies.register("reader", default_tools=["read_file", "write_file"])
    manager.agent_policies.register("none", parent_agent_id="reader", default_tools=[])
    for agent, names in (("reader", {"read_file", "enhanced_read"}), ("none", set())):
        with execution_context_scope(ExecutionContext(agent_id=agent)):
            assert manager.get_available_tool_names() == names
            denied = manager.execute_tool("write_file", {})
            assert json.loads(denied)["error"] == "tool_capability_denied"
    with execution_context_scope(ExecutionContext(agent_id="none")):
        assert manager.get_responses_tools() == []
        assert (
            json.loads(manager.execute_tool("read_file", {}))["error"]
            == "tool_capability_denied"
        )


def test_inheritance_cannot_be_widened_or_cross_runtimes(manager: ToolManager) -> None:
    manager.agent_policies.register("parent", default_tools=["spawn_sub_agent"])
    call = prepare_tool_call(
        manager,
        "spawn_sub_agent",
        {"parent": "default", "id": "child"},
        {"agent_id": "parent"},
    )
    assert not isinstance(call, str)
    assert call.arguments["parent"] == "parent"
    other = ToolManager({}, lambda *_: None, fast_startup=True)
    assert other.agent_policies.get("parent") is None
    with pytest.raises(ValueError, match="no registered policy"):
        other.agent_policies.register("child", parent_agent_id="parent")
    assert other.agent_policies.get("child") is None


def test_reusing_agent_name_invalidates_grants_and_remembered_approval(
    manager: ToolManager,
) -> None:
    approvals = get_approval_manager()
    approvals.reset()
    ctx = {"session_id": "one", "agent_id": "child"}
    permission = {"require_approval": ["filesystem.read"]}
    manager.agent_policies.register("child", permission)
    try:
        call = prepare_tool_call(manager, "read_file", {"path": "a"}, ctx)
        assert not isinstance(call, str)
        request = json.loads(manager.execute_tool("read_file", {"path": "a"}, ctx))
        approvals.approve(request["approval_id"], scope=ApprovalScope.SESSION)
        assert manager.execute_tool("read_file", {"path": "a"}, ctx) == "read"
        manager.agent_policies.unregister("child")
        manager.agent_policies.register("child", permission)
        with ToolGrant(manager, call, resumed=True).consume(manager) as denied:
            assert isinstance(denied, str)
            assert json.loads(denied)["error"] == "permission_denied"
        new_request = json.loads(manager.execute_tool("read_file", {"path": "a"}, ctx))
        assert new_request["approval_id"] != request["approval_id"]
        manager._execute_file_operation.assert_called_once()
    finally:
        approvals.reset()


def test_batch_cannot_dispatch_earlier_children_before_restricted_one(
    manager: ToolManager,
) -> None:
    manager.agent_policies.register(
        "child", default_tools=["ordered_tool_batch", "read_file"]
    )
    batch = {
        "tool_uses": [
            {"tool": "read_file", "arguments": {"path": "ok"}},
            {"tool": "write_file", "arguments": {"path": "no", "content": "no"}},
        ]
    }
    result = manager.execute_tool("ordered_tool_batch", batch, {"agent_id": "child"})
    assert "tool_capability_denied" in result
    manager._execute_file_operation.assert_not_called()


def test_agent_operations_and_every_patch_target_must_be_allowed(
    manager: ToolManager,
    tmp_path: Path,
) -> None:
    manager.agent_policies.register(
        "parent",
        {
            "operations": ["filesystem.read", "filesystem.write"],
            "allowed_paths": ["src"],
            "require_approval": ["filesystem.write"],
        },
    )
    manager.agent_policies.register(
        "child",
        {"operations": ["*"], "allowed_paths": [str(tmp_path)]},
        parent_agent_id="parent",
    )
    ctx = {
        "agent_id": "child",
        "project_root": str(tmp_path),
        "directory": str(tmp_path),
        "approval_policy": {"fileWrite": "allow"},
    }
    manager._permission_enforcer = PermissionEnforcer(yolo=False)
    valid = {"operations": [{"path": "src/one.txt"}]}
    assert (
        manager.check_tool_permission("patch_files", valid, ctx)[0]
        == PermissionResult.ASK
    )
    for path in ("src-secret/secrets.txt", "src/../private.txt"):
        args = {"operations": [*valid["operations"], {"path": path}]}
        assert (
            manager.check_tool_permission("patch_files", args, ctx)[0]
            == PermissionResult.DENY
        )
    assert (
        manager.check_tool_permission("memory_search", {}, ctx)[0]
        == PermissionResult.DENY
    )
    manager.agent_policies.register("child", {"operations": []})
    assert (
        manager.check_tool_permission("patch_files", valid, ctx)[0]
        == PermissionResult.DENY
    )


def test_read_only_runtime_wins_over_full_access_request() -> None:
    manager = ToolManager({"security": {"mode": "read_only"}}, lambda *_: None)
    result, _ = manager.check_tool_permission(
        "write_file", {"path": "a"}, {"permission_mode": "full_access"}
    )
    assert result == PermissionResult.DENY


@pytest.mark.parametrize("share_session", [True, False])
def test_subagent_lifetime_and_explicit_empty_persona(
    manager: ToolManager,
    monkeypatch: pytest.MonkeyPatch,
    share_session: bool,
) -> None:
    monkeypatch.setattr(agent_lifecycle, "APIClient", Mock())
    conversation = Mock(session=SimpleNamespace(metadata={}))
    cm = Mock(current_agent_id="default")
    cm.get_agent_conversation.return_value = conversation
    persona = AgentPersonaConfig.from_dict("silent", {"default_tools": []})
    assert persona.to_dict()["default_tools"] == []
    core = SimpleNamespace(
        tool_manager=manager,
        conversation_manager=cm,
        config=SimpleNamespace(agent_personas={"silent": persona}),
        model_config=ModelConfig(model="fake", provider="openai"),
    )
    agent_lifecycle.create_sub_agent(
        core,
        "child",
        parent_agent_id="default",
        persona="silent",
        share_session=share_session,
        default_tools=["read_file"],
    )
    agent_lifecycle.ensure_agent_conversation(core, "child")
    with execution_context_scope(ExecutionContext(agent_id="child")):
        assert manager.get_tools() == []
    assert agent_lifecycle.unregister_agent(core, "child", preserve_conversation=True)
    assert manager.agent_policies.get("child") is None
    agent_lifecycle.ensure_agent_conversation(core, "other")
    assert manager.agent_policies.get("other")
    agent_lifecycle.delete_agent_conversation(core, "other")
    assert manager.agent_policies.get("other") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["run_single_turn", "run_response", "run_task"])
@pytest.mark.parametrize("ambient", [None, "external", "no-agent"])
async def test_engine_binds_selected_agent_without_overriding_caller(
    manager: ToolManager,
    entry: str,
    ambient: str | None,
) -> None:
    manager.agent_policies.register("selected", default_tools=["read_file"])
    manager.agent_policies.register("external", default_tools=[])
    engine = object.__new__(Engine)
    engine.settings = SimpleNamespace(streaming_default=False, max_iterations=1)
    engine._resolve_agent = AsyncMock(return_value=("selected", None))
    engine._resolve_components = Mock(return_value=(Mock(), None, manager, None))
    ambient_ctx = (
        ExecutionContext(
            agent_id="external" if ambient == "external" else None, session_id="one"
        )
        if ambient
        else None
    )

    async def observe(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0)
        current = get_current_execution_context()
        assert current is not None
        assert current.session_id == ("one" if ambient else None)
        assert current.agent_id == ("external" if ambient == "external" else "selected")
        expected = set() if ambient == "external" else {"read_file", "enhanced_read"}
        assert manager.get_available_tool_names() == expected
        return {"status": "completed"}

    engine._llm_step = engine._iteration_loop = observe
    scope = execution_context_scope(ambient_ctx) if ambient_ctx else nullcontext()
    with scope:
        assert (await getattr(engine, entry)("prompt"))["status"] == "completed"
        assert get_current_execution_context() is ambient_ctx
