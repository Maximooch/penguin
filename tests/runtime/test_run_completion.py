"""End-to-end admission, immutable observations and human review fences."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from penguin.daemon.state import Layout
from penguin.project import ProjectManager, TaskStatus
from penguin.project.exceptions import StateTransitionError
from penguin.runtime.attempts import bind_attempt
from penguin.runtime.execution import execute_attempt
from penguin.runtime.verifiers import FileCheck

if TYPE_CHECKING:
    from pathlib import Path

CSV = FileCheck(
    criterion="private total", path="private.csv", reader="csv", expected={"n": "9"}
)
JSON = FileCheck(
    criterion="private metadata", path="data.json", reader="json", expected={"ok": True}
)


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProjectManager:
    monkeypatch.setenv("PENGUIN_DAEMON_HOME", str(tmp_path / "controls"))
    return ProjectManager(tmp_path / "workspace")


def _files(manager: ProjectManager) -> None:
    (manager.workspace_path / "private.csv").write_text("n\n9\n")
    (manager.workspace_path / "data.json").write_text('{"ok":true}')


def _plan(manager: ProjectManager) -> str:
    task = manager.create_task(
        "report", "CSV and JSON", acceptance_criteria=[CSV.criterion, JSON.criterion]
    )
    manager.runs.approve_checks(task.id, [CSV, JSON])
    return task.id


def test_human_decision_is_separate_and_rechecks_each_input(
    manager: ProjectManager,
) -> None:
    task_id = _plan(manager)
    _files(manager)
    manager.claim_task(task_id, owner="worker")
    [run] = manager.runs.list()
    pending = manager.mark_task_execution_ready_for_review(task_id, claim_id="worker")
    fresh = ProjectManager(manager.workspace_path)
    status = fresh.runs.completion(run.run_id)
    assert status.execution == "succeeded" and status.review == "pending"
    assert (
        status.acceptance.status == "verified" and status.delivery == "not_applicable"
    )
    assert [r.ordinal for r in status.acceptance.checks] == [1, 2]
    assert "private" not in json.dumps(status.public_view())
    [csv, metadata] = status.acceptance.checks
    assert (
        csv.input_digest and csv.observed_at and csv.evidence_id != metadata.evidence_id
    )
    assert csv.checker == "file.csv.1" and metadata.checker == "file.json.1"
    with pytest.raises(ValueError, match="eligible Run"):
        fresh.runs.verify(run.run_id)
    with pytest.raises(StateTransitionError, match="explicit reviewer"):
        fresh.update_task_status(task_id, TaskStatus.COMPLETED)
    pending.approve("reviewer")
    path = fresh.workspace_path / "private.csv"
    path.write_text("n\n10\n")
    stale = fresh.runs.completion(run.run_id).acceptance
    assert stale.status == "stale" and stale.checks[0].reason == "input_changed"
    assert stale.checks[1] == metadata
    with pytest.raises(StateTransitionError, match="Verification changed"):
        fresh.storage.update_task(pending)
    assert fresh.get_task(task_id).status == TaskStatus.PENDING_REVIEW
    _files(fresh)
    with bind_attempt("model"):
        with pytest.raises(StateTransitionError, match="explicit reviewer"):
            fresh.storage.update_task(pending)
    assert fresh.storage.update_task(pending)
    assert fresh.runs.completion(run.run_id).review == "approved"
    assert fresh.runs.get(run.run_id).status == "succeeded"


def test_missing_artifact_and_missing_private_report_reject_review(
    manager: ProjectManager,
) -> None:
    task_id = _plan(manager)
    manager.claim_task(task_id, owner="worker")
    [run] = manager.runs.list()
    with pytest.raises(StateTransitionError, match="verification is failed"):
        manager.mark_task_execution_ready_for_review(
            task_id, claim_id="worker", context={"validated": True}
        )
    failed = manager.runs.completion(run.run_id).acceptance
    assert failed.checks[0].reason == "missing_input"
    assert manager.get_task(task_id).status == TaskStatus.RUNNING
    _files(manager)
    passed = manager.runs.verify(run.run_id)
    assert passed.status == "verified" and failed.report_id != passed.report_id
    controls = Layout.for_workspace(manager.workspace_path).directory
    assert (controls / f"{failed.report_id}.json").exists()
    (controls / f"{passed.report_id}.json").unlink()
    assert manager.runs.completion(run.run_id).acceptance.status == "unavailable"
    with pytest.raises(StateTransitionError, match="verification is unavailable"):
        manager.mark_task_execution_ready_for_review(task_id, claim_id="worker")


def test_approval_cannot_cross_two_identical_submissions(
    manager: ProjectManager,
) -> None:
    task_id = _plan(manager)
    _files(manager)
    manager.claim_task(task_id, owner="worker")
    former = manager.mark_task_execution_ready_for_review(task_id, claim_id="worker")
    former.approve("first reviewer")
    manager.update_task_status(task_id, TaskStatus.ACTIVE)
    manager.claim_task(task_id, owner="worker")
    current = manager.mark_task_execution_ready_for_review(task_id, claim_id="worker")
    with pytest.raises(StateTransitionError, match="explicit reviewer"):
        manager.storage.update_task(former)
    current.approve("second reviewer")
    assert manager.storage.update_task(current)
    latest, old = manager.runs.list()
    assert manager.runs.completion(old.run_id).review == "changes_requested"
    assert manager.runs.completion(latest.run_id).review == "approved"


def test_criteria_pinning_and_tamper_controls(manager: ProjectManager) -> None:
    task_id = _plan(manager)
    with pytest.raises(ValueError, match="in order"):
        manager.runs.approve_checks(task_id, [JSON, CSV])
    with bind_attempt("worker"):
        with pytest.raises(PermissionError):
            manager.runs.approve_checks(task_id, [CSV, JSON])
    manager.claim_task(task_id, owner="worker")
    with pytest.raises(ValueError, match="before starting"):
        manager.runs.approve_checks(task_id, [CSV, JSON])
    _files(manager)
    [run] = manager.runs.list()
    assert manager.runs.verify(run.run_id).status == "verified"
    task = manager.get_task(task_id)
    task.acceptance_criteria = []
    assert manager.storage.update_task(task)
    assert manager.runs.completion(run.run_id).acceptance.status == "stale"
    with pytest.raises(StateTransitionError, match="verification is stale"):
        manager.mark_task_execution_ready_for_review(task_id, claim_id="worker")
    [plan] = Layout.for_workspace(manager.workspace_path).directory.glob("plan_*.json")
    plan.write_text("{}")
    assert manager.runs.completion(run.run_id).acceptance.status == "unavailable"


async def test_another_runs_report_cannot_satisfy_the_current_run(
    manager: ProjectManager,
) -> None:
    task_id = _plan(manager)
    task = manager.get_task(task_id)
    _files(manager)

    async def done() -> dict[str, str]:
        return {"status": "completed"}

    first = (await execute_attempt(manager, task, done))["run_id"]
    assert manager.runs.verify(first).status == "verified"
    second = (await execute_attempt(manager, task, done))["run_id"]
    assert manager.runs.completion(second).acceptance.status == "unverified"
    with pytest.raises(ValueError, match="eligible Run"):
        manager.runs.verify(first)
    with manager.storage._get_connection() as db:
        db.execute(
            "UPDATE verification_reports SET run_id=? WHERE run_id=?", (second, first)
        )
        db.commit()
    with pytest.raises(StateTransitionError, match="verification is stale"):
        manager.mark_task_execution_ready_for_review(
            task_id, context={"run_id": second}
        )


def test_no_criteria_is_unverified_even_with_review_evidence(
    manager: ProjectManager,
) -> None:
    task = manager.create_task("Work", "No objective tests")
    manager.mark_task_execution_ready_for_review(task.id, response="I am done")
    [run] = manager.runs.list()
    completion = manager.runs.completion(run.run_id)
    assert completion.execution == "pending_review"
    assert (
        completion.acceptance.status == "unverified"
        and not completion.acceptance.checks
    )
    assert completion.review == "pending"
    assert manager.runs.completion("absent") is None
