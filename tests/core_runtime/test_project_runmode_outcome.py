"""Real scheduler selections reach the core facade without model output leakage."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from penguin.core_runtime.runmode_facade import RunModeCoreFacade
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskStatus
from penguin.run_mode import RunMode

if TYPE_CHECKING:
    from pathlib import Path


class Core(RunModeCoreFacade):
    def __init__(self, manager: ProjectManager) -> None:
        self.project_manager = manager
        self._handle_run_mode_event = AsyncMock()
        self._interrupted = False

    def _prepare_runmode_stream_callback(self, callback):
        return callback


@pytest.mark.asyncio
@pytest.mark.parametrize("continuous", [True, False])
async def test_selection_count_and_return_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, continuous: bool
) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project(
        "Project", "Never run this", initial_task_titles=["One", "Two"]
    )
    outsider = manager.create_task("Other project", "Never select")
    tasks = manager.get_ready_tasks(project.id)
    core = Core(manager)
    run = AsyncMock(
        return_value={
            "status": "pending_review",
            "finish_status": "done",
            "completion_type": "pending_review",
            "message": "private model text",
            "metadata": {"secret": "not public"},
            "action_results": [
                {"action": "read_file", "status": "completed", "output": "private"}
            ],
        }
    )
    monkeypatch.setattr(RunMode, "_execute_task", run)
    result = await core.start_run_mode(
        name=project.name,
        description=project.description,
        mode_type="project",
        context={"project_id": project.id},
        continuous=continuous,
    )
    n = 2 if continuous else 1
    assert [call.args[2]["id"] for call in run.await_args_list] == [
        task.id for task in tasks[:n]
    ]
    assert manager.get_task(outsider.id).status == TaskStatus.ACTIVE
    assert all(
        manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW
        for task in tasks[:n]
    )
    if not continuous:
        assert manager.get_task(tasks[1].id).status == TaskStatus.ACTIVE
    assert result["status"] == ("idle" if continuous else "pending_review")
    assert result["completion_type"] == (
        "idle_no_ready_tasks" if continuous else "pending_review"
    )
    assert result["submitted_for_review"] == n
    assert result["task_id"] == tasks[n - 1].id
    assert "private" not in str(result)
    assert core.run_mode is None and not core._runmode_active


@pytest.mark.asyncio
@pytest.mark.parametrize("continuous", [False, True])
async def test_waiting_preserves_claim_and_returns_question_only_to_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, continuous: bool
) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project(
        "Project", "Review", initial_task_titles=["Question"]
    )
    [task] = manager.list_tasks(project.id)
    core = Core(manager)

    async def ask(self, name, description, context):
        await self._persist_clarification_request(context, "Private question")
        return {
            "status": "waiting_input",
            "completion_type": "clarification_needed",
            "message": "Private question",
        }

    monkeypatch.setattr(RunMode, "_execute_task", ask)
    result = await core.start_run_mode(
        name=project.name,
        mode_type="project",
        context={"project_id": project.id},
        continuous=continuous,
    )
    assert result["status"] == "waiting_input"
    assert result["completion_type"] == "clarification_needed"
    assert result["task_id"] == task.id
    assert result["message"] == "Private question"
    assert manager.get_task(task.id).status == TaskStatus.RUNNING
    [active] = manager.runs.list()
    assert active.status == "waiting_input"
    shutdown = core._handle_run_mode_event.await_args_list[-1].args[0]
    assert shutdown["status_type"] == "shutdown_completed"
    assert "Private question" not in str(shutdown)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            {"status": "provider_error", "error": "private upstream response"},
            "provider_error",
        ),
        ({"status": "unknown"}, "incomplete"),
        ({"status": "pending_review", "finish_status": "partial"}, "incomplete"),
        ({"status": "pending_review", "finish_status": "done"}, "blocked"),
    ],
)
async def test_single_selection_reports_failure_or_insufficient_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply: dict[str, str],
    expected: str,
) -> None:
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Project", "Details")
    task = manager.create_task("Change", "A coding task", project.id, task_type="code")
    execute = AsyncMock(return_value=reply)
    monkeypatch.setattr(RunMode, "_execute_task", execute)
    result = await Core(manager).start_run_mode(
        context={"project_id": project.id},
        mode_type="project",
    )
    assert result["status"] == expected
    assert result["submitted_for_review"] == 0
    assert "private" not in str(result)
    execute.assert_awaited_once()
    assert manager.get_task(task.id).status == TaskStatus.ACTIVE


@pytest.mark.asyncio
async def test_missing_project_scope_cannot_fall_back_to_general_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ProjectManager(tmp_path)
    run = AsyncMock()
    monkeypatch.setattr(RunMode, "_execute_task", run)
    with pytest.raises(ValueError, match="project ID"):
        await Core(manager).start_run_mode(mode_type="project", continuous=True)
    run.assert_not_awaited()
