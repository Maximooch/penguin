"""One prepared call, one permission prompt, one dispatch."""

from __future__ import annotations

import asyncio
import contextvars
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.security import tool_approval
from penguin.security.approval import ApprovalStatus, get_approval_manager
from penguin.security.permission_engine import PermissionResult
from penguin.tools.dispatch_authorization import prepare_tool_call
from penguin.tools.providers.client import client_tool_scope
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from penguin.security.approval import ApprovalManager


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> Iterator[ToolManager]:
    """Observe every context merge and prompt without calling external services."""
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    manager = ToolManager({}, lambda *_: None, fast_startup=True)
    manager._merged_execution_context = Mock(wraps=manager._merged_execution_context)
    manager._permission_response = Mock(wraps=manager._permission_response)
    manager.perform_memory_search = AsyncMock(return_value={"result": "found"})
    manager._process_tools = Mock()
    manager._process_tools.execute.return_value = {"result": "ran"}
    manager._execute_file_operation = Mock(return_value={"result": "read"})
    yield manager


@pytest.fixture
def approvals() -> Iterator[ApprovalManager]:
    manager = get_approval_manager()
    manager.reset()
    yield manager
    manager.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", [False, True])
@pytest.mark.parametrize(
    "name, arguments, expected",
    [
        ("memory_search", {"query": "hello"}, "found"),
        ("read_file", {"path": "one.txt"}, "read"),
        ("execute_command", {"command": "echo hello"}, "ran"),
    ],
)
async def test_one_preparation_and_one_permission_response(
    manager: ToolManager,
    approvals: ApprovalManager,
    tmp_path: Path,
    name: str,
    arguments: dict[str, Any],
    expected: str,
    prompt: bool,
) -> None:
    """Neither execution on the caller loop nor worker handoff reopens ASK."""
    outcome = PermissionResult.ASK if prompt else PermissionResult.ALLOW
    manager.check_tool_permission = Mock(return_value=(outcome, "test"))
    ctx = {"session_id": "owner", "directory": str(tmp_path)}
    args = arguments.copy()
    queue: asyncio.Queue[Any] = asyncio.Queue()
    approvals.on_request_created(queue.put_nowait)
    task = asyncio.create_task(manager.execute_tool_async(name, args, ctx))
    try:
        if prompt:
            request = await asyncio.wait_for(queue.get(), 2)
            ctx.update(session_id="different", request_id="changed")
            args.update({"command": "changed", "query": "changed", "path": "other"})
            approvals.approve(request.id)
        result = await asyncio.wait_for(task, 2)
        assert result == {"result": expected}
        assert queue.empty() and not approvals.get_pending()
        manager._permission_response.assert_called_once()
        manager._merged_execution_context.assert_called_once()
        if not prompt:
            manager.check_tool_permission.assert_called_once()
        if name == "execute_command":
            _, sent, context = manager._process_tools.execute.call_args.args
            assert sent["command"] == "echo hello"
            assert context["session_id"] == "owner"
            assert "process_cancel_event" in context
        elif name == "memory_search":
            assert manager.perform_memory_search.await_args.args[0] == "hello"
        else:
            sent = manager._execute_file_operation.call_args.args[1]
            assert sent["path"] == str(tmp_path / "one.txt")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        approvals.remove_callback(queue.put_nowait)


@pytest.mark.asyncio
async def test_waiter_own_deadline_expires_unanswered_request(
    manager: ToolManager, approvals: ApprovalManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tool_approval, "APPROVAL_WAIT_SECONDS", 0)
    manager.check_tool_permission = Mock(return_value=(PermissionResult.ASK, "ask"))
    expired: list[Any] = []
    approvals.on_request_resolved(expired.append)
    try:
        result = await asyncio.wait_for(
            manager.execute_tool_async(
                "memory_search", {"query": "test"}, {"session_id": "one"}
            ),
            1,
        )
        assert json.loads(result)["error"] == "permission_denied"
        assert [request.status for request in expired] == [ApprovalStatus.EXPIRED]
        assert not approvals.get_pending()
        assert approvals.approve(expired[0].id) is None
        manager.perform_memory_search.assert_not_awaited()
    finally:
        approvals.remove_callback(expired.append)


@pytest.mark.asyncio
async def test_client_grant_cannot_be_transferred_by_mutating_prompt_or_policy(
    manager: ToolManager, approvals: ApprovalManager
) -> None:
    client = Mock()
    client.handles.return_value = True
    client.execute = AsyncMock(return_value="ok")
    manager.check_tool_permission = Mock(return_value=(PermissionResult.ASK, "ask"))
    ctx = {"session_id": "owner", "approval_policy": {"network": "ask"}}
    args = {"data": ["validated"]}
    queue: asyncio.Queue[Any] = asyncio.Queue()
    approvals.on_request_created(queue.put_nowait)
    with client_tool_scope(manager, client):
        task = asyncio.create_task(manager.execute_tool_async("browser_js", args, ctx))
        try:
            request = await asyncio.wait_for(queue.get(), 2)
            request.context["tool_input"]["data"].append("changed")
            args["data"].append("extra")
            ctx["approval_policy"]["network"] = "allow"
            approvals.approve(request.id)
            assert await asyncio.wait_for(task, 2) == "ok"
            _, sent, actual = client.execute.await_args.args
            assert sent == {"data": ["validated"]}
            assert actual["approval_policy"] == {"network": "ask"}
            manager._permission_response.assert_called_once()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            approvals.remove_callback(queue.put_nowait)


def test_path_authority_ends_even_in_a_copied_context(
    manager: ToolManager, tmp_path: Path
) -> None:
    target = tmp_path / "file"
    call = prepare_tool_call(manager, "write_file", {"path": str(target)}, {})
    assert not isinstance(call, str)
    grant = tool_approval.ToolGrant(manager, call)

    with grant.consume(manager):
        assert tool_approval.is_path_authorized(target)
        assert not tool_approval.is_path_authorized(target.with_suffix(".txt"))
        inherited = contextvars.copy_context()

    assert not tool_approval.is_path_authorized(target)
    assert not inherited.run(tool_approval.is_path_authorized, target)


def test_revoked_full_access_stops_work_queued_for_a_worker(
    manager: ToolManager, tmp_path: Path
) -> None:
    from penguin.security.session_access import set_session_access

    session = "queued-task"
    set_session_access(session, "full_access")
    try:
        call = prepare_tool_call(
            manager,
            "read_file",
            {"path": str(tmp_path / "one")},
            {"session_id": session},
        )
        assert not isinstance(call, str)
        grant = tool_approval.ToolGrant(manager, call)
    finally:
        set_session_access(session, "workspace")

    result = manager._dispatch_granted(grant)
    assert json.loads(result)["error"] == "permission_denied"
    manager._execute_file_operation.assert_not_called()


@pytest.mark.asyncio
async def test_invalid_target_never_opens_a_prompt(manager: ToolManager) -> None:
    result = await manager.execute_tool_async(
        "write_file", {"path": "invalid\x00name", "content": "x"}
    )
    assert json.loads(result)["error"] == "permission_denied"
    manager._permission_response.assert_not_called()
    manager._execute_file_operation.assert_not_called()
