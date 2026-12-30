"""Monotonic live time, persisted attempt limits, and clarification handoffs."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.project.exceptions import ValidationError
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskStatus
from penguin.run_mode import RunMode
from penguin.runtime import execution
from penguin.runtime.lifecycle import Decision, LifecyclePolicy, evaluate_run_timeout
from penguin.runtime.time_limits import (
    MAX_MINUTES,
    InvocationExpired,
    invocation,
    remaining_seconds,
)

if TYPE_CHECKING:
    from pathlib import Path


def _run(manager: ProjectManager, minutes: int | None = None) -> RunMode:
    core = SimpleNamespace(project_manager=manager, emit_ui_event=AsyncMock())
    return RunMode(core=core, time_limit=minutes, event_callback=AsyncMock())


@pytest.mark.parametrize("invalid", [True, False, 0, -1, 1.1, "2", MAX_MINUTES + 1])
def test_invalid_minutes_fail_before_writes(tmp_path: Path, invalid: Any) -> None:
    manager = ProjectManager(tmp_path)
    with pytest.raises(ValidationError):
        _run(manager, invalid)
    with pytest.raises(ValidationError):
        manager.create_project("Invalid", "", budget_minutes=invalid)
    with pytest.raises(ValidationError):
        manager.create_task("Invalid", "No", budget_minutes=invalid)
    assert not manager.list_projects() and not manager.list_tasks()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("explicit", "project", "task", "expected"),
    [
        (None, None, None, None),
        (5, 3, 2, 120),
        (2, 5, 4, 120),
        (4, 1, 3, 60),
        (None, 2, None, 120),
        (5, None, None, 300),
    ],
)
async def test_shortest_budget_persists_through_a_question(
    tmp_path: Path,
    explicit: int | None,
    project: int | None,
    task: int | None,
    expected: int | None,
) -> None:
    manager = ProjectManager(tmp_path)
    target = manager.create_project("Project", "", budget_minutes=project)
    item = manager.create_task("Plan", "Ask", project_id=target.id, budget_minutes=task)
    run = _run(manager, explicit)

    async def ask(name, description, context):
        await run._persist_clarification_request(context, "Which client?")
        return {"status": "waiting_input", "completion_type": "clarification_needed"}

    run._execute_task = ask
    waiting = await run.start(item.title, context={"task_id": item.id})
    assert waiting["status"] == "waiting_input"
    run_id = waiting["run_id"]
    suspended = manager.get_runtime_job(run_id)
    assert suspended.timeout_seconds == expected
    assert remaining_seconds() is None

    resumed = _run(manager)
    resumed._execute_task = AsyncMock(return_value={"status": "completed"})
    result = await resumed.resume_with_clarification(item.id, "Linux")
    assert result["status"] == "completed"
    assert manager.get_runtime_job(run_id).timeout_seconds == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("continuous", [True, False])
async def test_limit_cancels_and_drains_an_in_flight_worker(
    tmp_path: Path, continuous: bool
) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Project", "", initial_task_titles=["One", "Two"])
    task = manager.get_ready_tasks(project.id)[0]
    run = _run(manager)
    run.time_limit = timedelta(milliseconds=300)
    calls = []

    async def blocked(name, *args):
        calls.append(name)
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            calls.append("drained")

    run._execute_task = blocked
    request = (
        run.start_continuous(project_id=project.id)
        if continuous
        else run.start(task.title, context={"task_id": task.id})
    )
    outcome = await asyncio.wait_for(request, timeout=5)
    assert outcome["status"] == "stopped"
    assert outcome["completion_type"] == "time_limit_reached"
    assert calls == ["One", "drained"]
    [attempt] = manager.runs.list()
    assert attempt.status == "timed_out"
    # A timed-out scheduler claim must not be retried automatically. A
    # one-shot run only records an attempt and never changes task ownership.
    expected = TaskStatus.FAILED if continuous else TaskStatus.ACTIVE
    assert manager.get_task(task.id).status == expected
    assert not run.continuous_mode and remaining_seconds() is None
    events = [
        call.args[0].get("status_type") for call in run.event_callback.await_args_list
    ]
    assert "time_limit_reached" in events


@pytest.mark.asyncio
async def test_live_limit_also_bounds_retry_backoff(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Project", "", initial_task_titles=["One"])
    run = _run(manager)
    run.time_limit = timedelta(milliseconds=300)
    run._execute_task = AsyncMock(return_value={"status": "llm_empty_response_error"})
    result = await asyncio.wait_for(run.start_continuous(project_id=project.id), 5)
    assert result["reason"] == "time_limit_reached"
    run._execute_task.assert_awaited_once()


@pytest.mark.asyncio
async def test_external_cancel_and_provider_timeout_are_not_local_expiry() -> None:
    async def cancelled():
        async with invocation(None, None, timedelta(minutes=1)):
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await cancelled()
    with pytest.raises(TimeoutError, match="upstream") as caught:
        async with invocation(None, None, timedelta(minutes=1)):
            raise TimeoutError("upstream")
    assert not isinstance(caught.value, InvocationExpired)
    assert remaining_seconds() is None


@pytest.mark.asyncio
async def test_project_invocation_and_sibling_have_independent_clocks(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Project", "", budget_minutes=1)
    ready = asyncio.Event()
    finished = asyncio.Event()

    async def limited():
        async with invocation(manager, project.id, timedelta(minutes=2)) as limit:
            assert limit.source == "project_budget_reached"
            assert 50 <= remaining_seconds() <= 60
            ready.set()
            await finished.wait()

    other = asyncio.create_task(limited())
    await asyncio.wait_for(ready.wait(), 5)
    assert remaining_seconds() is None
    finished.set()
    await other


def test_live_attempt_clock_ignores_wall_time_jumps_after_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Task", "", budget_minutes=5)
    manager.claim_task(task.id, owner="worker")
    [row] = manager.runs.list()
    run = manager.get_runtime_job(row.run_id)
    started = datetime.fromisoformat(run.started_at)
    time = Mock(return_value=123.0)
    wall = Mock()
    wall.now.return_value = started
    monkeypatch.setattr(execution, "monotonic", time)
    monkeypatch.setattr(execution, "datetime", wall)
    policy = LifecyclePolicy(timeout_seconds=10, heartbeat_seconds=4)
    sample = execution._Observation()

    def checkpoint():
        return execution._checkpoint(manager.storage, row.run_id, policy, sample)

    assert checkpoint() == 4
    wall.now.return_value = started + timedelta(days=2)
    time.return_value += 9
    assert checkpoint() == 1
    wall.now.return_value = started - timedelta(days=2)
    time.return_value += 1
    assert checkpoint() == Decision("timed_out", "execution_deadline")
    assert evaluate_run_timeout(run, policy, started + timedelta(seconds=10))


@pytest.mark.asyncio
async def test_http_sync_is_bounded_and_continuous_delegates_to_runmode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException
    from pydantic import ValidationError as SchemaError

    from penguin.project.claims import FirstTask
    from penguin.web.routes import TaskRequest, execute_task_sync
    from penguin.web.services import task_execution

    for minutes in (True, 0, 2.5, "3", MAX_MINUTES + 1):
        with pytest.raises(SchemaError):
            TaskRequest(name="Plan", time_limit=minutes)
    request = TaskRequest(name="Plan", time_limit=1)
    with pytest.raises(HTTPException) as unavailable:
        await execute_task_sync(request, core=SimpleNamespace())
    assert unavailable.value.status_code == 503

    stopped = asyncio.Event()

    async def blocked(**kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    core = SimpleNamespace(
        engine=SimpleNamespace(
            run_task=AsyncMock(side_effect=blocked),
            default_agent_id="default",
            get_conversation_manager=lambda actor: SimpleNamespace(
                conversation=SimpleNamespace(session=SimpleNamespace(id="scratch"))
            ),
            prime_scoped_conversation_manager=Mock(),
        ),
        start_run_mode=AsyncMock(return_value={"status": "idle"}),
    )
    monkeypatch.setattr(
        task_execution, "timedelta", lambda **kw: timedelta(milliseconds=50)
    )
    result = await asyncio.wait_for(execute_task_sync(request, core=core), 3)
    assert result["completion_type"] == "time_limit_reached" and stopped.is_set()
    repeat = request.model_copy(update={"continuous": True})
    assert (await execute_task_sync(repeat, core=core))["status"] == "idle"
    core.start_run_mode.assert_awaited_once_with(
        name="Plan",
        description=None,
        continuous=True,
        time_limit=1,
        first_task=FirstTask(None, None, None),
    )
    core.engine.run_task.assert_awaited_once()


@pytest.mark.asyncio
async def test_structured_deadline_overrides_stale_cli_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import typer

    from penguin.cli import cli

    core = SimpleNamespace(
        start_run_mode=AsyncMock(
            return_value={"status": "stopped", "completion_type": "time_limit_reached"}
        ),
        current_runmode_status_summary="Run completed",
    )
    console = Mock()
    monkeypatch.setattr(cli, "console", console)
    monkeypatch.setattr(cli, "_core", core)
    with pytest.raises(typer.Exit) as stopped:
        await cli._handle_run_mode("Task", continuous=True, time_limit=1)
    assert stopped.value.exit_code == 1
    printed = " ".join(str(call.args[0]) for call in console.print.call_args_list)
    assert "time_limit_reached" in printed and "Run completed" not in printed
