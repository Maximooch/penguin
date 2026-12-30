"""Native workflow evidence, pause, restart and cancellation invariants."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from penguin.orchestration.backend import WorkflowPhase, WorkflowStatus
from penguin.orchestration.config import OrchestrationConfig
from penguin.orchestration.native import NativeBackend
from penguin.orchestration.native_owner import native_owner, owner_has_exited
from penguin.orchestration.state import WorkflowState
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskPhase, TaskStatus
from penguin.tools.process_runtime import ProcessRuntime
from penguin.tools.process_tools import ProcessTools


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    manager = ProjectManager(tmp_path)
    task = manager.create_task(
        "Implement", "Do the work", acceptance_criteria=["Ready"]
    )
    engine = SimpleNamespace(
        run_task=AsyncMock(
            return_value={"status": "pending_review", "finish_status": "done"}
        )
    )
    process = ProcessTools(ProcessRuntime(log_dir=tmp_path / "logs"))

    async def dispatch(name, arguments, context):
        return await asyncio.to_thread(process.execute, name, arguments, context)

    tools = SimpleNamespace(execute_tool_async=AsyncMock(side_effect=dispatch))
    core = SimpleNamespace(project_manager=manager, engine=engine, tool_manager=tools)
    backend = NativeBackend(OrchestrationConfig(), tmp_path / "workflows.db")
    backend.set_core(core)
    (tmp_path / "test_example.py").write_text("def test_example(): assert True")
    try:
        yield backend, core, task.id
    finally:
        process.close()


async def run(backend, task_id):
    workflow_id = await backend.start_workflow(task_id)
    await asyncio.wait_for(backend._active_workflows[workflow_id], timeout=15)
    return await backend.get_workflow_result(workflow_id)


@pytest.mark.asyncio
async def test_real_test_and_usage_gates_stop_at_review(runtime, monkeypatch):
    backend, core, task_id = runtime
    task = core.project_manager.get_task(task_id)
    task.recipe = "smoke"
    core.project_manager.storage.update_task(task)
    monkeypatch.setattr(
        core.project_manager,
        "resolve_task_recipe_async",
        AsyncMock(return_value={"name": "smoke", "steps": [{"shell": "echo ok"}]}),
    )
    result = await run(backend, task_id)
    assert result.status == WorkflowStatus.COMPLETED, result
    assert len(result.phase_results) == 4
    assert result.artifacts["test"]["executed"] == 1
    assert result.artifacts["use"] == {"applicable": True, "steps": 1, "passed": True}
    assert result.artifacts["verify"]["review_required"]
    assert "echo ok" not in str(result.artifacts)
    task = core.project_manager.get_task(task_id)
    assert task.status == TaskStatus.PENDING_REVIEW
    assert task.phase == TaskPhase.DONE
    assert len(task.execution_history) == 1
    assert not await backend.cancel_workflow(result.workflow_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"status": "implicit_completion"},
        {"status": "error"},
        {"status": "pending_review", "finish_status": "blocked"},
        {"status": "pending_review", "finish_status": "partial"},
        {"status": "completed", "finish_status": "done", "error": "partial"},
    ],
)
async def test_no_success_or_retry_for_unfinished_engine(runtime, response):
    backend, core, task_id = runtime
    core.engine.run_task.return_value = response
    result = await run(backend, task_id)
    assert result.status == WorkflowStatus.FAILED
    assert result.phase_results[0].phase == WorkflowPhase.IMPLEMENT
    assert result.phase_results[0].success is False
    core.engine.run_task.assert_awaited_once()
    core.tool_manager.execute_tool_async.assert_not_called()
    assert core.project_manager.get_task(task_id).status == TaskStatus.FAILED


@pytest.mark.asyncio
async def test_missing_engine_rejects_before_claim(runtime):
    backend, core, task_id = runtime
    core.engine = None
    result = await run(backend, task_id)
    assert result.status == WorkflowStatus.FAILED
    assert "engine" in result.error_message
    assert core.project_manager.get_task(task_id).status == TaskStatus.ACTIVE


@pytest.mark.asyncio
async def test_approval_denial_or_forged_exit_cannot_reach_use(runtime):
    backend, core, task_id = runtime
    core.tool_manager.execute_tool_async.side_effect = None
    core.tool_manager.execute_tool_async.return_value = "approval required"
    result = await run(backend, task_id)
    assert result.status == WorkflowStatus.FAILED
    assert result.phase_results[-1].phase == WorkflowPhase.TEST
    assert core.project_manager.get_task(task_id).status == TaskStatus.FAILED


@pytest.mark.asyncio
async def test_pause_during_phase_then_cancel_releases_only_current_claim(runtime):
    backend, core, task_id = runtime
    entered, finish = asyncio.Event(), asyncio.Event()

    async def implementation(**kwargs):
        entered.set()
        await finish.wait()
        return {"status": "pending_review", "finish_status": "done"}

    core.engine.run_task.side_effect = implementation
    first = await backend.start_workflow(task_id)
    await asyncio.wait_for(entered.wait(), timeout=3)
    other = await run(backend, task_id)
    assert other.status == WorkflowStatus.FAILED
    assert core.project_manager.owns_task(core.project_manager.get_task(task_id), first)
    assert await backend.pause_workflow(first)
    finish.set()
    async with asyncio.timeout(3):
        while not backend.storage.get_state(first).phase_results:
            await asyncio.sleep(0)
    assert (await backend.get_workflow_status(first)).status == WorkflowStatus.PAUSED
    assert await backend.cancel_workflow(first)
    assert (await backend.get_workflow_result(first)).status == WorkflowStatus.CANCELLED
    assert not backend._active_workflows
    assert core.project_manager.get_task(task_id).status == TaskStatus.ACTIVE
    assert core.project_manager.get_task(task_id).phase == TaskPhase.PENDING
    core.engine.run_task.assert_awaited_once()
    core.tool_manager.execute_tool_async.assert_not_called()


@pytest.mark.asyncio
async def test_no_recipe_and_submission_failure(runtime, monkeypatch):
    backend, core, task_id = runtime
    monkeypatch.setattr(
        core.project_manager,
        "mark_task_execution_ready_for_review_async",
        AsyncMock(side_effect=OSError("disk unavailable")),
    )
    result = await run(backend, task_id)
    assert result.status == WorkflowStatus.FAILED
    assert result.artifacts["use"] == {"applicable": False, "steps": 0}
    assert result.error_message == "Workflow failed (OSError)"
    assert core.project_manager.get_task(task_id).status == TaskStatus.FAILED


@pytest.mark.asyncio
async def test_stale_save_never_revives_terminal_run(runtime):
    backend, _, task_id = runtime
    workflow_id = await backend.start_workflow(task_id)
    stale = backend.storage.get_state(workflow_id)
    assert await backend.cancel_workflow(workflow_id)
    backend.storage.save_state(stale)
    assert (
        await backend.get_workflow_status(workflow_id)
    ).status == WorkflowStatus.CANCELLED


def test_restart_reconciles_only_confirmed_local_dead_owners(runtime, monkeypatch):
    backend, core, task_id = runtime
    manager = core.project_manager
    manager.claim_task(task_id, owner="lost")
    for name, owner in [
        ("lost", {**native_owner(), "pid": 123}),
        ("live", native_owner()),
        ("unknown", None),
    ]:
        backend.storage.save_state(
            WorkflowState(
                workflow_id=name,
                task_id=task_id,
                status=WorkflowStatus.PAUSED,
                config={"native_owner": owner},
            )
        )
    assert not owner_has_exited({"scope": "elsewhere", "pid": 123})
    assert not owner_has_exited({"scope": native_owner()["scope"], "pid": os.getpid()})
    monkeypatch.setattr(
        "penguin.orchestration.native.owner_has_exited",
        lambda owner: bool(owner and owner.get("pid") == 123),
    )
    restored = NativeBackend(backend.config, backend.storage.db_path)
    restored.set_core(core)
    assert restored.storage.get_state("lost").status == WorkflowStatus.FAILED
    assert restored.storage.get_state("live").status == WorkflowStatus.PAUSED
    assert restored.storage.get_state("unknown").status == WorkflowStatus.PAUSED
    assert manager.get_task(task_id).status == TaskStatus.ACTIVE


def test_backend_cache_respects_each_workspace(tmp_path):
    from penguin.orchestration.config import get_backend, reset_backend

    a, b = tmp_path / "team-one", tmp_path / "team-two"
    a.mkdir()
    b.mkdir()
    try:
        first = get_backend(OrchestrationConfig(), a)
        second = get_backend(workspace_path=b)
        assert first is not second
        assert get_backend(workspace_path=a) is first
        assert first.storage.db_path.parent == a
        assert second.storage.db_path.parent == b
    finally:
        reset_backend()
