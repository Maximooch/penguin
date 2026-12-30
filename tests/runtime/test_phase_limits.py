"""Blueprint timeboxes persist and narrow native and Temporal ITUV deadlines."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from penguin.orchestration.backend import WorkflowStatus
from penguin.orchestration.config import OrchestrationConfig
from penguin.orchestration.native import NativeBackend
from penguin.orchestration.temporal import activities
from penguin.orchestration.temporal.activities import PhaseInput, WorkflowActivities
from penguin.project.blueprint_parser import BlueprintParseError, BlueprintParser
from penguin.project.exceptions import ValidationError
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskPhase, TaskStatus
from penguin.project.phase_limits import PHASE_LIMITS_KEY, phase_limit

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.project.models import Blueprint


def _blueprint(root: Path, limits: Any) -> Blueprint:
    return BlueprintParser(base_path=root).parse_json(
        json.dumps(
            {
                "title": "Client",
                "ituv": {"phase_timebox_sec": limits},
                "tasks": [
                    {
                        "id": "API-1",
                        "title": "Release",
                        "acceptance_criteria": ["Built"],
                    }
                ],
            }
        )
    )


@pytest.mark.parametrize(
    "limits",
    [
        None,
        "60",
        [],
        {"test": "2"},
        {"verify": True},
        {"use": 3.5},
        {"implement": 0},
        {"implement": -1},
        {"test": 2**31},
        {"tests": 1},
    ],
)
def test_invalid_limits_rejected_in_all_formats(tmp_path: Path, limits: Any) -> None:
    with pytest.raises(BlueprintParseError) as invalid:
        _blueprint(tmp_path, limits)
    assert invalid.value.code == "BP-PARSE-014"
    parser = BlueprintParser(base_path=tmp_path)
    setting = f"ituv:\n  phase_timebox_sec: {json.dumps(limits)}"
    with pytest.raises(BlueprintParseError):
        parser.parse_yaml(setting)
    with pytest.raises(BlueprintParseError):
        parser.parse_markdown(f"---\n{setting}\n---\n# Project")
    with pytest.raises(ValidationError):
        OrchestrationConfig(phase_timeouts=limits)
    blueprint = _blueprint(tmp_path, {})
    blueprint.phase_timebox_sec = limits
    manager = ProjectManager(tmp_path)
    with pytest.raises(ValidationError):
        manager.sync_blueprint(blueprint)
    assert not manager.list_projects()


def test_phase_changes_restore_the_saved_timebox_and_guard_live_sync(
    tmp_path: Path,
) -> None:
    limits = {"implement": 19, "test": 11}
    blueprint = _blueprint(tmp_path, limits)
    manager = ProjectManager(tmp_path)
    project_id = manager.sync_blueprint(blueprint)["project_id"]
    [task] = manager.list_tasks(project_id)
    assert task.phase_timebox_sec is None
    assert task.metadata[PHASE_LIMITS_KEY] == limits
    assert phase_limit(task.metadata, "implement", 30) == 19
    assert phase_limit(task.metadata, "test", 7) == 7
    assert phase_limit(task.metadata, "verify", 9) == 9
    assert (
        OrchestrationConfig(phase_timeouts={"test": 7}).phase_timeouts["verify"] == 120
    )
    claimed = manager.claim_task(task.id, owner="worker")
    assert claimed.phase_timebox_sec == 19
    assert manager.update_task_phase(task.id, TaskPhase.TEST, claim_id="worker")
    assert ProjectManager(tmp_path).get_task(task.id).phase_timebox_sec == 11
    blueprint.phase_timebox_sec["test"] = 90
    with pytest.raises(ValidationError, match="while a task is running"):
        manager.sync_blueprint(blueprint, project_id=project_id)
    assert manager.get_task(task.id).phase_timebox_sec == 11
    assert manager.release_task_claim(task.id, "worker")
    manager.sync_blueprint(blueprint, project_id=project_id)
    assert manager.get_task(task.id).metadata[PHASE_LIMITS_KEY]["test"] == 90


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["native", "temporal"])
@pytest.mark.parametrize("author,operator", [(1, 60), (60, 1)])
async def test_shortest_phase_limit_stops_active_work_and_never_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    author: int,
    operator: int,
) -> None:
    manager = ProjectManager(tmp_path)
    imported = manager.sync_blueprint(_blueprint(tmp_path, {"implement": author}))
    [task] = manager.list_tasks(imported["project_id"])
    drained = asyncio.Event()

    async def implementation(**kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            drained.set()

    engine = SimpleNamespace(run_task=AsyncMock(side_effect=implementation))
    core = SimpleNamespace(engine=engine, project_manager=manager)

    if backend == "native":
        service = NativeBackend(
            OrchestrationConfig(phase_timeouts={"implement": operator}),
            tmp_path / "native.db",
        )
        service.set_core(core)
        workflow = await service.start_workflow(task.id)
        await asyncio.wait_for(service._active_workflows[workflow], timeout=6)
        result = await service.get_workflow_result(workflow)
        assert result.status == WorkflowStatus.FAILED
        assert len(result.phase_results) == 1
    else:
        info = SimpleNamespace(
            workflow_id="worker", start_to_close_timeout=timedelta(seconds=operator)
        )
        monkeypatch.setattr(
            activities,
            "activity",
            SimpleNamespace(in_activity=lambda: True, info=lambda: info),
        )
        request = PhaseInput(
            "worker", task.id, None, None, {"phase_timeouts": {"implement": 9999}}
        )
        result = await asyncio.wait_for(
            WorkflowActivities(core).implement_activity(request), 6
        )
        assert not result.success
    assert result.error_message == "implement timed out after 1s"
    assert drained.is_set()
    engine.run_task.assert_awaited_once()
    assert manager.get_task(task.id).status == TaskStatus.FAILED
    [attempt] = manager.runs.list()
    assert attempt.status == "timed_out"
