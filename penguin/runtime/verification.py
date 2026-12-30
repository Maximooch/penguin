"""Resolve VERIFY only from the current claim's persisted, typed observations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .attempts import claim_attempt
from .lifecycle.review import Evidence

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path

    from penguin.project.models import Task
    from penguin.project.storage import ProjectStorage
    from penguin.project.verification import Verification

__all__ = ["evaluate_observations", "recheck_approval", "verify_claim"]


def evaluate_observations(
    workspace: Path, task: Task, records: list[Evidence], *, automated: bool
) -> Verification:
    """Rebind tests and recipe steps to the current task and inspect saved outputs."""
    from penguin.project.exceptions import ValidationError
    from penguin.project.verification import AcceptancePlan, verify

    plan = AcceptancePlan.for_task(task)
    items = {item.evidence_type: item for item in records}
    tests = items.get("test")
    usage = items.get("usage")
    cases: list[str] = []
    if tests is not None:
        proof = tests.payload
        if (
            tests.status != "validated"
            or proof.get("acceptance_plan") != plan.signature
            or type(proof.get("executed")) is not int
            or proof["executed"] <= 0
            or type(proof.get("exit_code")) is not int
            or proof["exit_code"] != 0
            or not isinstance(proof.get("passed_cases"), list)
            or len(proof["passed_cases"]) > proof["executed"]
        ):
            raise ValidationError("Test evidence does not match this acceptance plan")
        cases = proof["passed_cases"]
    elif automated or plan.cases:
        raise ValidationError("Missing passing test evidence for this claim")
    steps = 0
    if usage is not None:
        steps = usage.payload.get("steps")
        if (
            usage.status != "validated"
            or not task.recipe
            or usage.payload.get("recipe") != task.recipe
            or type(steps) is not int
            or steps <= 0
        ):
            raise ValidationError("Invalid usage evidence for this claim")
    elif task.recipe:
        raise ValidationError("Missing usage evidence for the declared recipe")
    result = verify(
        plan, passed_cases=cases, task=task, workspace=workspace, usage_steps=steps
    )
    if not result.ready:
        raise ValidationError("Required acceptance evidence is missing")
    return result


def verify_claim(storage: ProjectStorage, task_id: str, owner: str) -> dict[str, Any]:
    """Read one snapshot for VERIFY. Re-evaluate under the review write lock later."""
    from penguin.project.exceptions import ValidationError

    from .evidence import list_evidence

    with storage._get_connection() as db:
        db.execute("BEGIN")
        run = claim_attempt(db, storage, task_id)
        row = db.execute(
            "SELECT * FROM tasks WHERE id=? AND status='running' AND phase='verify'",
            (task_id,),
        ).fetchone()
        if (
            row is None
            or run is None
            or run.claim_id != owner
            or run.status != "running"
            or run.cancel_requested
        ):
            raise ValidationError("Verification lost its task claim")
        task = storage._row_to_task(row)
        records = list_evidence(db, run.job_id)
        if any(
            item.task_id != task_id or item.producer_task_id != task_id
            for item in records
        ):
            raise ValidationError("Evidence belongs to a different task")
        prior = [
            Evidence(item.evidence_type, item.status, item.payload) for item in records
        ]
        # A test can run in a separate checkout. Receipts always belong to
        # the manager's workspace, never to an execution-selected directory.
        result = evaluate_observations(
            storage.artifact_root, task, prior, automated=True
        )
        payloads = {item.evidence_type: item.payload for item in prior}
        return {
            **result.result(),
            "executed": payloads["test"]["executed"],
            "usage_steps": payloads.get("usage", {}).get("steps", 0),
        }


def recheck_approval(db: sqlite3.Connection, workspace: Path, task: Task) -> None:
    """Require the same checked artifacts and plan at the human approval boundary."""
    from penguin.project.exceptions import StateTransitionError, ValidationError
    from penguin.project.verification import AcceptancePlan

    from .evidence import list_evidence

    def reject() -> StateTransitionError:
        return StateTransitionError(
            "Acceptance evidence changed after submission. Submit a new review.",
            "pending_review",
            "completed",
            task.id,
        )

    latest = db.execute(
        "SELECT run_id FROM task_evidence WHERE task_id=? AND evidence_type='run' "
        "ORDER BY rowid DESC LIMIT 1",
        (task.id,),
    ).fetchone()
    records = list_evidence(db, latest["run_id"]) if latest else []
    proof = {row.evidence_type: row for row in records}
    acceptance = proof.get("acceptance")
    if not acceptance or "acceptance_plan" not in acceptance.payload:
        # Older submissions have no mechanical plan. Keep them reviewable
        # unless a newer task definition explicitly requires one.
        if task.metadata.get("acceptance_checks"):
            raise reject()
        return
    if (
        not task.execution_history
        or proof["run"].payload.get("execution_id") != task.execution_history[-1].id
        or any(
            row.task_id != task.id or row.producer_task_id != task.id for row in records
        )
    ):
        raise reject()
    observed = [
        Evidence(row.evidence_type, row.status, row.payload)
        for row in records
        if row.evidence_type in {"test", "usage"} and row.status == "validated"
    ]
    try:
        plan = AcceptancePlan.for_task(task)
        if plan.signature != acceptance.payload["acceptance_plan"]:
            raise reject()
        assessment = evaluate_observations(
            workspace,
            task,
            observed,
            automated=any(row.evidence_type == "test" for row in observed),
        )
    except ValidationError as exc:
        raise reject() from exc
    if assessment.checks != acceptance.payload.get("checks"):
        raise reject()
