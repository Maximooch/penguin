"""Execution and worker-side controls against real temporary project stores."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.project import ProjectManager, TaskStatus
from penguin.project.runtime_jobs import build_runtime_job_record
from penguin.run_mode import RunMode
from penguin.runtime.attempts import active_run
from penguin.runtime.execution import execute_attempt, execute_claim
from penguin.runtime.lifecycle import (
    Decision,
    LifecyclePolicy,
    evaluate_cancel_request,
    evaluate_run_staleness,
    evaluate_run_timeout,
)
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.web.routes import get_core
from penguin.web.run_routes import run_router

if TYPE_CHECKING:
    from pathlib import Path


def test_clock_decisions_require_explicit_deadlines_and_positive_owner_death() -> None:
    now = datetime(2026, 12, 20, tzinfo=timezone.utc)
    old = (now - timedelta(seconds=300)).isoformat()
    row = build_runtime_job_record(
        job_id="r",
        status="running",
        kind="task_execution",
        started_at=old,
        updated_at=old,
    )
    policy = LifecyclePolicy()
    assert not evaluate_run_timeout(row, policy, now)
    assert not evaluate_run_staleness(row, policy, now, owner_exited=False)
    assert evaluate_run_staleness(row, policy, now, owner_exited=True) == Decision(
        "stale", "owner_exited"
    )
    for heartbeat in [now.isoformat(), "invalid"]:
        assert not evaluate_run_staleness(
            replace(row, heartbeat_at=heartbeat), policy, now, owner_exited=True
        )
    limited = replace(row, timeout_seconds=300)
    assert evaluate_run_timeout(limited, policy, now).status == "timed_out"
    cancelling = replace(row, status="cancelling", cancel_requested=True)
    assert not evaluate_cancel_request(
        cancelling, policy=policy, now=now, owner_exited=False
    )
    assert (
        evaluate_cancel_request(
            cancelling, policy=policy, now=now, owner_exited=True
        ).status
        == "cancelled"
    )
    for status in (
        "completed",
        "failed",
        "waiting_input",
        "pending_review",
        "cancelled",
    ):
        record = replace(limited, status=status)
        assert not evaluate_run_timeout(record, policy, now)
        assert not evaluate_run_staleness(record, policy, now, owner_exited=True)


def test_claim_reuse_cannot_change_an_earlier_attempt(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Work", "Try twice")
    with execution_context_scope(ExecutionContext(session_id="mine", agent_id="coder")):
        manager.claim_task(task.id, owner="same-worker")
    [first] = manager.runs.list(task_id=task.id)
    assert first.session_id == "mine" and first.agent_id == "coder"
    assert first.status == "running" and first.heartbeat_at
    manager.release_task_claim(task.id, "same-worker")
    assert manager.runs.get(first.run_id).status == "cancelled"
    manager.claim_task(task.id, owner="same-worker")
    second, previous = manager.runs.list(task_id=task.id)
    assert second.parent_run_id == first.run_id
    assert second.attempt_number == 2
    assert second.session_id is None and second.agent_id is None
    manager.release_task_claim(task.id, "same-worker", failed=True)
    assert manager.runs.get(previous.run_id).status == "cancelled"
    assert manager.runs.get(second.run_id).status == "failed"
    assert manager.get_task(task.id).status == TaskStatus.FAILED


@pytest.mark.asyncio
async def test_claimed_engine_execution_reuses_one_attempt(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Workflow", "Run once")
    claim = manager.claim_task(task.id, owner="workflow")
    [run] = manager.runs.list()

    async def execute():
        assert active_run() == run.run_id
        return {"status": "pending_review", "finish_status": "done"}

    result = await execute_claim(
        manager, task.id, "workflow", lambda: execute_attempt(manager, claim, execute)
    )
    assert active_run() is None
    assert result["run_id"] == run.run_id
    assert len(manager.runs.list()) == 1
    assert manager.runs.get(run.run_id).status == "running"
    manager.mark_task_execution_ready_for_review(task.id, claim_id="workflow")
    assert manager.runs.get(run.run_id).status == "succeeded"
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "finish", "expected"),
    [
        ("completed", "done", "succeeded"),
        ("pending_review", "done", "pending_review"),
        ("completed", "partial", "failed"),
        ("provider_error", None, "failed"),
        ("waiting_input", None, "waiting_input"),
    ],
)
async def test_explicit_attempt_preserves_actual_outcome_without_approval(
    tmp_path: Path, status: str, finish: str | None, expected: str
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Attempt", "Inspect")
    execute = AsyncMock(return_value={"status": status, "finish_status": finish})
    result = await execute_attempt(manager, task, execute)
    current = manager.runs.get(result["run_id"])
    assert current.status == expected
    assert bool(current.finished_at) is (expected != "waiting_input")
    assert manager.get_task(task.id).status == TaskStatus.ACTIVE


@pytest.mark.asyncio
async def test_http_cancel_reaches_worker_and_drains_operation(tmp_path: Path) -> None:
    owner = ProjectManager(tmp_path)
    task = owner.create_task("Watch", "cancel me")
    admin = ProjectManager(tmp_path)
    started = asyncio.Event()
    drained = asyncio.Event()

    async def wait_forever():
        started.set()
        try:
            await asyncio.Future()
        finally:
            drained.set()

    pending = asyncio.create_task(
        execute_attempt(
            owner, task, wait_forever, policy=LifecyclePolicy(heartbeat_seconds=0.03)
        )
    )
    await asyncio.wait_for(started.wait(), 5)
    [run] = admin.runs.list()
    async with asyncio.timeout(5):
        while admin.runs.get(run.run_id).heartbeat_at == run.heartbeat_at:
            await asyncio.sleep(0.01)
    app = FastAPI()
    app.include_router(run_router)
    app.dependency_overrides[get_core] = lambda: SimpleNamespace(project_manager=admin)
    endpoint = f"/api/v1/runs/{run.run_id}/cancel"
    with TestClient(app) as client:
        first = client.post(endpoint).json()
        assert first["status"] == "cancelling"
        assert client.post(endpoint).json() == first
        assert client.post("/api/v1/runs/missing/cancel").status_code == 404
    result = await asyncio.wait_for(pending, 5)
    assert drained.is_set() and result["status"] == "cancelled"
    assert admin.runs.cancel(run.run_id).status == "cancelled"
    assert [event.status for event in admin.runs.events(run.run_id)] == [
        "running",
        "cancelling",
        "cancelled",
    ]


@pytest.mark.asyncio
async def test_external_task_cancellation_is_recorded_and_propagated(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Cancel", "shutdown")
    live = asyncio.Event()

    async def operation():
        live.set()
        await asyncio.Future()

    pending = asyncio.create_task(execute_attempt(manager, task, operation))
    await asyncio.wait_for(live.wait(), 3)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    [row] = manager.runs.list()
    assert row.status == "cancelled" and row.finished_at


@pytest.mark.asyncio
async def test_answer_and_reopen_form_one_generation_checked_transaction(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("P", "Test")
    task = manager.create_task("Question", "ask", project_id=project.id)
    engine = RunMode(
        core=SimpleNamespace(project_manager=manager, emit_event=AsyncMock())
    )
    engine._setup_event_handlers = lambda: None

    async def ask(*args):
        await engine._persist_clarification_request({"task_id": task.id}, "Which?")
        return {"status": "waiting_input"}

    engine._execute_task = ask
    waiting = await engine.start(task.title, context={"task_id": task.id})
    assert manager.runs.get(waiting["run_id"]).status == "waiting_input"
    assert manager.get_ready_tasks(project.id) == []
    assert manager.get_next_task(project.id) is None
    assert not manager.claim_task(task.id, owner="stranger")
    engine._execute_task = AsyncMock(return_value={"status": "completed"})
    a, b = await asyncio.gather(
        engine.resume_with_clarification(task.id, "A"),
        engine.resume_with_clarification(task.id, "B"),
    )
    assert {a["status"], b["status"]} == {"completed", "error"}
    engine._execute_task.assert_awaited_once()
    [run] = manager.runs.list()
    assert run.run_id == waiting["run_id"] and run.status == "succeeded"
    [answer] = manager.get_task(task.id).metadata["clarification_requests"]
    assert answer["status"] == "answered"
    assert (
        answer["answer"]
        == engine._execute_task.await_args.args[2]["clarification_answer"]
    )
    assert [event.status for event in manager.runs.events(run.run_id)] == [
        "running",
        "waiting_input",
        "running",
        "succeeded",
    ]


@pytest.mark.asyncio
async def test_worker_stops_before_first_tool_when_budget_has_elapsed(
    tmp_path: Path,
) -> None:
    from penguin.runtime.execution import RunStopped, observe_attempt

    manager = ProjectManager(tmp_path)
    old = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    manager.upsert_runtime_job(
        build_runtime_job_record(
            job_id="old",
            status="running",
            kind="task_execution",
            started_at=old,
            updated_at=old,
            timeout_seconds=60,
        )
    )
    work = AsyncMock()
    with pytest.raises(RunStopped, match="execution_deadline"):
        await observe_attempt(manager.storage, "old", work)
    work.assert_not_called()
    assert manager.runs.get("old").status == "timed_out"


@pytest.mark.asyncio
async def test_cancel_before_dispatch_cannot_start_or_requeue_claim(
    tmp_path: Path,
) -> None:
    from penguin.runtime.execution import RunStopped

    manager = ProjectManager(tmp_path)
    task = manager.create_task("Cancelled", "never run")
    manager.claim_task(task.id, owner="worker")
    [run] = manager.runs.list()
    assert manager.runs.cancel(run.run_id).status == "cancelling"
    work = AsyncMock()
    with pytest.raises(RunStopped, match="cancel_requested"):
        await execute_claim(manager, task.id, "worker", work)
    assert manager.release_task_claim(task.id, "worker")
    work.assert_not_called()
    assert manager.runs.get(run.run_id).status == "cancelled"
    assert manager.get_task(task.id).status == TaskStatus.CANCELLED
