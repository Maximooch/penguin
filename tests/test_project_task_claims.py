"""Concurrent project claims use the persisted dependency and owner state."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.project.claims import acquire_task, scheduled_task
from penguin.project.exceptions import StateTransitionError
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskPhase, TaskStatus
from penguin.project.workflow_orchestrator import WorkflowOrchestrator
from penguin.run_mode import RunMode

if TYPE_CHECKING:
    from pathlib import Path


def test_one_winner_across_independent_database_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workers = [ProjectManager(tmp_path) for _ in range(8)]
    task = workers[0].create_task("Concurrent", "claim a task")
    events = Mock()
    for worker in workers:
        monkeypatch.setattr(worker, "_publish_event", events)
    ready = threading.Barrier(len(workers))

    def run(index: int) -> bool:
        ready.wait(timeout=10)
        return workers[index].update_task_status(
            task.id, TaskStatus.RUNNING, user_id=f"worker-{index}"
        )

    with ThreadPoolExecutor(max_workers=len(workers)) as pool:
        results = list(pool.map(run, range(len(workers))))
    assert results.count(True) == 1
    stored = workers[0].get_task(task.id)
    assert stored.status == TaskStatus.RUNNING
    assert len(stored.transition_history) == 1
    assert stored.transition_history[-1].user_id == f"worker-{results.index(True)}"
    events.assert_called_once()


def test_dependencies_rechecked_during_claim(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Claim", "dependency race")
    upstream = manager.create_task("First", "first", project_id=project.id)
    downstream = manager.create_task(
        "Second", "second", project_id=project.id, dependencies=[upstream.id]
    )
    manager.mark_task_execution_ready_for_review(upstream.id)
    assert manager.update_task_status(upstream.id, TaskStatus.COMPLETED)
    assert manager.get_ready_tasks(project.id)[0].id == downstream.id
    assert manager.update_task_status(upstream.id, TaskStatus.ACTIVE)
    assert manager.claim_task(downstream.id, owner="stale") is None
    assert manager.get_task(downstream.id).status == TaskStatus.ACTIVE


def test_old_worker_cannot_mutate_a_reassigned_task(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Reassignment", "claim twice")
    stale = manager.get_task(task.id)
    assert manager.claim_task(task.id, owner="first")
    assert manager.release_task_claim(task.id, "first")
    assert manager.claim_task(task.id, owner="second")
    assert not manager.release_task_claim(task.id, "first", failed=True)
    assert not manager.update_task_phase(task.id, TaskPhase.TEST, claim_id="first")
    with pytest.raises(StateTransitionError, match="no longer current"):
        manager.mark_task_execution_ready_for_review(task.id, claim_id="first")
    assert not manager.storage.update_task(
        stale, expected_status=TaskStatus.ACTIVE, expected_updated_at=stale.updated_at
    )
    fresh = manager.get_task(task.id)
    assert manager.owns_task(fresh, "second")
    assert [item.to_state for item in fresh.transition_history] == [
        TaskStatus.RUNNING,
        TaskStatus.ACTIVE,
        TaskStatus.RUNNING,
    ]
    manager.mark_task_execution_ready_for_review(task.id, claim_id="second")
    assert not manager.release_task_claim(task.id, "second")
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW


def test_history_write_failure_rolls_back_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Rollback", "claim write")
    monkeypatch.setattr(
        manager.storage, "_insert_state_transition", Mock(side_effect=OSError("full"))
    )
    with pytest.raises(OSError, match="full"):
        manager.claim_task(task.id, owner="worker")
    assert manager.get_task(task.id).status == TaskStatus.ACTIVE
    assert not manager.get_task(task.id).transition_history


@pytest.mark.asyncio
async def test_two_continuous_schedulers_execute_a_selected_task_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    managers = [ProjectManager(tmp_path), ProjectManager(tmp_path)]
    project = managers[0].create_project("Competing", "two schedulers")
    task = managers[0].create_task("Once", "run once", project_id=project.id)
    engines = []
    selected = asyncio.Barrier(2)

    async def select(project_id: str):
        assert project_id == project.id
        if managers[0].get_task(task.id).status != TaskStatus.ACTIVE:
            return None
        await selected.wait()
        return task

    async def execute(*args):
        assert managers[1].get_task(task.id).status == TaskStatus.RUNNING
        return {
            "status": "pending_review", "finish_status": "done",
            "message": "done", "completion_type": "pending_review",
        }

    for manager in managers:
        monkeypatch.setattr(manager, "get_next_task_dag_async", select)
        core = Mock(project_manager=manager, emit_event=AsyncMock(), _interrupted=False)
        engine = RunMode(core=core)
        monkeypatch.setattr(engine, "_execute_task", AsyncMock(side_effect=execute))
        engines.append(engine)

    async with asyncio.timeout(5):
        await asyncio.gather(
            *(r.start_continuous(project_id=project.id, use_dag=True) for r in engines)
        )
    assert sum(r._execute_task.await_count for r in engines) == 1
    stored = managers[0].get_task(task.id)
    assert stored.status == TaskStatus.PENDING_REVIEW
    assert len(stored.execution_history) == 1


@pytest.mark.asyncio
async def test_cancellation_during_sql_claim_does_not_strand_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Cancel during claim", "claim")
    entered = threading.Event()
    release = threading.Event()
    claim = manager.claim_task

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return claim(*args, **kwargs)

    monkeypatch.setattr(manager, "claim_task", delayed)
    pending = asyncio.create_task(acquire_task(manager, task.id, "run"))
    assert await asyncio.to_thread(entered.wait, 3)
    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert manager.get_task(task.id).status == TaskStatus.ACTIVE


@pytest.mark.asyncio
async def test_losing_orchestrator_does_not_fail_the_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Lost race", "leave the winner alone")
    monkeypatch.setattr(manager, "get_next_task_async", AsyncMock(return_value=task))
    executor = Mock(execute_task=AsyncMock())
    orchestrator = WorkflowOrchestrator(manager, executor, Mock(), Mock())
    async with scheduled_task(manager, task.id) as winner:
        assert winner.acquired
        assert await orchestrator.run_next_task() is None
        assert manager.owns_task(manager.get_task(task.id), winner.owner)
        executor.execute_task.assert_not_awaited()
    assert manager.get_task(task.id).status == TaskStatus.ACTIVE
