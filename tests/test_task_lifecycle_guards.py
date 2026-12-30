"""State and execution guards across the model, manager, scheduler and RunMode."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from penguin.project import ProjectManager, TaskStatus
from penguin.project.exceptions import StateTransitionError
from penguin.project.models import TaskPhase
from penguin.run_mode import RunMode
from penguin.runtime.execution import execute_attempt

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def manager(tmp_path: Path) -> ProjectManager:
    return ProjectManager(tmp_path)


def test_coupled_phase_progression_rejects_shortcuts_without_partial_state(
    manager: ProjectManager,
) -> None:
    task = manager.create_task("Phases", "Review")
    assert task.advance_phase()
    assert (task.status, task.phase) == (TaskStatus.RUNNING, TaskPhase.IMPLEMENT)
    before = task.to_dict()
    with pytest.raises(StateTransitionError):
        task.set_phase(TaskPhase.VERIFY)
    with pytest.raises(StateTransitionError):
        task.phase = TaskPhase.DONE
    with pytest.raises(StateTransitionError):
        task.status = TaskStatus.COMPLETED
    with pytest.raises(StateTransitionError):
        task.approve("api")
    task.set_phase(TaskPhase.IMPLEMENT)
    assert task.to_dict() == before
    task.set_phase(TaskPhase.TEST)
    task.recipe = "check"
    with pytest.raises(StateTransitionError):
        task.set_phase(TaskPhase.VERIFY)
    assert task.advance_phase() and task.phase == TaskPhase.USE
    assert task.advance_phase() and task.phase == TaskPhase.VERIFY
    before = task.to_dict()
    with pytest.raises(StateTransitionError):
        task.advance_phase()
    assert task.to_dict() == before
    task.mark_pending_review("Checked")
    assert not task.advance_phase()
    with pytest.raises(StateTransitionError):
        task.set_phase(TaskPhase.IMPLEMENT)
    task.approve("human")
    assert task.phase == TaskPhase.DONE and task.status == TaskStatus.COMPLETED
    assert task.transition_to(TaskStatus.ACTIVE)
    assert task.phase == TaskPhase.PENDING


@pytest.mark.parametrize(
    "target", [TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.ACTIVE]
)
def test_rejected_review_never_retains_done(
    manager: ProjectManager, target: TaskStatus
) -> None:
    task = manager.create_task("Review task", "Check result")
    reviewed = manager.mark_task_execution_ready_for_review(task.id)
    assert reviewed.transition_to(target)
    assert reviewed.phase != TaskPhase.DONE


def test_wrong_worker_or_generation_cannot_modify_claim(
    manager: ProjectManager,
) -> None:
    task = manager.create_task("Phase owner", "One worker")
    current = manager.claim_task(task.id, owner="worker")
    assert current.phase == manager.get_task(task.id).phase == TaskPhase.IMPLEMENT
    with pytest.raises(StateTransitionError, match="current task owner"):
        manager.update_task_phase(task.id, TaskPhase.TEST)
    with pytest.raises(StateTransitionError, match="current task owner"):
        manager.update_task_status(task.id, TaskStatus.ACTIVE, user_id="worker")
    assert not manager.update_task_phase(
        task.id, TaskPhase.TEST, claim_id="worker", expected_updated_at=task.updated_at
    )
    assert manager.update_task_phase(task.id, TaskPhase.TEST, claim_id="worker")
    assert manager.release_task_claim(task.id, "worker")
    assert manager.get_task(task.id).phase == TaskPhase.PENDING


@pytest.mark.asyncio
async def test_blocked_task_cannot_be_selected_claimed_executed_or_submitted(
    manager: ProjectManager,
) -> None:
    project = manager.create_project("Project", "Project")
    task = manager.create_task("Work", "Review", project.id)
    assert manager.update_task_phase(task.id, TaskPhase.BLOCKED)
    blocked = manager.get_task(task.id)
    assert manager.get_ready_tasks(project.id) == []
    assert manager.get_next_task(project.id) is None
    assert not manager.claim_task(task.id, owner="scheduler")
    assert not manager.update_task_status(task.id, TaskStatus.RUNNING)
    with pytest.raises(StateTransitionError):
        manager.mark_task_execution_ready_for_review(task.id)
    execute = AsyncMock()
    assert (await execute_attempt(manager, blocked, execute))["status"] == "error"
    execute.assert_not_awaited()
    assert manager.runs.list() == []
    assert manager.update_task_phase(task.id, TaskPhase.PENDING)
    assert manager.claim_task(task.id, owner="scheduler")


@pytest.mark.asyncio
async def test_task_identity_and_worker_ownership_checked_before_runmode(
    manager: ProjectManager,
) -> None:
    project = manager.create_project("Main", "Main")
    task = manager.create_task("Work", "Review", project.id)
    run_mode = RunMode(
        core=SimpleNamespace(project_manager=manager, emit_event=AsyncMock())
    )
    run_mode._setup_event_handlers = lambda: None
    run_mode._execute_task = AsyncMock()
    wrong = await run_mode.start(
        task.title, context={"task_id": task.id, "project_id": "other"}
    )
    assert wrong["status"] == "error"
    manager.claim_task(task.id, owner="worker")
    busy = await run_mode.start(task.title, context={"task_id": task.id})
    assert busy["status"] == "error"
    run_mode._execute_task.assert_not_awaited()
    assert len(manager.runs.list()) == 1


@pytest.mark.asyncio
async def test_task_claim_cannot_overlap_one_shot(manager: ProjectManager) -> None:
    task = manager.create_task("Worker", "Only once")
    started = asyncio.Event()
    release = asyncio.Event()

    async def execute():
        started.set()
        await release.wait()
        return {"status": "completed"}

    pending = asyncio.create_task(execute_attempt(manager, task, execute))
    await asyncio.wait_for(started.wait(), 3)
    try:
        assert not manager.claim_task(task.id, owner="other")
        with pytest.raises(StateTransitionError, match="active Run"):
            manager.mark_task_execution_ready_for_review(task.id)
        never = AsyncMock()
        assert (await execute_attempt(manager, task, never))["status"] == "error"
        never.assert_not_awaited()
    finally:
        release.set()
        await pending
    assert manager.claim_task(task.id, owner="after")


def test_approval_checks_version_and_preserves_existing_review(
    manager: ProjectManager,
) -> None:
    task = manager.create_task("Approval", "Read")
    with pytest.raises(StateTransitionError):
        manager.storage.update_task(
            replace(task, status=TaskStatus.COMPLETED, phase=TaskPhase.DONE)
        )
    reviewed = manager.mark_task_execution_ready_for_review(task.id)
    with pytest.raises(StateTransitionError, match="changed"):
        manager.approve_task(task.id, "stale", expected_updated_at=task.updated_at)
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW
    manager.approve_task(
        task.id, "alice", "Looks good", expected_updated_at=reviewed.updated_at
    )
    second = manager.approve_task(task.id, "bob", "Should not replace")
    assert second.reviewed_by == "alice"
    assert second.review_notes == "Looks good"
    assert second.status == TaskStatus.COMPLETED and second.phase == TaskPhase.DONE
    assert second.transition_history[-1].user_id == "alice"
    assert (
        len(
            [t for t in second.transition_history if t.to_state == TaskStatus.COMPLETED]
        )
        == 1
    )
