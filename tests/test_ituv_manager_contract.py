"""MCP mutations exercise the same project policy as direct operator calls."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from penguin.integrations.mcp.server_tools.ituv import build_ituv_tools
from penguin.project import ProjectManager, TaskStatus
from penguin.project.exceptions import StateTransitionError, ValidationError
from penguin.project.models import ArtifactEvidence, TaskDependency, TaskPhase
from penguin.system.execution_context import ExecutionContext, execution_context_scope

if TYPE_CHECKING:
    from pathlib import Path


def handlers(manager: ProjectManager):
    return {
        tool.name.removeprefix("penguin_ituv_"): tool.handler
        for tool in build_ituv_tools(SimpleNamespace(project_manager=manager))
    }


@pytest.fixture
def manager(tmp_path: Path):
    return ProjectManager(tmp_path)


def test_signal_keeps_claim_private_and_cannot_self_approve(
    manager: ProjectManager,
) -> None:
    task = manager.create_task("Example", "Record phases")
    api = handlers(manager)
    phase = {"task_id": task.id, "action": "set_phase", "phase": "implement"}
    assert api["signal"]({**phase, "dry_run": "false"})["status"] == "dry_run"
    assert manager.runs.list() == []
    with execution_context_scope(ExecutionContext(session_id="one")):
        applied = api["signal"]({**phase, "dry_run": False})
        assert applied["after"]["status"] == "running"
        owned = manager.get_task(task.id)
        owner = owned.transition_history[-1].user_id
        assert owner and owner not in str(applied)
        phase.update(phase="test", user_id=owner, dry_run=False)
        assert handlers(manager)["signal"](phase)["status"] == "rejected"
    with execution_context_scope(ExecutionContext(session_id="two")):
        assert api["signal"](phase)["status"] == "rejected"
        for name in ("record_artifact", "mark_ready_for_review"):
            result = api[name](
                {
                    "task_id": task.id,
                    "key": "report",
                    "kind": "file",
                    "path": "proof",
                    "dry_run": False,
                }
            )
            assert result["status"] == "rejected"
    with execution_context_scope(ExecutionContext(session_id="one")):
        assert api["signal"](phase)["status"] == "applied"
        assert (
            api["mark_ready_for_review"]({"task_id": task.id, "dry_run": False})[
                "status"
            ]
            == "applied"
        )
        response = api["signal"](
            {
                "task_id": task.id,
                "action": "set_status",
                "status": "completed",
                "dry_run": False,
            }
        )
        assert response["status"] == "rejected"
        assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW


def test_block_and_unblock_are_honest_and_blocked_tasks_cannot_start(
    manager: ProjectManager,
) -> None:
    project = manager.create_project("P", "Tasks")
    task = manager.create_task("Example", "Block", project.id)
    api = handlers(manager)
    options = {"task_id": task.id, "dry_run": False}
    assert api["signal"]({**options, "action": "block"})["status"] == "applied"
    payload = api["status"]({"task_id": task.id})
    assert payload["task_readiness"]["blocked"]
    assert not payload["task_readiness"]["ready_for_runmode"]
    assert payload["ready_tasks"] == []
    for action in [
        {"action": "set_status", "status": "running"},
        {"action": "set_phase", "phase": "implement"},
    ]:
        assert api["signal"]({**options, **action})["status"] == "rejected"
    assert api["signal"]({**options, "action": "unblock"})["status"] == "applied"
    assert manager.get_task(task.id).phase == TaskPhase.PENDING


def test_preview_validates_real_evidence_without_retaining_provisional_rows(
    manager: ProjectManager,
) -> None:
    api = handlers(manager)
    code = manager.create_task("Code", "No evidence", task_type="code")
    assert api["mark_ready_for_review"]({"task_id": code.id})["status"] == "rejected"
    task = manager.create_task("Manual", "Human check")
    response = api["mark_ready_for_review"]({"task_id": task.id})
    assert response["status"] == "dry_run"
    assert response["would_apply"] == {"phase": "done", "status": "pending_review"}
    assert manager.get_task(task.id).status == TaskStatus.ACTIVE
    assert manager.runs.list() == []
    with manager.storage._get_connection() as db:
        for table in (
            "task_evidence",
            "run_events",
            "execution_records",
            "state_transitions",
        ):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_foreign_project_is_rejected_before_read_or_write(
    manager: ProjectManager,
) -> None:
    project = manager.create_project("P", "One")
    other = manager.create_project("Q", "Two")
    task = manager.create_task("Example", "Block", project.id)
    api = handlers(manager)
    for name in ("signal", "status", "record_artifact", "mark_ready_for_review"):
        result = api[name](
            {
                "task_id": task.id,
                "project_id": other.id,
                "action": "block",
                "dry_run": False,
            }
        )
        assert result == {"error": "task_not_found", "task_id": task.id}
    assert manager.get_task(task.id).phase == TaskPhase.PENDING


@pytest.mark.parametrize(
    "bad",
    [
        {"producer_task_id": "other"},
        {"created_at": "not-a-date"},
        {"created_at": "2900-01-02T00:00:00Z"},
        {"valid": "false"},
        {"metadata": {"blob": "x" * 16400}},
        {"metadata": {"x": float("nan")}},
        {"key": "not a stable key"},
        {"path": "../outside"},
        {"path": "C:\\temp\\other"},
        {"path": "\\\\host\\share\\proof"},
        {"path": "report:payload"},
        {"path": "folder/CON.txt"},
        {"path": "folder/.. /proof"},
    ],
)
def test_artifact_rejections_match_in_previews_and_commits(
    manager: ProjectManager, bad: dict
) -> None:
    task = manager.create_task("Example", "Record")
    api = handlers(manager)
    options = {
        "task_id": task.id,
        "kind": "file",
        "key": "result",
        "path": "report",
        **bad,
    }
    for preview in (True, False):
        response = api["record_artifact"]({**options, "dry_run": preview})
        assert response["status"] == "rejected"
    assert manager.get_task(task.id).artifact_evidence == []


def test_receipts_cannot_outlive_retraction_or_a_newer_task_snapshot(
    manager: ProjectManager, tmp_path: Path
) -> None:
    task = manager.create_task("Example", "Record")
    artifact = ArtifactEvidence(key="test", kind="file", path="log.txt", valid=True)
    (tmp_path / "log.txt").write_text("success")
    proposed = manager.record_artifact(task.id, artifact, dry_run=True)
    assert proposed.artifact_evidence[-1].producer_task_id == task.id
    assert not manager.get_task(task.id).artifact_evidence
    task_after = manager.record_artifact(
        task.id, artifact, expected_updated_at=task.updated_at
    )
    dep = TaskDependency(task_id=task.id, policy="artifact_ready", artifact_key="test")
    assert manager._is_dependency_satisfied(dep, task_after)
    with pytest.raises(ValidationError, match="changed"):
        manager.record_artifact(task.id, artifact, expected_updated_at=task.updated_at)
    removed = manager.record_artifact(task.id, replace(artifact, valid=False))
    assert len(removed.artifact_evidence) == 1
    assert not manager._is_dependency_satisfied(dep, removed)
    older = datetime(2020, 1, 1, tzinfo=timezone.utc).isoformat()
    with pytest.raises(ValidationError, match="stale"):
        manager.record_artifact(task.id, replace(artifact, created_at=older))
    manager.claim_task(task.id, owner="real")
    with pytest.raises(StateTransitionError):
        manager.record_artifact(task.id, artifact)
    with pytest.raises(StateTransitionError):
        manager.record_artifact(task.id, artifact, claim_id="fake")


def test_signal_reports_lost_cas_instead_of_success(
    manager: ProjectManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = manager.create_task("Race", "Conflict")
    api = handlers(manager)
    monkeypatch.setattr(manager, "update_task_phase", lambda *a, **kw: False)
    response = api["signal"]({"task_id": task.id, "action": "block", "dry_run": False})
    assert response["status"] == "rejected"
    assert manager.get_task(task.id).phase == TaskPhase.PENDING
