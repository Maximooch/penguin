"""Prevent nested session changes and cross-credential tool grants."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any
from unittest.mock import Mock

import pytest

from penguin.security.approval_owner import approval_owner_scope
from penguin.security.permission_engine import PermissionResult
from penguin.security.session_access import set_session_access
from penguin.security.tool_approval import ToolGrant
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.dispatch_authorization import prepare_tool_call
from penguin.tools.tool_manager import ToolManager

_ALIASES = ("session_id", "conversation_id")


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> ToolManager:
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    monkeypatch.delenv("PENGUIN_TOOL_ALLOWLIST_JSON", raising=False)
    tools = ToolManager({}, lambda *_: None, fast_startup=True)
    tools._permission_response = Mock(return_value=None)
    tools._execute_file_operation = Mock(return_value={"result": "read"})
    return tools


@pytest.mark.asyncio
@pytest.mark.parametrize("active", _ALIASES)
@pytest.mark.parametrize("supplied", _ALIASES)
async def test_another_full_access_session_cannot_be_selected(
    manager: ToolManager, active: str, supplied: str
) -> None:
    context = {supplied: "other"}
    with (
        approval_owner_scope("local-user"),
        execution_context_scope(ExecutionContext(**{active: "current"})),
    ):
        set_session_access("other", "full_access")
        try:
            args = {"path": "harmless.txt"}
            decision, _reason = manager.check_tool_permission(
                "read_file", args, context
            )
            assert decision is PermissionResult.DENY
            for result in (
                manager.execute_tool("read_file", args, context),
                await manager.execute_tool_async("read_file", args, context),
            ):
                assert json.loads(result)["error"] == "permission_denied"
                assert "other" not in result
            manager._permission_response.assert_not_called()
            manager._execute_file_operation.assert_not_called()
        finally:
            set_session_access("other", "workspace")


@pytest.mark.parametrize("active", _ALIASES)
@pytest.mark.parametrize("supplied", _ALIASES)
def test_compatible_aliases_pin_one_session_without_changing_input(
    manager: ToolManager, active: str, supplied: str
) -> None:
    with execution_context_scope(ExecutionContext(**{active: "live"})):
        for value in ("live", None, ""):
            context = {supplied: value}
            bound = manager._merged_execution_context(context)
            assert bound["session_id"] == bound["conversation_id"] == "live"
            assert context == {supplied: value}


@pytest.mark.parametrize("field", _ALIASES)
def test_unbound_tools_accept_either_alias_and_recheck_credential_access(
    manager: ToolManager, field: str
) -> None:
    with approval_owner_scope("permitted"):
        set_session_access("shared-name", "full_access")
        try:
            context = manager._merged_execution_context({field: "shared-name"})
            assert context["permission_mode"] == "full_access"
            assert context["session_id"] == context["conversation_id"] == "shared-name"
            with approval_owner_scope("different"):
                rebound = manager._merged_execution_context(context)
                assert not rebound.get("permission_mode")
        finally:
            set_session_access("shared-name", "workspace")


@pytest.mark.parametrize(
    "context",
    [
        {"session_id": "one", "conversation_id": "two"},
        {"session_id": []},
        {"conversation_id": "  "},
    ],
)
def test_conflicting_or_invalid_explicit_aliases_never_authorize(
    manager: ToolManager, context: dict[str, Any]
) -> None:
    result = manager.execute_tool("read_file", {"path": "file"}, context)
    assert json.loads(result)["error"] == "permission_denied"
    manager._permission_response.assert_not_called()


def test_conflicting_live_aliases_fail_closed(manager: ToolManager) -> None:
    with execution_context_scope(
        ExecutionContext(session_id="one", conversation_id="two")
    ):
        result = manager.execute_tool("read_file", {"path": "file"})
    assert json.loads(result)["error"] == "permission_denied"
    manager._permission_response.assert_not_called()


@pytest.mark.parametrize(
    "overrides",
    [
        {"permission_mode": "full_access"},
        {"approval_policy": {"fileWrite": "allow"}},
    ],
)
def test_explicit_context_cannot_invent_consent(
    manager: ToolManager, overrides: dict[str, Any]
) -> None:
    with execution_context_scope(ExecutionContext(session_id="live")):
        result = manager.execute_tool("read_file", {"path": "file"}, overrides)
        assert json.loads(result)["error"] == "permission_denied"
        manager._permission_response.assert_not_called()
        clean = manager._merged_execution_context(
            {"permission_mode": "full_access", "_session_access_override": True}
        )
        assert not clean.get("permission_mode")


def test_nested_metadata_cannot_clear_existing_restrictions(
    manager: ToolManager,
) -> None:
    policy = {"fileWrite": "deny"}
    active = ExecutionContext(
        session_id="live",
        permission_mode="read_only",
        agent_mode="plan",
        approval_policy=policy,
    )
    with execution_context_scope(active):
        context = manager._merged_execution_context(
            {"agent_mode": "build", "permission_mode": None}
        )
        assert (
            context["agent_mode"] == "plan"
            and context["permission_mode"] == "read_only"
        )
        assert context["approval_policy"] == policy
        result = manager.execute_tool(
            "read_file", {"path": "file"}, {"approval_policy": None}
        )
        assert json.loads(result)["error"] == "permission_denied"
        manager._permission_response.assert_not_called()


@pytest.mark.parametrize(
    "mismatch", ["principal", "session", "agent", "policy", "request"]
)
def test_spent_grant_cannot_move_to_another_authorization_context(
    manager: ToolManager, mismatch: str
) -> None:
    policy = {"network": "ask"}
    execution = ExecutionContext(
        session_id="live", agent_id="default", request_id="one", approval_policy=policy
    )
    with approval_owner_scope("source"), execution_context_scope(execution):
        prepared = prepare_tool_call(manager, "read_file", {"path": "file"}, None)
        assert not isinstance(prepared, str)
        grant = ToolGrant(manager, prepared)
        modified = execution
        if mismatch == "session":
            modified = replace(execution, session_id="other")
        elif mismatch == "agent":
            modified = replace(execution, agent_id="other")
        elif mismatch == "policy":
            policy["network"] = "allow"
        elif mismatch == "request":
            modified = replace(execution, request_id="two")
        with (
            approval_owner_scope("other" if mismatch == "principal" else "source"),
            execution_context_scope(modified),
        ):
            denial = manager._dispatch_granted(grant)
        assert json.loads(denial)["error"] == "permission_denied"
        assert "source" not in denial and "other" not in denial
        with pytest.raises(PermissionError, match="already consumed"):
            manager._dispatch_granted(grant)
    manager._execute_file_operation.assert_not_called()


@pytest.mark.asyncio
async def test_copied_authorized_context_can_dispatch_once(
    manager: ToolManager,
) -> None:
    with (
        approval_owner_scope("source"),
        execution_context_scope(ExecutionContext(session_id="live")),
    ):
        prepared = prepare_tool_call(manager, "read_file", {"path": "file"}, None)
        assert not isinstance(prepared, str)
        grant = ToolGrant(manager, prepared)
        result = await asyncio.to_thread(manager._dispatch_granted, grant)
        assert result == {"result": "read"}
        manager._execute_file_operation.assert_called_once()
