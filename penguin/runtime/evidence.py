"""Attempt-scoped task evidence and the transaction that admits review."""

from __future__ import annotations

import json
import shlex
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .attempts import claim_attempt
from .lifecycle.review import Evidence, ReviewPolicy, evaluate_review_readiness
from .persistence import append_event, write_job
from .verification import evaluate_observations

if TYPE_CHECKING:
    import sqlite3

    from penguin.project.models import ExecutionRecord, Task
    from penguin.project.runtime_jobs import RuntimeJobRecord
    from penguin.project.storage import ProjectStorage

__all__ = [
    "TaskEvidence",
    "admit_review",
    "ensure_evidence_schema",
    "list_evidence",
    "observed_changes",
    "record_changes",
    "record_usage",
    "record_validation",
]

_MAX_PAYLOAD = 64 * 1024
_EDIT_ACTIONS = {
    "apply_patch",
    "patch_file",
    "patch_files",
    "write_file",
    "create_file",
    "delete_file",
    "edit_file",
    "replace_lines",
    "edit_with_pattern",
}


@dataclass(frozen=True)
class TaskEvidence:
    """One immutable result bound to its producing task and Run."""

    id: str
    task_id: str
    run_id: str
    evidence_type: str
    status: str
    artifact_key: str
    producer_task_id: str
    payload: dict[str, Any]
    created_at: str
    updated_at: str

    def public_view(self) -> dict[str, Any]:
        """Expose outcomes and counts without replaying commands or private text."""
        result = asdict(self)
        result["payload"] = {
            key: value
            for key, value in self.payload.items()
            if key in {"executed", "exit_code", "steps"} and type(value) is int
        }
        if "paths" in self.payload:
            result["payload"]["file_count"] = len(self.payload["paths"])
        if "checks" in self.payload:
            result["payload"]["criterion_count"] = len(self.payload["checks"])
        if self.payload.get("reason"):
            result["payload"]["reason_recorded"] = True
        return result


def ensure_evidence_schema(db: sqlite3.Connection) -> None:
    """Keep normalized evidence alongside the Run and project claim it supports."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS task_evidence (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            run_id TEXT NOT NULL REFERENCES runtime_jobs(job_id),
            evidence_type TEXT NOT NULL,
            artifact_key TEXT NOT NULL,
            producer_task_id TEXT NOT NULL,
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(run_id, evidence_type)
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_evidence_task ON task_evidence(task_id, run_id)"
    )


def list_evidence(db: sqlite3.Connection, run_id: str) -> list[TaskEvidence]:
    """Load only facts from this attempt. Prior attempts never satisfy a retry."""
    result = []
    for row in db.execute(
        "SELECT * FROM task_evidence WHERE run_id=? ORDER BY rowid", (run_id,)
    ):
        data = dict(row)
        result.append(
            TaskEvidence(payload=json.loads(data.pop("payload_json")), **data)
        )
    return result


def _save(db: sqlite3.Connection, run: RuntimeJobRecord, evidence: Evidence) -> None:
    from penguin.project.exceptions import ValidationError

    payload = json.dumps(evidence.payload, allow_nan=False, sort_keys=True)
    if len(payload.encode()) > _MAX_PAYLOAD:
        raise ValidationError("Task evidence exceeds the per-category size limit")
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        """INSERT INTO task_evidence (
            id,task_id,run_id,evidence_type,artifact_key,producer_task_id,
            status,payload_json,created_at,updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            f"ev_{uuid.uuid4().hex}",
            run.task_id,
            run.job_id,
            evidence.evidence_type,
            f"{run.job_id}:{evidence.evidence_type}",
            run.task_id,
            evidence.status,
            payload,
            now,
            now,
        ),
    )
    append_event(
        db,
        run.job_id,
        f"evidence.{evidence.evidence_type}",
        run.status,
        now,
        evidence.status,
    )


def _record_checks(
    storage: ProjectStorage, task: Task, owner: str, items: list[Evidence]
) -> None:
    from penguin.project.exceptions import ValidationError

    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        run = claim_attempt(db, storage, task.id)
        if (
            run is None
            or run.claim_id != owner
            or not task.transition_history
            or run.claim_started_at != task.transition_history[-1].timestamp
            or run.status != "running"
            or run.cancel_requested
        ):
            raise ValidationError("Validation lost its task claim")
        for item in items:
            _save(db, run, item)
        db.commit()


def observed_changes(result: dict[str, Any]) -> dict[str, Any]:
    """Read only successful edit results and never replay raw tool arguments."""
    paths: list[str] = []
    for action in result.get("action_results") or []:
        if (
            not isinstance(action, dict)
            or action.get("action") not in _EDIT_ACTIONS
            or action.get("status") != "completed"
            or action.get("error")
            or action.get("ok") is False
        ):
            continue
        files = action.get("files")
        if isinstance(files, list) and files and all(isinstance(p, str) for p in files):
            paths.extend(files)
            continue
        arguments = action.get("tool_arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = None
        path = (
            (arguments.get("path") or arguments.get("file_path"))
            if isinstance(arguments, dict)
            else None
        )
        if not isinstance(path, str) or not path:
            return {"unresolved_edit": True}
        paths.append(path)
    return {"changed_files": list(dict.fromkeys(paths))} if paths else {}


def record_changes(
    storage: ProjectStorage, task: Task, owner: str, result: dict[str, Any]
) -> None:
    """Bind observed implementation outputs to the current native/Temporal claim."""
    from penguin.project.exceptions import ValidationError

    observed = observed_changes(result)
    if observed.get("unresolved_edit"):
        raise ValidationError("Could not identify changed files from an edit result")
    if paths := observed.get("changed_files"):
        _record_checks(
            storage,
            task,
            owner,
            [
                Evidence(
                    "change",
                    "recorded",
                    {
                        "paths": paths,
                        "summary": f"Edit tools reported {len(paths)} changed files",
                    },
                )
            ],
        )


def record_validation(
    storage: ProjectStorage, task: Task, owner: str, result: dict[str, Any]
) -> None:
    """Record a real validation result before releasing the worker's claim."""
    from penguin.project.exceptions import ValidationError
    from penguin.project.verification import AcceptancePlan, verify

    evidence = result.get("evidence") or {}
    count = evidence.get("executed")
    if (
        result.get("validated") is not True
        or type(evidence.get("pytest_exit_code")) is not int
        or evidence["pytest_exit_code"] != 0
        or evidence.get("tests_passed") is not True
        or evidence.get("tests_run") is not True
        or type(evidence.get("failed")) is not int
        or evidence["failed"] != 0
        or type(count) is not int
        or count < 1
    ):
        raise ValidationError("No verified test execution")
    command = evidence.get("command")
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(item, str) for item in command)
    ):
        raise ValidationError("Missing test command")
    plan = AcceptancePlan.for_task(task)
    cases = evidence.get("passed_cases")
    checks = verify(plan, passed_cases=cases)
    if (
        evidence.get("acceptance_plan") != plan.signature
        or len(cases) > count
        or not checks.test_ready
        or result.get("acceptance_criteria_results") != checks.checks
    ):
        raise ValidationError("Missing per-criterion test evidence")
    tests = Evidence(
        "test",
        "validated",
        {
            "command": shlex.join(command),
            "executed": count,
            "exit_code": 0,
            "passed_cases": cases,
            "acceptance_plan": plan.signature,
            "summary": f"pytest executed {count} cases with no failures",
            "output_excerpt": str(result.get("details") or "")[:512],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
    )
    _record_checks(storage, task, owner, [tests])


def record_usage(
    storage: ProjectStorage,
    task: Task,
    owner: str,
    result: dict[str, Any],
) -> None:
    """Attach only completed recipe steps, never the recipe's shell text."""
    from penguin.project.exceptions import ValidationError

    steps = result.get("steps")
    if (
        result.get("success") is not True
        or not task.recipe
        or not isinstance(steps, list)
        or not steps
        or result.get("recipe") != task.recipe
        or any(
            not isinstance(step, dict)
            or type(step.get("index")) is not int
            or step["index"] != index
            or type(step.get("returncode")) is not int
            or step["returncode"] != 0
            for index, step in enumerate(steps, 1)
        )
    ):
        raise ValidationError("Missing successful usage evidence")
    proof = Evidence(
        "usage",
        "validated",
        {
            "recipe": task.recipe,
            "steps": len(steps),
            "summary": f"All {len(steps)} usage steps passed",
        },
    )
    _record_checks(storage, task, owner, [proof])


def _manual_attempt(
    db: sqlite3.Connection, task: Task, execution: ExecutionRecord
) -> RuntimeJobRecord:
    """Project the existing external execution record. No engine success is inferred."""
    from penguin.project.exceptions import StateTransitionError
    from penguin.project.runtime_jobs import build_runtime_job_record

    if db.execute(
        "SELECT 1 FROM runtime_jobs WHERE job_id=?", (execution.id,)
    ).fetchone():
        raise StateTransitionError(
            "This execution was already submitted", "running", "pending_review", task.id
        )
    run = build_runtime_job_record(
        job_id=execution.id,
        task_id=task.id,
        project_id=task.project_id,
        kind="manual_submission",
        status="pending_review",
        status_reason="externally_reported",
        started_at=execution.started_at,
        updated_at=execution.completed_at,
        finished_at=execution.completed_at,
        attempt_number=len(task.execution_history),
    )
    write_job(db, run)
    return run


def _manual_items(context: dict[str, Any]) -> list[Evidence]:
    from penguin.project.exceptions import ValidationError

    supplied = context.get("task_evidence", {})
    allowed = {
        "change": {"paths", "summary", "commit", "reason"},
        "test": {
            "command",
            "exit_code",
            "summary",
            "timestamp",
            "executed",
            "output_excerpt",
        },
        "not_tested": {"reason"},
        "usage": {"summary", "reason"},
        "acceptance": {"checks"},
    }
    if not isinstance(supplied, dict) or set(supplied) - allowed.keys():
        raise ValidationError("Unknown task evidence category")
    items: list[Evidence] = []
    for category, fields in supplied.items():
        if not isinstance(fields, dict) or set(fields) - allowed[category]:
            raise ValidationError("Expected an object for each evidence category")
        if category == "not_tested":
            status = "not_tested"
        elif category in {"change", "usage"} and set(fields) == {"reason"}:
            status = "not_applicable"
        else:
            status = "reported"
        items.append(Evidence(category, status, fields))
    return items


def _review_items(
    policy: ReviewPolicy,
    execution: ExecutionRecord,
    run: RuntimeJobRecord,
    context: dict[str, Any],
    prior: list[Evidence],
) -> list[Evidence]:
    """Produce explicit manual or inapplicable outcomes without fabricating passes."""
    items = [
        Evidence(
            "run",
            "reported" if run.kind == "manual_submission" else "recorded",
            {
                "run_id": run.job_id,
                "summary": execution.response.strip()[:4096]
                or "Submitted for human review",
                "execution_id": execution.id,
            },
        ),
        *_manual_items(context),
    ]
    changed = context.get("changed_files")
    if changed:
        items.append(
            Evidence(
                "change",
                "recorded",
                {"paths": changed, "summary": f"{len(changed)} changed files reported"},
            )
        )
    present = {item.evidence_type for item in [*prior, *items]}
    if "change" not in present and not policy.implementation:
        items.append(
            Evidence(
                "change",
                "not_applicable",
                {"reason": "No file deliverable or edits were declared."},
            )
        )
    if not {"test", "not_tested"} & present and not policy.needs_testing:
        items.append(
            Evidence(
                "not_tested",
                "not_tested",
                {"reason": "Manual review requested without automated checks."},
            )
        )
    if "usage" not in present and not policy.usage_required:
        items.append(
            Evidence(
                "usage",
                "not_applicable",
                {"reason": "No user-facing change or usage recipe was declared."},
            )
        )
    if "acceptance" not in present and not policy.criteria:
        items.append(
            Evidence(
                "acceptance",
                "not_applicable",
                {"reason": "This task has no declared acceptance criteria."},
            )
        )
    return items


def admit_review(
    db: sqlite3.Connection,
    storage: ProjectStorage,
    task: Task,
    previous: str,
    context: dict[str, Any] | None,
) -> None:
    """Require evidence from this generation before the pending-review write."""
    from penguin.project.exceptions import StateTransitionError, ValidationError
    from penguin.project.models import ExecutionResult, TaskPhase
    from penguin.project.verification import AcceptancePlan

    def rejected(reason: str) -> StateTransitionError:
        return StateTransitionError(reason, previous, "pending_review", task.id)

    if context is None or not task.execution_history or task.phase != TaskPhase.DONE:
        raise rejected(
            "Submit a completed execution and review evidence through ProjectManager"
        )
    if any(
        isinstance(item, dict) and item.get("status") == "open"
        for item in task.metadata.get("clarification_requests") or []
    ):
        raise rejected("A clarification is still open")
    execution = task.execution_history[-1]
    if (
        not execution.completed_at
        or execution.result != ExecutionResult.SUCCESS
        or execution.task_id != task.id
        or execution.error_details
        or previous not in {"active", "running"}
    ):
        raise rejected("Missing a successful execution for this task")
    run = claim_attempt(db, storage, task.id) if previous == "running" else None
    reference = context.get("run_id")
    if run is None and reference:
        row = db.execute(
            "SELECT * FROM runtime_jobs WHERE task_id=? AND kind='runmode_task' "
            "ORDER BY attempt_number DESC,rowid DESC LIMIT 1",
            (task.id,),
        ).fetchone()
        if (
            not row
            or row["job_id"] != reference
            or row["cancel_requested"]
            or row["status"] not in {"completed", "succeeded", "pending_review"}
        ):
            raise rejected("Review requires the latest successful task Run")
        run = storage._row_to_runtime_job(row)
    if run and reference and reference != run.job_id:
        raise rejected("Review references a different Run")
    if run is None:
        run = _manual_attempt(db, task, execution)
    elif run.cancel_requested or run.status not in {
        "running",
        "completed",
        "succeeded",
        "pending_review",
    }:
        raise rejected("The current Run cannot submit review evidence")

    records = list_evidence(db, run.job_id)
    if any(
        row.task_id != task.id or row.producer_task_id != task.id for row in records
    ):
        raise rejected("Evidence belongs to a different task")
    prior = [Evidence(row.evidence_type, row.status, row.payload) for row in records]
    if context.get("unresolved_edit"):
        raise rejected("Could not identify changed files from an edit result")
    reports = context.get("task_evidence")
    policy = ReviewPolicy.for_task(
        task,
        changed=bool(
            context.get("changed_files")
            or (isinstance(reports, dict) and "change" in reports)
            or any(record.evidence_type == "change" for record in prior)
        ),
    )
    items = _review_items(policy, execution, run, context, prior)
    automated = any(item.evidence_type == "test" for item in prior)
    if automated or "acceptance_checks" in task.metadata:
        try:
            assessment = evaluate_observations(
                storage.artifact_root,
                task,
                prior,
                automated=automated,
            )
        except ValidationError as exc:
            raise rejected(str(exc)) from exc
        if policy.criteria:
            items.append(
                Evidence(
                    "acceptance",
                    "review_required" if assessment.manual_count else "validated",
                    {
                        "checks": assessment.checks,
                        "acceptance_plan": AcceptancePlan.for_task(task).signature,
                    },
                )
            )
    decision = evaluate_review_readiness(policy, [*prior, *items])
    if not decision.ready:
        raise rejected("Review requires " + ", ".join(decision.issues))
    for item in items:
        _save(db, run, item)
