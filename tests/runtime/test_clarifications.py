"""Waiting for a human preserves identity, time, claim and review requirements."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from penguin.integrations.mcp.server_tools.runmode import RunModeJobRegistry
from penguin.project.blueprint_parser import BlueprintParser
from penguin.project.clarification_policy import open_question, parse_utc, wait_seconds
from penguin.project.exceptions import StorageError, ValidationError
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskPhase, TaskStatus
from penguin.run_mode import RunMode
from penguin.runtime import clarifications
from penguin.runtime.execution import execute_claim
from penguin.runtime.lifecycle.decisions import (
    LifecyclePolicy,
    active_seconds,
    evaluate_run_timeout,
    next_heartbeat,
)
from penguin.runtime.recovery import recovery_sweep
from penguin.runtime.task_scope import TaskScopeError, task_scope
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def manager(tmp_path: Path) -> ProjectManager:
    return ProjectManager(tmp_path)


def _engine(manager: ProjectManager) -> RunMode:
    core = SimpleNamespace(
        project_manager=manager, emit_event=AsyncMock(), _interrupted=False
    )
    engine = RunMode(core=core)
    engine._setup_event_handlers = lambda: None
    return engine


@pytest.mark.asyncio
async def test_wait_escalates_once_and_answer_restores_the_exact_claim_and_phase(
    manager: ProjectManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = manager.create_project("P", "Test")
    task = manager.create_task(
        "Question",
        "Ask",
        project.id,
        budget_minutes=2,
        clarification_timeout_seconds=90,
    )
    manager.claim_task(task.id, owner="worker")
    manager.update_task_phase(task.id, TaskPhase.TEST, claim_id="worker")
    phase_start = manager.get_task(task.id).phase_started_at
    engine = _engine(manager)

    async def ask():
        await engine._persist_clarification_request({"task_id": task.id}, "Which mode?")
        return {"status": "waiting_input"}

    await execute_claim(manager, task.id, "worker", ask)
    [original] = manager.runs.list()
    assert original.status == "waiting_input"
    assert not manager.release_task_claim(task.id, "worker")
    waiting = manager.get_task(task.id)
    question = open_question(waiting)
    assert question["phase"] == "test" and question["question"] == "Which mode?"
    assert (
        question["run_id"] == original.run_id and question["requested_by"] == "runmode"
    )
    asked = parse_utc(question["requested_at"])
    due = asked + timedelta(seconds=90)
    assert parse_utc(question["due_at"]) == due
    restarted = ProjectManager(tmp_path)
    assert (
        recovery_sweep(restarted.storage, now=due - timedelta(microseconds=1)).escalated
        == 0
    )
    assert recovery_sweep(restarted.storage, now=due).escalated == 1
    assert (
        recovery_sweep(restarted.storage, now=due + timedelta(hours=2)).escalated == 0
    )
    blocked = restarted.get_task(task.id)
    assert blocked.status == TaskStatus.RUNNING and blocked.phase == TaskPhase.BLOCKED
    assert open_question(blocked)["escalation_reason"] == "clarification_timeout"
    assert restarted.runs.get(original.run_id).status == "waiting_input"
    assert not restarted.claim_task(task.id, owner="scheduler")
    later = asked + timedelta(hours=4)
    monkeypatch.setattr(clarifications, "_utcnow", lambda: later)
    resumed = _engine(restarted)

    async def finish(name, description, context):
        assert context["phase"] == TaskPhase.TEST
        assert context["clarification_answer"] == "Use dry run"
        assert (
            context["metadata"]["clarification_requests"][-1]["waiting_seconds"]
            == 14400
        )
        restored = restarted.get_task(task.id)
        assert restored.phase == TaskPhase.TEST
        assert parse_utc(restored.phase_started_at) - parse_utc(
            phase_start
        ) == timedelta(hours=4)
        assert restarted.owns_task(restored, "worker")
        return {
            "status": "pending_review",
            "finish_status": "done",
            "message": "Checked",
        }

    resumed._execute_task = AsyncMock(side_effect=finish)
    result = await resumed.resume_with_clarification(
        task.id,
        "Use dry run",
        answered_by="operator",
        question_id=question["question_id"],
    )
    resumed._execute_task.assert_awaited_once()
    assert result["run_id"] == original.run_id
    assert restarted.get_task(task.id).status == TaskStatus.PENDING_REVIEW
    assert restarted.runs.get(original.run_id).status == "succeeded"
    events = restarted.runs.events(original.run_id)
    assert [event.type for event in events].count("task.blocked") == 1


def test_wait_policy_precedence_and_blueprint_sync(manager: ProjectManager) -> None:
    blueprint = BlueprintParser().parse_yaml(
        """
title: Test
project_key: TEST
ituv:
  clarification_timeout_seconds: 150
tasks:
  - id: ONE
    title: One
    description: First
  - id: TWO
    title: Two
    description: Second
    clarification_timeout_seconds: 25
"""
    )
    project = manager.create_project("Policies", "Test")
    manager.sync_blueprint(blueprint, project.id)
    tasks = {task.blueprint_id: task for task in manager.list_tasks(project.id)}
    assert wait_seconds(tasks["ONE"]) == 150
    assert wait_seconds(tasks["TWO"]) == 25
    first = tasks["ONE"]
    first.metadata["clarification_timeout_seconds"] = 17
    manager.storage.update_task(first)
    manager.sync_blueprint(blueprint, project.id)
    assert wait_seconds(manager.get_task(first.id)) == 17
    assert wait_seconds(manager.create_task("Default", "Question")) == 86400
    for invalid in (0, -1, False, "3", 1.2):
        with pytest.raises(ValidationError):
            manager.create_task(
                "Invalid", "Question", clarification_timeout_seconds=invalid
            )


@pytest.mark.asyncio
async def test_wait_does_not_reset_or_consume_the_execution_budget(
    manager: ProjectManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = manager.create_task("Budget", "Ask", budget_minutes=1)
    engine = _engine(manager)
    start = datetime.now(timezone.utc) - timedelta(hours=3, seconds=20)
    asked = start + timedelta(seconds=20)
    monkeypatch.setattr(clarifications, "_utcnow", lambda: asked)
    question = await engine._persist_clarification_request(
        {"task_id": task.id}, "Choose"
    )
    run_id = question["run_id"]
    with manager.storage._get_connection() as db:
        db.execute(
            "UPDATE runtime_jobs SET started_at=? WHERE job_id=?",
            (start.isoformat(), run_id),
        )
        db.commit()
    answered = asked + timedelta(hours=3)
    monkeypatch.setattr(clarifications, "_utcnow", lambda: answered)
    engine._execute_task = AsyncMock(return_value={"status": "completed"})
    result = await engine.resume_with_clarification(task.id, "Answer")
    assert result["status"] == "completed"
    row = manager.get_runtime_job(run_id)
    assert row.waiting_seconds == 10800
    assert row.timeout_seconds == 60
    running = replace(row, status="running")
    policy = LifecyclePolicy()
    assert active_seconds(running, answered) == 20
    assert not evaluate_run_timeout(running, policy, answered + timedelta(seconds=39))
    assert next_heartbeat(running, policy, answered + timedelta(seconds=39)) == 1
    assert (
        evaluate_run_timeout(running, policy, answered + timedelta(seconds=40)).status
        == "timed_out"
    )


@pytest.mark.asyncio
async def test_mismatched_scope_stale_question_or_empty_answer_never_dispatches(
    manager: ProjectManager,
    tmp_path: Path,
) -> None:
    task = manager.create_task("Question", "Guard")
    engine = _engine(manager)
    scope = ExecutionContext(
        session_id="original",
        agent_id="operator",
        directory=str(tmp_path),
        permission_mode="read_only",
        approval_policy={"sensitive": "value"},
    )
    with execution_context_scope(scope):
        question = await engine._persist_clarification_request(
            {"task_id": task.id}, "Proceed?"
        )
    assert "sensitive" not in str(question)
    engine._execute_task = AsyncMock(return_value={"status": "completed"})
    for other in (
        replace(scope, session_id="different"),
        replace(scope, permission_mode=None),
        replace(scope, approval_policy=None),
        replace(scope, agent_id="someone"),
    ):
        with execution_context_scope(other):
            value = await engine.resume_with_clarification(
                task.id, "Proceed", answered_by="original"
            )
            assert value["status"] == "error" and "scope" in value["message"]
    with execution_context_scope(scope):
        assert (await engine.resume_with_clarification(task.id, " "))[
            "status"
        ] == "error"
        assert (
            await engine.resume_with_clarification(task.id, "x", question_id="older")
        )["status"] == "error"
        assert open_question(manager.get_task(task.id)) == question
        engine._execute_task.assert_not_awaited()
        assert (await engine.resume_with_clarification(task.id, "Proceed"))[
            "status"
        ] == "completed"
    engine._execute_task.assert_awaited_once()


@pytest.mark.asyncio
async def test_old_continuous_worker_cannot_release_an_already_resumed_turn(
    manager: ProjectManager,
) -> None:
    project = manager.create_project("P", "Review")
    task = manager.create_task("Question", "Race", project.id)
    first = _engine(manager)
    second = _engine(manager)
    ready = asyncio.Event()
    finish_notification = asyncio.Event()
    resumed = asyncio.Event()
    finish_answer = asyncio.Event()

    async def ask(*args):
        await first._persist_clarification_request({"id": task.id}, "Question")
        ready.set()
        await finish_notification.wait()
        return {"status": "waiting_input", "completion_type": "clarification_needed"}

    async def answer(*args):
        resumed.set()
        await finish_answer.wait()
        return {"status": "pending_review", "finish_status": "done"}

    first._execute_task = ask
    second._execute_task = answer
    async with asyncio.timeout(6):
        earlier = asyncio.create_task(first.start_continuous(project_id=project.id))
        await ready.wait()
        later = asyncio.create_task(second.resume_with_clarification(task.id, "Yes"))
        await resumed.wait()
        finish_notification.set()
        await earlier
        [current] = manager.runs.list()
        assert current.status == "running"
        assert manager.get_task(task.id).status == TaskStatus.RUNNING
        finish_answer.set()
        await later
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW


def test_question_and_waiting_run_roll_back_together(
    manager: ProjectManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = manager.create_task("Txn", "Fail")

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("Injected")

    monkeypatch.setattr(clarifications, "settle_attempt", broken)
    with pytest.raises(StorageError):
        clarifications.record_question(manager.storage, task.id, "Ask")
    assert not manager.runs.list()
    assert not open_question(manager.get_task(task.id))


def test_mcp_thread_preserves_execution_scope_and_disallows_conflicting_inputs(
    tmp_path: Path,
) -> None:
    registry = RunModeJobRegistry()
    scope = ExecutionContext(
        agent_id="reviewer",
        permission_mode="read_only",
        session_id="one",
        directory=str(tmp_path),
        allowed_roots=(str(tmp_path),),
    )
    seen = []
    ready = threading.Event()

    async def execute(_record):
        seen.append(get_current_execution_context())
        ready.set()
        return {"status": "completed"}

    with execution_context_scope(scope):
        registry.start_job(kind="task", runner=execute)
        child = task_scope(None, request_id="new")
        assert (
            child.allowed_roots == scope.allowed_roots
            and child.permission_mode == "read_only"
        )
        with pytest.raises(TaskScopeError):
            task_scope(None, request_id="new", session_id="two")
    assert ready.wait(timeout=3) and seen == [scope]


def test_cli_answer_uses_the_original_question_and_runs_exactly_once(
    manager: ProjectManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner
    from typer.main import get_command

    from penguin.cli import cli

    task = manager.create_task("Question", "Reply")
    question = clarifications.record_question(manager.storage, task.id, "What?")
    execute = AsyncMock(return_value={"status": "completed"})
    monkeypatch.setattr(cli, "_initialize_core_components_globally", AsyncMock())
    monkeypatch.setattr(cli, "_core", _engine(manager).core)
    monkeypatch.setattr(RunMode, "_execute_task", execute)
    command = get_command(cli.task_app)
    args = ["answer", task.id, "choice", "--question-id", question["question_id"]]
    result = CliRunner().invoke(command, args)
    assert result.exit_code == 0, (result.output, result.exception)
    assert CliRunner().invoke(command, args).exit_code == 1
    execute.assert_awaited_once()
    [entry] = manager.get_task(task.id).metadata["clarification_requests"]
    assert entry["status"] == "answered" and entry["answered_by"] == "cli"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"status": "pending_review", "finish_status": "partial"},
        {"status": "completed"},
        {
            "status": "pending_review",
            "finish_status": "done",
            "completion_type": "emergency_stop",
        },
        {"status": "pending_review", "finish_status": "done"},
        None,
    ],
)
async def test_resumed_claim_cannot_claim_missing_evidence_or_retry_after_cancellation(
    manager: ProjectManager,
    result: dict | None,
) -> None:
    task = manager.create_task("Review", "Check this")
    manager.claim_task(task.id, owner="scheduler")
    engine = _engine(manager)

    async def ask():
        await engine._persist_clarification_request({"task_id": task.id}, "Proceed?")
        return {"status": "waiting_input"}

    await execute_claim(manager, task.id, "scheduler", ask)
    engine._execute_task = AsyncMock(return_value=result)
    if result is None:
        engine._execute_task.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await engine.resume_with_clarification(task.id, "Yes")
        assert manager.get_task(task.id).status == TaskStatus.CANCELLED
        assert manager.runs.list()[0].status == "cancelled"
    else:
        manager.mark_task_execution_ready_for_review_async = AsyncMock(
            side_effect=ValidationError("Missing review evidence")
        )
        outcome = await engine.resume_with_clarification(task.id, "Yes")
        assert outcome["status"] == "failed"
        assert manager.get_task(task.id).status == TaskStatus.FAILED
        assert manager.runs.list()[0].status == "failed"
        assert manager.mark_task_execution_ready_for_review_async.await_count == int(
            result == {"status": "pending_review", "finish_status": "done"}
        )
    assert open_question(manager.get_task(task.id)) is None
    engine._execute_task.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history",
    [
        [{"status": "open", "requested_at": "bad timestamp"}],
        [{"status": "open", "phase": "invalid"}],
        [{"status": "open"}, {"status": "open"}],
        ["invalid"],
    ],
)
async def test_malformed_legacy_question_fails_closed(
    manager: ProjectManager,
    history: list,
) -> None:
    task = manager.create_task("Imported", "Awaiting a reply")
    task.metadata["clarification_requests"] = history
    assert manager.storage.update_task(task)
    engine = _engine(manager)
    engine._execute_task = AsyncMock()
    result = await engine.resume_with_clarification(task.id, "Try again")
    assert result["status"] == "error"
    assert manager.get_task(task.id).metadata["clarification_requests"] == history
    assert not manager.runs.list()
    engine._execute_task.assert_not_awaited()
