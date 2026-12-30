"""Exercise real worker-bound activities without credentials or a Temporal server."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from penguin.orchestration.backend import WorkflowPhase as PublicPhase, WorkflowStatus
from penguin.orchestration.config import OrchestrationConfig
from penguin.orchestration.state import WorkflowState
from penguin.orchestration.temporal import (
    backend as temporal_backend,
    worker as temporal_worker,
)
from penguin.orchestration.temporal.activities import PhaseInput, WorkflowActivities
from penguin.orchestration.temporal.workflows import (
    ITUVWorkflow,
    ITUVWorkflowInput,
    ITUVWorkflowResult,
    WorkflowPhase,
)
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskStatus
from penguin.tools.process_runtime import ProcessRuntime
from penguin.tools.process_tools import ProcessTools


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Example", "Run one implementation")
    engine = SimpleNamespace(
        run_task=AsyncMock(
            return_value={"status": "pending_review", "finish_status": "done"}
        )
    )
    process = ProcessTools(ProcessRuntime(log_dir=tmp_path / "logs"))

    async def execute(name, arguments, context):
        return await asyncio.to_thread(process.execute, name, arguments, context)

    tools = SimpleNamespace(execute_tool_async=AsyncMock(side_effect=execute))
    core = SimpleNamespace(engine=engine, project_manager=manager, tool_manager=tools)
    (tmp_path / "test_one.py").write_text("def test_one(): assert 2 + 2 == 4")
    bound = WorkflowActivities(core)
    flow = ITUVWorkflow()
    calls = []

    async def dispatch(fn, request, seconds):
        calls.append(fn.__name__)
        async with asyncio.timeout(seconds):
            return await getattr(bound, fn.__name__)(request)

    monkeypatch.setattr(flow, "_id", lambda: "ituv-worker")
    monkeypatch.setattr(flow, "_now", lambda: "2026-12-01T12:00:00")
    monkeypatch.setattr(flow, "_invoke", dispatch)
    try:
        yield core, flow, task.id, calls
    finally:
        process.close()


@pytest.mark.asyncio
async def test_worker_executes_real_checks_and_submits_once(worker):
    core, flow, task_id, calls = worker
    result = await flow.run(ITUVWorkflowInput(task_id))
    assert result.success, result
    assert result.phase == WorkflowPhase.COMPLETED
    assert result.artifacts["test"]["executed"] == 1
    assert len(result.phase_results) == 4
    assert calls == [
        "implement_activity",
        "test_activity",
        "use_activity",
        "verify_activity",
        "submit_activity",
    ]
    await flow.pause()
    await flow.cancel()
    assert flow.get_status()["phase"] == "completed"
    assert not flow.get_status()["cancelled"]
    assert core.project_manager.get_task(task_id).status == TaskStatus.PENDING_REVIEW
    core.engine.run_task.assert_awaited_once()


@pytest.mark.asyncio
async def test_unbound_activities_fail_closed():
    request = PhaseInput("worker", "task", None, None, {})
    for activity in WorkflowActivities(None).registered():
        result = await activity(request)
        assert not result.success
        assert "project manager" in result.error_message


@pytest.mark.asyncio
async def test_replayed_implementation_does_not_redispatch(worker):
    core, _, task_id, _ = worker
    activities = WorkflowActivities(core)
    request = PhaseInput("owner", task_id, None, None, {})
    assert (await activities.implement_activity(request)).success
    assert not (await activities.implement_activity(request)).success
    assert not (await activities.verify_activity(request)).success
    assert not (await activities.submit_activity(request)).success
    assert core.project_manager.owns_task(
        core.project_manager.get_task(task_id), "owner"
    )
    core.engine.run_task.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancellation_during_implementation_requeues_at_boundary(worker):
    core, flow, task_id, calls = worker

    async def cancel_while_running(**kwargs):
        await flow.cancel()
        return {"status": "pending_review", "finish_status": "done"}

    core.engine.run_task.side_effect = cancel_while_running
    result = await flow.run(ITUVWorkflowInput(task_id))
    assert result.phase == WorkflowPhase.CANCELLED
    assert calls == ["implement_activity", "release_activity"]
    assert core.project_manager.get_task(task_id).status == TaskStatus.ACTIVE


@pytest.mark.asyncio
async def test_activity_exception_settles_current_claim_once(worker, monkeypatch):
    core, flow, task_id, calls = worker
    invoke = flow._invoke

    async def fail(fn, request, seconds):
        if fn.__name__ == "test_activity":
            raise TimeoutError("private details")
        return await invoke(fn, request, seconds)

    monkeypatch.setattr(flow, "_invoke", fail)
    result = await flow.run(ITUVWorkflowInput(task_id))
    assert result.phase == WorkflowPhase.FAILED
    assert "private details" not in result.error_message
    assert calls == ["implement_activity", "release_activity"]
    assert core.project_manager.get_task(task_id).status == TaskStatus.FAILED


@pytest.mark.asyncio
async def test_worker_failure_is_observable_and_drains_on_stop(worker, monkeypatch):
    core, _, _, _ = worker
    started = asyncio.Event()
    stopped = asyncio.Event()

    class Registered:
        def __init__(self, client, *, activities, **kwargs):
            assert all(fn.__self__.core is core for fn in activities)

        async def run(self):
            started.set()
            await stopped.wait()

        async def shutdown(self):
            stopped.set()

    monkeypatch.setattr(temporal_worker, "TEMPORAL_AVAILABLE", True)
    monkeypatch.setattr(temporal_worker, "Worker", Registered)
    controller = temporal_worker.ITUVWorker(object(), core=core)
    task = asyncio.create_task(controller.start())
    await asyncio.wait_for(started.wait(), 2)
    await controller.stop()
    await asyncio.wait_for(task, 2)
    assert not controller.running


@pytest.mark.asyncio
async def test_temporal_projection_preserves_cancellation_and_phases(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(temporal_backend, "TEMPORAL_AVAILABLE", True)
    backend = temporal_backend.TemporalBackend(
        OrchestrationConfig(), tmp_path / "state.db"
    )
    backend.storage.save_state(
        WorkflowState(
            workflow_id="id",
            task_id="task",
            status=WorkflowStatus.RUNNING,
            started_at=datetime.utcnow(),
        )
    )
    result = ITUVWorkflowResult(
        False,
        WorkflowPhase.CANCELLED,
        [
            {
                "phase": "implement",
                "success": True,
                "artifacts": {"finished": True},
                "started_at": "2026-01-01T00:00:00",
                "completed_at": "2026-01-01T00:00:01",
            }
        ],
        {},
        "Workflow cancelled",
    )
    handle = SimpleNamespace(signal=AsyncMock(), result=AsyncMock(return_value=result))
    client = SimpleNamespace(
        get_workflow_handle=lambda _: handle,
        get_workflow_handle_for=lambda *args: handle,
    )
    backend._client = client
    assert await backend.cancel_workflow("id")
    assert backend.storage.get_state("id").status == WorkflowStatus.RUNNING
    completed = await backend.get_workflow_result("id")
    assert completed.status == WorkflowStatus.CANCELLED
    assert completed.phase_results[0].phase == PublicPhase.IMPLEMENT
    assert not await backend.cancel_workflow("id")
    handle.signal.assert_awaited_once()


@pytest.mark.asyncio
async def test_temporal_sdk_sandbox_registration_and_serialization(monkeypatch):
    pytest.importorskip("temporalio")
    from temporalio import activity, workflow
    from temporalio.converter import DataConverter
    from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

    # Pytest prepends the checkout's parent to sys.path for test collection.
    # Re-import the installed package as the worker does. The checkout-level
    # __init__.py is a separate compatibility module, absent from the wheel.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    registered = WorkflowActivities(None).registered()
    names = [activity._Definition.must_from_callable(fn).name for fn in registered]
    assert len(set(names)) == 6
    definition = workflow._Definition.must_from_class(ITUVWorkflow)
    SandboxedWorkflowRunner().prepare_workflow(definition)
    converter = DataConverter.default
    original = ITUVWorkflowResult(True, WorkflowPhase.COMPLETED, [], {})
    payloads = await converter.encode([original])
    [restored] = await converter.decode(payloads, [ITUVWorkflowResult])
    assert restored == original
    assert restored.phase is WorkflowPhase.COMPLETED


@pytest.mark.skipif(
    os.environ.get("PENGUIN_TEST_TEMPORAL_LOCAL") != "1",
    reason="Opt in to the Temporal SDK's ephemeral local dev server",
)
@pytest.mark.asyncio
async def test_local_temporal_server_runs_the_worker(worker, monkeypatch, tmp_path):
    pytest.importorskip("temporalio")
    from temporalio.testing import WorkflowEnvironment

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    core, _, task_id, _ = worker
    port = (
        int(os.environ["PENGUIN_TEST_TEMPORAL_PORT"])
        if os.getenv("PENGUIN_TEST_TEMPORAL_PORT")
        else None
    )
    async with await WorkflowEnvironment.start_local(
        ip="127.0.0.1", port=port, ui=False
    ) as environment:
        controller = temporal_worker.ITUVWorker(environment.client, core=core)
        client = temporal_backend.TemporalBackend(
            OrchestrationConfig(), tmp_path / "local-temporal.db"
        )
        client._client = environment.client
        async with asyncio.timeout(40):
            execution = asyncio.create_task(controller.start())
            try:
                while not controller.running:
                    if execution.done():
                        await execution
                    await asyncio.sleep(0.01)
                workflow_id = await client.start_workflow(task_id)
                outcome = await client.get_workflow_result(workflow_id)
                assert outcome.status == WorkflowStatus.COMPLETED
                assert len(outcome.phase_results) == 4
                assert outcome.artifacts["test"]["executed"] == 1
                assert (
                    core.project_manager.get_task(task_id).status
                    == TaskStatus.PENDING_REVIEW
                )
                core.engine.run_task.assert_awaited_once()
                # A signal arriving during IMPLEMENT must prevent TEST from
                # starting and settle the original claim before cancellation.
                entered, finish = asyncio.Event(), asyncio.Event()

                async def delayed(**kwargs):
                    entered.set()
                    await finish.wait()
                    return {"status": "pending_review", "finish_status": "done"}

                core.engine.run_task.side_effect = delayed
                task = core.project_manager.create_task("Cancel", "Hold a claim")
                next_id = await client.start_workflow(task.id)
                await entered.wait()
                try:
                    assert await client.signal_workflow(next_id, "pause")
                    assert await client.cancel_workflow(next_id)
                finally:
                    finish.set()
                cancelled = await client.get_workflow_result(next_id)
                assert cancelled.status == WorkflowStatus.CANCELLED
                assert len(cancelled.phase_results) == 1
                assert (
                    core.project_manager.get_task(task.id).status == TaskStatus.ACTIVE
                )
            finally:
                await controller.stop()
                await execution
