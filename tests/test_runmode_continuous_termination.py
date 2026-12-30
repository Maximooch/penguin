"""Continuous run mode stops on a stop signal and on repeated empty responses."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from penguin import run_mode as run_mode_module
from penguin.run_mode import RunMode
from tests.test_runmode_continuous_drift import DummyCore


def _run_mode(results: list[dict[str, str]]) -> RunMode:
    project_manager = MagicMock()
    project_manager.get_task_by_title = MagicMock(return_value=None)
    project_manager.get_next_task_async = AsyncMock(return_value=None)
    run_mode = RunMode(core=DummyCore(project_manager=project_manager))
    remaining = list(results)

    async def execute(*_args, **_kwargs):
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    run_mode._execute_task = AsyncMock(side_effect=execute)
    run_mode._graceful_shutdown = AsyncMock()
    run_mode._health_check = AsyncMock()
    return run_mode


@pytest.fixture(autouse=True)
def _fast_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    real_sleep = asyncio.sleep

    async def short_sleep(_seconds: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(run_mode_module.asyncio, "sleep", short_sleep)


@pytest.mark.asyncio
async def test_repeated_empty_responses_end_continuous_mode() -> None:
    empty = {
        "status": "llm_empty_response_error",
        "completion_type": "llm_empty_response_error",
    }
    run_mode = _run_mode([empty])

    await asyncio.wait_for(run_mode.start_continuous(project_id=None), timeout=5)

    assert run_mode._execute_task.await_count == RunMode.MAX_CONSECUTIVE_EMPTY_RESPONSES


@pytest.mark.asyncio
async def test_emergency_stop_ends_continuous_mode() -> None:
    run_mode = _run_mode(
        [
            {"status": "completed", "completion_type": "emergency_stop"},
            {"status": "completed", "completion_type": "user_specified"},
        ]
    )

    await asyncio.wait_for(run_mode.start_continuous(project_id=None), timeout=5)

    assert run_mode._execute_task.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["provider_error", "stopped", "budget_limited"])
async def test_a_status_that_cannot_improve_ends_continuous_mode(status: str) -> None:
    """SM-30: these fell through every branch, so the loop ran the next task at once."""
    run_mode = _run_mode([{"status": status, "completion_type": "task"}])

    await asyncio.wait_for(run_mode.start_continuous(project_id=None), timeout=5)

    assert run_mode._execute_task.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["error", "provider_recoverable_error"])
async def test_repeated_task_errors_end_continuous_mode(status: str) -> None:
    run_mode = _run_mode([{"status": status, "completion_type": "task"}])

    await asyncio.wait_for(run_mode.start_continuous(project_id=None), timeout=5)

    assert run_mode._execute_task.await_count == RunMode.MAX_CONSECUTIVE_TASK_ERRORS


@pytest.mark.asyncio
async def test_a_good_task_resets_the_error_count() -> None:
    error = {"status": "error", "completion_type": "task"}
    good = {"status": "completed", "completion_type": "task"}
    run_mode = _run_mode([error, error, good, error, error, error, error, error])

    await asyncio.wait_for(run_mode.start_continuous(project_id=None), timeout=5)

    assert run_mode._execute_task.await_count == 3 + RunMode.MAX_CONSECUTIVE_TASK_ERRORS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"status": "waiting_input", "completion_type": "task"},
        {"status": "running", "completion_type": "clarification_needed"},
        {"status": "needs_input", "completion_type": "user_specified"},
    ],
)
async def test_waiting_stops_continuous_without_another_model_call(result) -> None:
    run_mode = _run_mode([result])
    events = []
    run_mode._emit_event = AsyncMock(side_effect=events.append)
    await asyncio.wait_for(run_mode.start_continuous(), timeout=3)
    run_mode._execute_task.assert_awaited_once()
    ending = [e for e in events if e.get("status_type") == "continuous_mode_ending"]
    assert len(ending) == 1 and ending[0]["data"]["reason"] == "waiting_input"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", [None, "partial", "blocked"])
async def test_incomplete_finish_cannot_submit_or_loop(finish) -> None:
    engine = _run_mode(
        [
            {
                "status": "pending_review",
                "completion_type": "pending_review",
                "finish_status": finish,
            }
        ]
    )
    engine._get_next_task_data = AsyncMock(
        return_value={
            "name": "Check",
            "description": "Check task",
            "context": {"id": "task"},
        }
    )
    await asyncio.wait_for(engine.start_continuous(project_id="project"), timeout=3)
    engine._execute_task.assert_awaited_once()
    engine.core.project_manager.mark_task_execution_ready_for_review_async.assert_not_called()


def test_user_specified_clarification_precedes_regular_completion() -> None:
    engine = _run_mode([])
    assert (
        engine._determine_completion_type(
            "user_specified_task",
            {},
            {
                "status": "running",
                "assistant_response": "Need input NEED_USER_CLARIFICATION",
            },
        )
        == "clarification_needed"
    )
    assert (
        engine._determine_completion_type(
            "task",
            {},
            {
                "status": "provider_error",
                "assistant_response": "NEED_USER_CLARIFICATION",
            },
        )
        == "task"
    )


@pytest.mark.asyncio
async def test_one_shot_reports_pending_execution_without_approval() -> None:
    engine = _run_mode(
        [
            {
                "status": "pending_review",
                "completion_type": "pending_review",
                "finish_status": "done",
            }
        ]
    )
    events = []
    engine._emit_event = AsyncMock(side_effect=events.append)
    await engine.start("Review", "Check")
    statuses = [e.get("status_type") for e in events]
    assert "execution_pending_review" in statuses
    assert "task_completed" not in statuses and "task_pending_review" not in statuses
