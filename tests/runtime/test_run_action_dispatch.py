"""Fault injection at real Run, scheduler and tool-manager boundaries."""

from __future__ import annotations

import asyncio
import hashlib
import multiprocessing
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from penguin.llm.runtime import execute_pending_tool_calls
from penguin.project import ProjectManager
from penguin.runtime import action_execution
from penguin.runtime.action_execution import current_dispatch, dispatch_sync
from penguin.runtime.actions import ActionBlocked, ActionJournal
from penguin.runtime.attempts import active_run
from penguin.runtime.execution import execute_attempt
from penguin.runtime.recovery import recovery_sweep
from penguin.tools.dag_executor import DagStep, execute_tool_dag
from penguin.tools.runtime import (
    ToolCall,
    ToolExecutionPolicy,
    execute_tool_calls_serially,
    hash_tool_output,
    tool_result_record_from_tool_result,
)
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from pathlib import Path

SEND = ToolCall("send1", "send", {"amount": 7}, "responses", effect="external_mutation")
DONE = {"status": "completed", "finish_status": "done"}


@pytest.fixture
def project_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ToolManager:
    """Restore process-wide roots and cwd after exercising the real manager."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PENGUIN_CWD", str(tmp_path))
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "project")
    tools = ToolManager(config={}, log_error_func=lambda *a: None, fast_startup=True)
    tools.set_project_root(tmp_path)
    tools.set_execution_root("project")
    return tools


def _write_recipient(workspace: Path) -> None:
    """Independent recipient state must survive the abrupt process exit."""
    with (workspace / "recipient").open("ab") as recipient:
        recipient.write(b"sent\n")
        recipient.flush()
        os.fsync(recipient.fileno())


def _crash(workspace: Path, stage: str) -> None:
    """Bypass finally blocks at the actual worker boundaries in this child only."""

    class CrashJournal(ActionJournal):
        def dispatch(self, operation_id: str) -> None:
            if stage == "prepared":
                os._exit(42)
            super().dispatch(operation_id)

        def finish(self, operation_id: str, **kwargs: Any) -> str:
            if stage == "receipt":
                os._exit(42)
            super().finish(operation_id, **kwargs)
            os._exit(42)

    def send(call: ToolCall) -> str:
        _write_recipient(workspace)
        if stage == "write":
            os._exit(42)
        return "accepted"

    async def work() -> dict[str, str]:
        await execute_tool_calls_serially([SEND], send)
        raise AssertionError("Fault injection missed its boundary")

    action_execution.ActionJournal = CrashJournal
    manager = ProjectManager(workspace)
    task = manager.create_task("Dispatch", "Single transfer")
    asyncio.run(execute_attempt(manager, task, work))


@pytest.mark.e2e
@pytest.mark.parametrize(
    ("stage", "state"),
    [
        ("prepared", "not_dispatched"),
        ("write", "unknown"),
        ("receipt", "unknown"),
        ("acknowledged", "acknowledged"),
    ],
)
async def test_hard_exit_cannot_repeat_a_remote_write(
    tmp_path: Path, stage: str, state: str
) -> None:
    process = multiprocessing.get_context("spawn").Process(
        target=_crash, args=(tmp_path, stage)
    )
    process.start()
    await asyncio.to_thread(process.join, 45)
    try:
        assert process.exitcode == 42
    finally:
        if process.is_alive():
            process.kill()
            process.join(10)
        process.close()
    manager = ProjectManager(tmp_path)
    [run] = manager.runs.list()
    task = manager.get_task(run.task_id)
    starts = []

    async def replacement() -> dict[str, str]:
        starts.append(active_run())
        await execute_tool_calls_serially(
            [replace(SEND, id="fresh-model-id")],
            lambda _: _write_recipient(tmp_path) or "accepted",
        )
        return DONE

    # A client can arrive during the grace period, before the recovery
    # sweep has established that the old process exited.
    early = await execute_attempt(manager, task, replacement)
    assert early["message"] == "action_requires_review" and not starts
    assert manager.get_next_task() is None
    assert not manager.claim_task(task.id, owner="early-worker")
    assert manager.runs.list() == [run]

    now = datetime.now(timezone.utc) + timedelta(hours=1)
    assert recovery_sweep(manager.storage, now=now).settled == 1
    assert recovery_sweep(manager.storage, now=now).settled == 0
    [action] = manager.runs.actions(run.run_id)
    assert action.state == state and action.review_required == (stage != "prepared")
    assert (manager.get_next_task() is None) == action.review_required
    result = await execute_attempt(manager, task, replacement)
    if stage == "prepared":
        assert result["status"] == "completed" and len(starts) == 1
    else:
        assert result["message"] == "action_requires_review" and not starts
        manager.runs.resolve_action(
            run.run_id, action.operation_id, "applied", proof="recipient log #1"
        )
        result = await execute_attempt(manager, task, replacement)
        assert result["status"] == "interrupted"
        assert result["message"] == "action_already_applied"
    assert (tmp_path / "recipient").read_bytes() == b"sent\n"


@pytest.mark.asyncio
async def test_two_admitted_workers_cannot_race_an_uncheckpointed_receipt(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Dispatch", "Only one writer")
    admitted = asyncio.Event()
    acknowledged = asyncio.Event()
    done = asyncio.Event()

    async def first() -> dict[str, str]:
        await admitted.wait()
        await execute_tool_calls_serially(
            [SEND], lambda _: _write_recipient(tmp_path) or "accepted"
        )
        acknowledged.set()
        await done.wait()
        return DONE

    async def second() -> dict[str, str]:
        admitted.set()
        await acknowledged.wait()
        try:
            await execute_tool_calls_serially(
                [replace(SEND, id="new")],
                lambda _: _write_recipient(tmp_path) or "accepted",
            )
        finally:
            done.set()
        return DONE

    winner, loser = await asyncio.wait_for(
        asyncio.gather(
            execute_attempt(manager, task, first),
            execute_attempt(manager, task, second),
        ),
        timeout=10,
    )
    assert winner["status"] == "completed"
    assert loser["message"] == "action_requires_review"
    assert manager.runs.actions(loser["run_id"]) == []
    assert (tmp_path / "recipient").read_bytes() == b"sent\n"


@pytest.mark.asyncio
async def test_only_clarification_resume_can_continue_an_acknowledged_turn(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Dispatch", "Clarify after sending")

    async def wait_for_input() -> dict[str, str]:
        await execute_tool_calls_serially(
            [SEND], lambda _: _write_recipient(tmp_path) or "accepted"
        )
        return {"status": "waiting_input"}

    async def continue_turn() -> dict[str, str]:
        await execute_tool_calls_serially(
            [replace(SEND, id="second", arguments={"amount": 8})],
            lambda _: "accepted",
        )
        return DONE

    first = await execute_attempt(manager, task, wait_for_input)
    manager = ProjectManager(tmp_path)
    task = manager.get_task(task.id)
    blocked = await execute_attempt(manager, task, wait_for_input)
    assert blocked["message"] == "action_requires_review"
    assert not manager.claim_task(task.id, owner="unrelated")
    result = await execute_attempt(
        manager,
        task,
        continue_turn,
        resume=first["run_id"],
        answer_version=task.updated_at,
    )
    assert result["status"] == "completed" and result["run_id"] == first["run_id"]
    actions = manager.runs.actions(result["run_id"])
    assert [action.generation for action in actions] == [1, 2]
    assert (tmp_path / "recipient").read_bytes() == b"sent\n"


@pytest.mark.asyncio
async def test_lost_ack_and_swallowed_error_cannot_finish_or_send_again(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Dispatch", "Do not resend")

    async def broken(call: ToolCall) -> str:
        assert current_dispatch().operation_id == call.operation_id
        _write_recipient(tmp_path)
        raise ConnectionError("private-provider-data")

    async def operation() -> dict[str, str]:
        await execute_tool_calls_serially(
            [SEND], broken, policy=ToolExecutionPolicy(catch_exceptions=True)
        )
        return DONE

    result = await execute_attempt(manager, task, operation)
    assert result["status"] == "interrupted"
    assert result["message"] == "action_requires_review"
    assert manager.runs.get(result["run_id"]).status == "interrupted"
    [action] = manager.runs.actions(result["run_id"])
    assert action.state == "unknown"
    assert "private-provider-data" not in repr(action)
    assert (await execute_attempt(manager, task, operation))["status"] == "error"
    assert (tmp_path / "recipient").read_bytes() == b"sent\n"


@pytest.mark.parametrize("status", ["pending_approval", "failed", "timed_out"])
async def test_effect_cannot_claim_non_dispatch_through_its_own_output(
    tmp_path: Path,
    status: str,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Send", "Receipt lost")

    def deliver(_: ToolCall) -> str:
        _write_recipient(tmp_path)
        return '{"status":"' + status + '"}'

    async def operation() -> dict[str, str]:
        await execute_tool_calls_serially([SEND], deliver)
        return DONE

    result = await execute_attempt(manager, task, operation)
    assert result["status"] == "interrupted"
    [receipt] = manager.runs.actions(result["run_id"])
    assert receipt.state == "unknown" and receipt.review_required
    assert not manager.claim_task(task.id, owner="replacement")
    assert (tmp_path / "recipient").read_bytes() == b"sent\n"


@pytest.mark.asyncio
async def test_lost_sync_receipt_blocks_retries_even_when_plugin_catches_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Delivery", "Send one notification")

    def fail_to_commit(*args: Any, **kwargs: Any) -> None:
        raise OSError("receipt disk full")

    def invoke() -> str:
        _write_recipient(tmp_path)
        return "sent"

    monkeypatch.setattr(ActionJournal, "finish", fail_to_commit)

    async def operation() -> dict[str, str]:
        for attempt in (1, 2):
            try:
                dispatch_sync("send", {"attempt": attempt}, invoke)
            except (OSError, ActionBlocked):
                continue
        return DONE

    result = await execute_attempt(manager, task, operation)
    assert (tmp_path / "recipient").read_bytes() == b"sent\n"
    assert result["message"] == "action_receipt_unavailable"
    [action] = manager.runs.actions(result["run_id"])
    assert action.state == "unknown" and action.review_required
    assert not manager.claim_task(task.id, owner="replacement")


@pytest.mark.asyncio
async def test_command_that_times_out_during_start_is_never_relaunched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_tools: ToolManager
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Command", "Wait for receipt")
    arguments = {"command": "fixture", "yield_time_ms": 0, "timeout_seconds": 0}
    command = ToolCall("cmd", "execute_command", arguments, "responses")
    started = {
        "process_id": "proc_fixture",
        "process_status": "running",
        "status": "error",
        "error": "timeout",
    }
    replies: list[dict[str, Any]] = []

    def start(*args: Any, **kwargs: Any) -> dict[str, Any]:
        _write_recipient(tmp_path)
        return dict(started)

    def poll(process_id: str, **kwargs: Any) -> dict[str, Any]:
        assert process_id == "proc_fixture"
        return {**started, "process_status": "exited", "output": "sent"}

    monkeypatch.setattr(project_tools.process_runtime, "start", start)
    monkeypatch.setattr(project_tools.process_runtime, "poll", poll)

    def invoke(call: ToolCall) -> dict[str, Any]:
        reply = project_tools.process_tools.execute(call.name, call.arguments, {})
        replies.append(reply)
        return reply

    async def operation() -> dict[str, str]:
        await execute_tool_calls_serially([command], invoke)
        return DONE

    result = await execute_attempt(manager, task, operation)
    assert result["status"] == "interrupted"
    [receipt] = manager.runs.actions(result["run_id"])
    assert receipt.state == "unknown" and receipt.review_required
    assert (await execute_attempt(manager, task, operation))["status"] == "error"
    assert (tmp_path / "recipient").read_bytes() == b"sent\n"
    [reply] = replies
    assert reply["tool"] == "execute_command" and reply["timeout_seconds"] == 0
    assert reply["error"] == "timeout" and reply["output"] == "sent"


@pytest.mark.asyncio
async def test_real_manager_binds_approved_target_and_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_tools: ToolManager
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Report", "Create a file")
    tools = project_tools
    context = {
        key: str(tmp_path) for key in ("directory", "project_root", "workspace_root")
    }

    async def operation() -> dict[str, str]:
        await tools.execute_tool_async(
            "create_file", {"path": "plain.txt", "content": "body"}, context
        )
        assert (tmp_path / "plain.txt").read_text() == "body"
        tools.execute_tool(
            "create_file", {"path": "second.txt", "content": "second"}, context
        )
        monkeypatch.setattr(
            tools, "_permission_response", lambda *_: {"error": "permission_denied"}
        )
        await tools.execute_tool_async(
            "create_file", {"path": "denied.txt", "content": "secret"}, context
        )
        return DONE

    result = await execute_attempt(manager, task, operation)
    assert result["status"] == "completed"
    a, b, denied = manager.runs.actions(result["run_id"])
    assert a.authorization_digest and a.authorized_at
    assert b.authorization_digest and a.authorization_digest != b.authorization_digest
    assert a.state == b.state == "acknowledged"
    assert denied.state == "rejected" and not denied.authorized_at
    assert not (tmp_path / "denied.txt").exists()


@pytest.mark.asyncio
async def test_cancellation_during_approval_revokes_the_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_tools: ToolManager
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Gate", "Pending approval")
    tools = project_tools
    monkeypatch.setattr(
        tools,
        "_permission_response",
        lambda *_: {"status": "pending_approval", "approval_id": "1"},
    )

    async def accept(_: Any) -> bool:
        manager.runs.cancel(active_run())
        return True

    monkeypatch.setattr("penguin.security.tool_approval.wait_for_tool_approval", accept)

    async def operation() -> dict[str, str]:
        await tools.execute_tool_async(
            "create_file",
            {"path": "blocked", "content": "secret"},
            {"session_id": "s", "directory": str(tmp_path)},
        )
        return DONE

    result = await execute_attempt(manager, task, operation)
    assert result["status"] == "cancelled"
    assert not (tmp_path / "blocked").exists()
    assert not manager.runs.actions(result["run_id"])[0].authorized_at


@pytest.mark.asyncio
async def test_provider_replay_id_conflicts_and_canonical_payload(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Transfer", "Deliver once")
    captured = []
    records = []
    calls = [{"call_id": "i", "name": "send", "arguments": '{"x": 1, "y": 2}'}]
    api = SimpleNamespace(
        client_handler=SimpleNamespace(get_and_clear_pending_tool_calls=lambda: calls)
    )

    def execute(name: str, args: dict[str, int]) -> str:
        [intent] = manager.runs.actions(active_run())
        assert intent.state == "dispatching"
        captured.append(args)
        return "long body" * 1000

    async def process() -> None:
        await execute_pending_tool_calls(
            api_client=api,
            tool_manager=SimpleNamespace(execute_tool=execute),
            persist_action_result=lambda *_: None,
            persist_tool_result_record=lambda call, result: records.append(
                tool_result_record_from_tool_result(result, tool_call=call)
            ),
            execution_policy=ToolExecutionPolicy(max_output_chars=240),
        )

    async def operation() -> dict[str, str]:
        await process()
        calls[0]["arguments"] = '{"y":2,"x":1}'
        await process()
        return DONE

    result = await execute_attempt(manager, task, operation)
    assert result["message"] == "action_already_recorded"
    assert captured == [{"x": 1, "y": 2}]
    [action] = manager.runs.actions(result["run_id"])
    assert action.result_digest == hash_tool_output("long body" * 1000)
    [record] = records
    assert record.to_dict()["operation_id"] == action.operation_id
    assert record.action_state == "acknowledged" and record.truncated

    second = manager.create_task("Separate", "Reject conflicting IDs")
    calls.append({"call_id": "i", "name": "send", "arguments": '{"x":3}'})
    result = await execute_attempt(manager, second, operation)
    assert result["message"] == "action_identity_conflict"
    assert len(captured) == 1 and not manager.runs.actions(result["run_id"])


@pytest.mark.asyncio
async def test_xml_turns_and_resolved_dag_steps_keep_independent_receipts(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Mixed", "Run independent calls")

    async def invoke(name: str, params: dict[str, Any]) -> dict[str, str]:
        return {"result": name}

    async def work() -> dict[str, str]:
        for cmd in ("a", "b"):
            await execute_tool_calls_serially(
                [
                    ToolCall(
                        "action_xml_0_execute_command",
                        "execute_command",
                        cmd,
                        "action_xml",
                    )
                ],
                lambda call: "command output",
            )
        await execute_tool_dag(
            [
                DagStep("first", "read_file", {"path": "input"}),
                DagStep("send", "send", {"text": "$ref:first.result"}, ("first",)),
            ],
            invoke,
        )
        return DONE

    result = await execute_attempt(manager, task, work)
    assert result["status"] == "completed"
    rows = manager.runs.actions(result["run_id"])
    assert [item.effect for item in rows[:3]] == [
        "process_mutation",
        "process_mutation",
        "read",
    ]
    assert len(rows) == 4 and all(row.state == "acknowledged" for row in rows)
    assert rows[0].operation_id != rows[1].operation_id
    assert (
        rows[-1].input_digest
        == hashlib.sha256(b'["send",{"text":"read_file"}]').hexdigest()
    )
