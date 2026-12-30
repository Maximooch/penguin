"""Review requires evidence from this attempt in all five categories."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.project import ProjectManager, TaskStatus
from penguin.project.exceptions import (
    StateTransitionError,
    StorageError,
    ValidationError,
)
from penguin.project.models import TaskPhase
from penguin.project.verification import AcceptancePlan
from penguin.runtime.evidence import record_changes, record_usage, record_validation
from penguin.runtime.lifecycle import Evidence, ReviewPolicy, evaluate_review_readiness
from penguin.web.routes import get_core
from penguin.web.run_routes import run_router

if TYPE_CHECKING:
    from pathlib import Path

CRITERION = "Existing clients can still list Runs"


def _proof() -> dict[str, dict[str, Any]]:
    return {
        "change": {"paths": ["src/handler.py"], "summary": "Added a filter"},
        "not_tested": {"reason": "This environment has no private integration fixture"},
        "usage": {"summary": "Manually checked the response against a saved request"},
        "acceptance": {
            "checks": [
                {
                    "criterion": CRITERION,
                    "status": "pass",
                    "summary": "Existing response fields match",
                },
            ]
        },
    }


def _validation() -> dict[str, Any]:
    return {
        "validated": True,
        "acceptance_criteria_gate_passed": True,
        "acceptance_criteria_results": [
            {"criterion": CRITERION, "status": "manual_review", "source": "manual"}
        ],
        "evidence": {
            "command": ["python", "-m", "pytest", "private/name.py"],
            "pytest_exit_code": 0,
            "tests_passed": True,
            "tests_run": True,
            "failed": 0,
            "passed_cases": [],
            "acceptance_plan": AcceptancePlan.parse([CRITERION], {}, "smoke").signature,
            "executed": 3,
        },
        "details": "3 executed",
    }


def test_manual_reporting_is_explicit_and_cannot_claim_machine_verification(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Inspect", "Read-only review")
    submitted = manager.mark_task_execution_ready_for_review(task.id, response="Notes")
    [run] = manager.runs.list()
    assert run.run_id == submitted.execution_history[-1].id
    assert run.kind == "manual_submission" and run.status == "pending_review"
    records = {item.evidence_type: item for item in manager.runs.evidence(run.run_id)}
    assert {key: item.status for key, item in records.items()} == {
        "run": "reported",
        "change": "not_applicable",
        "not_tested": "not_tested",
        "usage": "not_applicable",
        "acceptance": "not_applicable",
    }
    for key, item in records.items():
        assert item.producer_task_id == item.task_id == task.id
        assert item.run_id == run.run_id
        if key != "run":
            assert item.payload["reason"]
    manager.mark_task_execution_ready_for_review(task.id)
    assert len(manager.runs.evidence(run.run_id)) == 5
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW
    assert manager.update_task_status(task.id, TaskStatus.COMPLETED)
    assert ProjectManager(tmp_path).get_task(task.id).status == TaskStatus.COMPLETED


def test_valid_not_tested_and_usage_reports_are_visible_but_not_public_text(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task(
        "Endpoint", "Add filtering", task_type="api", acceptance_criteria=[CRITERION]
    )
    manager.claim_task(task.id, owner="worker")
    submitted = manager.mark_task_execution_ready_for_review(
        task.id, claim_id="worker", context={"task_evidence": _proof()}
    )
    assert (
        submitted.status == TaskStatus.PENDING_REVIEW
        and submitted.phase == TaskPhase.DONE
    )
    [run] = manager.runs.list()
    assert run.status == "succeeded"
    app = FastAPI()
    app.include_router(run_router)
    app.dependency_overrides[get_core] = lambda: SimpleNamespace(
        project_manager=manager
    )
    with TestClient(app) as client:
        response = client.get(f"/api/v1/runs/{run.run_id}/evidence")
        rows = {item["evidence_type"]: item for item in response.json()["evidence"]}
        assert rows["not_tested"]["payload"] == {"reason_recorded": True}
        assert rows["acceptance"]["payload"] == {"criterion_count": 1}
        assert rows["usage"]["status"] == "reported"
        assert rows["change"]["payload"] == {"file_count": 1}
        assert "private" not in response.text and "handler.py" not in response.text
        assert CRITERION not in response.text
        assert client.get("/api/v1/runs/missing/evidence").status_code == 404


@pytest.mark.parametrize(
    ("category", "invalid"),
    [
        ("change", None),
        ("change", {"paths": ["../outside"], "summary": "Moved"}),
        ("change", {"paths": ["C:/outside"], "summary": "Moved"}),
        ("not_tested", None),
        ("not_tested", {"reason": "  "}),
        ("usage", {"reason": "Skipping a declared API change"}),
        ("usage", None),
        ("acceptance", None),
        ("acceptance", {"checks": [{"criterion": CRITERION, "status": "unknown"}]}),
        (
            "acceptance",
            {"checks": [{"criterion": "other", "status": "pass", "summary": "wrong"}]},
        ),
        (
            "acceptance",
            {
                "checks": [
                    {"criterion": CRITERION, "status": "fail", "summary": "wrong"}
                ]
            },
        ),
    ],
)
def test_missing_invalid_or_inapplicable_proof_rolls_back_submission(
    tmp_path: Path, category: str, invalid: dict | None
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task(
        "API", "Work", task_type="api", acceptance_criteria=[CRITERION]
    )
    proof = _proof()
    if invalid is None:
        del proof[category]
    else:
        proof[category] = invalid
    with pytest.raises(StateTransitionError, match="Review requires"):
        manager.mark_task_execution_ready_for_review(
            task.id, context={"task_evidence": proof}
        )
    stored = manager.get_task(task.id)
    assert stored.status == TaskStatus.ACTIVE and stored.phase == TaskPhase.PENDING
    assert not stored.execution_history and not manager.runs.list()


def test_store_cannot_skip_gate_and_mcp_context_cannot_forge_validated_facts(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Implementation", "Safety", task_type="code")
    with pytest.raises(StateTransitionError):
        manager.storage.create_task(
            replace(
                task,
                id="injected",
                status=TaskStatus.PENDING_REVIEW,
                phase=TaskPhase.DONE,
            )
        )
    active = manager.claim_task(task.id, owner="worker")
    active.mark_pending_review("unverified")
    with pytest.raises(StateTransitionError, match="evidence"):
        manager.storage.update_task(active)
    with pytest.raises(StateTransitionError, match="current task owner"):
        manager.mark_task_execution_ready_for_review(task.id)
    with pytest.raises(ValidationError):
        manager.mark_task_execution_ready_for_review(
            task.id,
            claim_id="worker",
            context={"task_evidence": {"run": {"run_id": "forged"}}},
        )
    with pytest.raises(StateTransitionError):
        manager.mark_task_execution_ready_for_review(
            task.id,
            claim_id="worker",
            context={"evidence": _validation()},
        )
    assert manager.get_task(task.id).status == TaskStatus.RUNNING
    [run] = manager.runs.list()
    assert run.status == "running" and not manager.runs.evidence(run.run_id)


def test_verified_checks_bound_to_one_claim_and_retries_require_fresh_evidence(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task(
        "UI", "Usage", task_type="ui", acceptance_criteria=[CRITERION]
    )
    task.recipe = "smoke"
    manager.storage.update_task(task)
    claim = manager.claim_task(task.id, owner="first")
    with pytest.raises(ValidationError):
        record_validation(manager.storage, claim, "wrong", _validation())
    record_validation(manager.storage, claim, "first", _validation())
    manager.release_task_claim(task.id, "first")
    current = manager.claim_task(task.id, owner="second")
    with pytest.raises(StateTransitionError, match="test evidence"):
        manager.mark_task_execution_ready_for_review(task.id, claim_id="second")
    record_changes(
        manager.storage,
        current,
        "second",
        {
            "action_results": [
                {"action": "write_file", "status": "failed", "files": ["old"]},
                {
                    "action": "patch_file",
                    "status": "completed",
                    "tool_arguments": json.dumps(
                        {"file_path": "client.py", "body": "private change"}
                    ),
                },
            ]
        },
    )
    record_validation(manager.storage, current, "second", _validation())
    with pytest.raises(StateTransitionError, match="usage evidence"):
        manager.mark_task_execution_ready_for_review(
            task.id,
            claim_id="second",
            context={"task_evidence": {"usage": {"summary": "unverified"}}},
        )
    record_usage(
        manager.storage,
        current,
        "second",
        {
            "recipe": "smoke",
            "success": True,
            "steps": [{"index": 1, "returncode": 0}],
        },
    )
    manager.mark_task_execution_ready_for_review(task.id, claim_id="second")
    latest, first = manager.runs.list()
    assert latest.status == "succeeded" and first.status == "cancelled"
    # The first claim ended before VERIFY. No acceptance outcome was inferred.
    assert len(manager.runs.evidence(first.run_id)) == 1
    records = {
        item.evidence_type: item for item in manager.runs.evidence(latest.run_id)
    }
    assert set(records) == {"run", "change", "test", "usage", "acceptance"}
    assert records["test"].status == "validated"
    assert records["test"].payload["executed"] == 3
    assert records["acceptance"].status == "review_required"
    assert records["change"].payload["paths"] == ["client.py"]
    assert "private change" not in str(records)


def test_partial_evidence_failure_rolls_back_execution_and_attempt(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Write", "Failure injection")
    manager.claim_task(task.id, owner="worker")
    [run] = manager.runs.list()
    with manager.storage._get_connection() as db:
        db.execute(
            "CREATE TRIGGER deny_usage BEFORE INSERT ON task_evidence "
            "WHEN NEW.evidence_type='usage' BEGIN SELECT RAISE(ABORT,'disk full'); END"
        )
    with pytest.raises(StorageError, match="disk full"):
        manager.mark_task_execution_ready_for_review(task.id, claim_id="worker")
    assert manager.runs.get(run.run_id).status == "running"
    assert not manager.runs.evidence(run.run_id)
    assert manager.get_task(task.id).status == TaskStatus.RUNNING
    assert not manager.get_task(task.id).execution_history
    assert [item.type for item in manager.runs.events(run.run_id)] == ["run.running"]


def test_pure_review_rejects_failed_or_contradictory_test_outcome() -> None:
    policy = ReviewPolicy(implementation=True)
    proof = [
        Evidence("run", "recorded", {"run_id": "r", "summary": "implemented"}),
        Evidence("change", "reported", {"paths": ["main.py"], "summary": "fixed"}),
        Evidence(
            "test",
            "reported",
            {
                "command": "uv run pytest",
                "timestamp": "2026-12-21T07:00:00Z",
                "exit_code": 0,
                "summary": "2 passed",
            },
        ),
        Evidence("usage", "not_applicable", {"reason": "internal helper"}),
        Evidence("acceptance", "not_applicable", {"reason": "no criteria"}),
    ]
    assert evaluate_review_readiness(policy, proof).ready
    for code in [1, False, "0", None]:
        failed = replace(proof[2], payload={**proof[2].payload, "exit_code": code})
        assert not evaluate_review_readiness(
            policy, [*proof[:2], failed, *proof[3:]]
        ).ready
    proof.append(Evidence("not_tested", "not_tested", {"reason": "failed to run"}))
    assert not evaluate_review_readiness(policy, proof).ready


@pytest.mark.asyncio
async def test_explicit_run_reference_cannot_reuse_failure_or_earlier_attempt(
    tmp_path: Path,
) -> None:
    from penguin.runtime.execution import execute_attempt

    manager = ProjectManager(tmp_path)
    task = manager.create_task("Inspect once", "Manual verification")

    async def succeed():
        return {"status": "pending_review", "finish_status": "done"}

    first = await execute_attempt(manager, task, succeed)
    second = await execute_attempt(manager, task, succeed)
    for reference in (first["run_id"], "foreign"):
        with pytest.raises(StateTransitionError, match="latest successful"):
            manager.mark_task_execution_ready_for_review(
                task.id, context={"run_id": reference}
            )
    manager.mark_task_execution_ready_for_review(task.id, context=second)
    assert len(manager.runs.list()) == 2
    assert len(manager.runs.evidence(second["run_id"])) == 5
    assert not manager.runs.evidence(first["run_id"])


def test_waiting_for_clarification_prohibits_manual_review(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task(
        "Decision", "Waiting", clarification_requests=[{"status": "open"}]
    )
    with pytest.raises(StateTransitionError, match="still open"):
        manager.mark_task_execution_ready_for_review(task.id)
    assert not manager.runs.list()
