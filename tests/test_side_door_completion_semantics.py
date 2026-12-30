from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from penguin.project.models import TaskStatus
from penguin.web.routes import complete_task, execute_task_from_project
from tests.fixtures.workflow_dispatch import Dispatcher


@pytest.mark.asyncio
async def test_api_complete_task_approves_pending_review_task():
    approved_task = SimpleNamespace(
        id="task-1", title="Review Me", status=TaskStatus.COMPLETED
    )

    project_manager = MagicMock()
    project_manager.approve_task_async = AsyncMock(return_value=approved_task)

    core = SimpleNamespace(project_manager=project_manager)

    result = await complete_task("task-1", core)

    project_manager.approve_task_async.assert_awaited_once_with(
        "task-1", reviewer="api", notes="Approved via API"
    )
    project_manager.storage.update_task.assert_not_called()
    assert result["status"] == TaskStatus.COMPLETED.value
    assert result["message"] == "Task approved successfully"


@pytest.mark.asyncio
async def test_api_complete_task_rejects_non_review_ready_task(tmp_path):
    from penguin.project import ProjectManager

    project_manager = ProjectManager(tmp_path)
    task = project_manager.create_task("Not Ready", "Await review")
    core = SimpleNamespace(project_manager=project_manager)

    with pytest.raises(HTTPException, match="pending_review") as error:
        await complete_task(task.id, core)
    assert error.value.status_code == 409
    with pytest.raises(HTTPException) as missing:
        await complete_task("unknown", core)
    assert missing.value.status_code == 404


@pytest.mark.asyncio
async def test_execute_task_from_project_reports_runmode_result_without_terminal_transition():
    task = MagicMock()
    task.id = "task-1"
    task.title = "Execute Me"
    task.description = "Run through engine"
    task.project_id = "proj-1"
    task.priority = 1

    project_manager = MagicMock()
    project_manager.get_task_async = AsyncMock(return_value=task)
    project_manager.get_project_async = AsyncMock(
        return_value=SimpleNamespace(id=task.project_id, workspace_path=None)
    )

    engine = MagicMock()
    engine.run_task = AsyncMock(
        return_value={"status": "completed", "assistant_response": "ok"}
    )

    core = SimpleNamespace(project_manager=project_manager, engine=engine)

    run_mode = MagicMock()
    run_mode.start = AsyncMock(
        return_value={"status": "pending_review", "assistant_response": "ok"}
    )

    with patch("penguin.web.services.tasks.RunMode", return_value=run_mode):
        result = await execute_task_from_project("task-1", core=core)

    run_mode.start.assert_awaited_once()
    assert result["task_id"] == "task-1"
    assert result["result"]["status"] == "pending_review"


@pytest.mark.asyncio
async def test_native_verify_moves_success_to_pending_review(tmp_path):
    from penguin.orchestration.backend import WorkflowPhase
    from penguin.orchestration.phases import ITUVRunner
    from penguin.project.manager import ProjectManager
    from penguin.project.models import TaskPhase

    manager = ProjectManager(tmp_path)
    task = manager.create_task("Review me", "Verify the workflow boundary")
    engine = SimpleNamespace(
        run_task=AsyncMock(
            return_value={"status": "completed", "finish_status": "done"}
        )
    )
    dispatcher = Dispatcher()
    runner = ITUVRunner(manager, engine, dispatcher, task.id, "workflow")
    await runner.claim()
    evidence = {}
    for phase in (WorkflowPhase.IMPLEMENT, WorkflowPhase.TEST, WorkflowPhase.USE):
        evidence[phase.value] = await runner.execute(phase, evidence)
    assert dispatcher.tests == 1
    evidence["verify"] = await runner.execute(WorkflowPhase.VERIFY, evidence)
    assert evidence["verify"]["review_required"]
    assert manager.get_task(task.id).status == TaskStatus.RUNNING
    await runner.submit(evidence)
    stored = manager.get_task(task.id)
    assert stored.status == TaskStatus.PENDING_REVIEW
    assert stored.phase == TaskPhase.DONE
    assert stored.execution_history[-1].executor_id == "ituv"


@pytest.mark.asyncio
async def test_native_verify_rejects_unrecorded_success(tmp_path):
    from penguin.orchestration.backend import WorkflowPhase
    from penguin.orchestration.phases import ITUVRunner
    from penguin.project.exceptions import ValidationError
    from penguin.project.manager import ProjectManager
    from penguin.project.models import TaskPhase

    manager = ProjectManager(tmp_path)
    task = manager.create_task("Review me", "Require persisted test evidence")
    assert manager.claim_task(task.id, owner="workflow")
    runner = ITUVRunner(manager, None, None, task.id, "workflow")
    for phase in (TaskPhase.IMPLEMENT, TaskPhase.TEST, TaskPhase.USE):
        assert manager.update_task_phase(task.id, phase, claim_id="workflow")
    forged = {
        "implement": {"finished": True, "criteria_count": 0},
        "test": {"executed": 1, "passed": True, "criteria_count": 0},
        "use": {"applicable": False, "steps": 0},
    }
    with pytest.raises(ValidationError, match="Missing passing test evidence"):
        await runner.execute(WorkflowPhase.VERIFY, forged)
    assert manager.get_task(task.id).status != TaskStatus.PENDING_REVIEW
