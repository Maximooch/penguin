"""Transactional question, wait, escalation and answer handling for RunMode."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from penguin.project.clarification_policy import (
    deadline,
    open_question,
    parse_utc,
    shift_phase_start,
)
from penguin.project.exceptions import StateTransitionError, ValidationError
from penguin.project.models import TaskPhase, TaskStatus
from penguin.security.approval_owner import approval_owner
from penguin.system.execution_context import get_current_execution_context
from penguin.system.process_owner import local_process_owner

from .attempts import active_run, begin_attempt, claim_attempt, settle_attempt
from .clarification_view import audience_tag
from .lifecycle.decisions import active_seconds
from .persistence import append_event, write_job

if TYPE_CHECKING:
    import sqlite3

    from penguin.project.models import Task
    from penguin.project.runtime_jobs import RuntimeJobRecord
    from penguin.project.storage import ProjectStorage

__all__ = [
    "ClarificationConflict",
    "escalate_overdue",
    "record_question",
    "resume_question",
]

logger = logging.getLogger(__name__)


class ClarificationConflict(RuntimeError):
    """A question no longer belongs to the current task, attempt or caller."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _scope(db: sqlite3.Connection, task: Task) -> str:
    """Bind the task to the original execution scope without storing policies."""
    context = get_current_execution_context()
    fallback = None
    if task.project_id:
        project = db.execute(
            "SELECT workspace_path FROM projects WHERE id=?", (task.project_id,)
        ).fetchone()
        if not project:
            raise ClarificationConflict("project_unavailable")
        fallback = project["workspace_path"]
    fields = {
        name: getattr(context, name, None)
        for name in (
            "session_id",
            "conversation_id",
            "agent_id",
            "agent_mode",
            "permission_mode",
            "approval_policy",
            "allowed_roots",
            "subagents_enabled",
        )
    }
    fields["conversation_id"] = fields["conversation_id"] or fields["session_id"]
    if owner := approval_owner():
        # Store only the hash of the complete scope, never a caller's credential.
        fields["credential_owner"] = owner
    fields["require_existing_session"] = getattr(
        context, "require_existing_session", False
    )
    for name in ("directory", "workspace_root", "project_root"):
        path = getattr(context, name, None) or fallback
        fields[name] = os.path.normcase(os.path.normpath(path)) if path else None
    encoded = json.dumps(fields, sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def _verified_run(
    db: sqlite3.Connection,
    storage: ProjectStorage,
    task: Task,
    run_id: str,
    status: str,
    *,
    check_environment: bool = True,
) -> RuntimeJobRecord:
    row = db.execute(
        "SELECT * FROM runtime_jobs WHERE job_id=? AND task_id=? "
        "AND project_id IS ? AND status=? AND cancel_requested=0 "
        "AND kind IN ('runmode_task','task_execution')",
        (run_id, task.id, task.project_id, status),
    ).fetchone()
    if row is None:
        raise ClarificationConflict("clarification_already_settled")
    run = storage._row_to_runtime_job(row)
    claim = claim_attempt(db, storage, task.id)
    if (claim and claim.job_id != run.job_id) or (run.claim_started_at and not claim):
        raise ClarificationConflict("claim_lost")
    if check_environment and run.environment_id:
        # A user-supplied directory cannot substitute for an isolated lease.
        from .attempts import _environment_id

        if _environment_id() != run.environment_id:
            raise ClarificationConflict("environment_mismatch")
    return run


def record_question(
    storage: ProjectStorage,
    task_id: str,
    prompt: str,
    *,
    remaining_seconds: float | None = None,
) -> dict[str, Any]:
    """Persist the request and suspend its attempt in one writer transaction."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValidationError("Clarification requires a question")
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM tasks WHERE id=? AND status IN ('active','running') "
            "AND phase!='blocked'",
            (task_id,),
        ).fetchone()
        if row is None:
            raise ClarificationConflict("task_unavailable")
        task = storage._row_to_task(row)
        if open_question(task) is not None:
            raise ClarificationConflict("clarification_already_open")
        run_id = active_run()
        if run_id:
            run = _verified_run(db, storage, task, run_id, "running")
        else:
            if storage.one_shot_active(db, task.id) or claim_attempt(
                db, storage, task.id
            ):
                raise ClarificationConflict("missing_run_owner")
            run = begin_attempt(db, task, claimed=False, kind="runmode_task")
        now = _utcnow()
        context = get_current_execution_context()
        question = {
            "question_id": uuid.uuid4().hex,
            "task_id": task.id,
            "project_id": task.project_id,
            "run_id": run.job_id,
            "task_status": task.status.value,
            "task_phase": task.phase.value,
            "phase": task.phase.value,
            "phase_started_at": task.phase_started_at,
            "requested_by": getattr(context, "agent_id", None) or "runmode",
            "status": "open",
            "requested_at": now.isoformat(),
            "prompt": prompt,
            "question": prompt,
            "reason": "input_required",
            "options": [],
        }
        question["_audience"] = audience_tag(question["question_id"])
        due_at = deadline(task, question).isoformat(timespec="microseconds")
        question["due_at"] = due_at
        task.metadata.setdefault("clarification_requests", []).append(question)
        db.execute(
            "UPDATE tasks SET metadata=?,updated_at=?,clarification_due_at=?,"
            "clarification_scope=? WHERE id=?",
            (
                json.dumps(task.metadata),
                now.replace(tzinfo=None).isoformat(),
                due_at,
                _scope(db, task),
                task.id,
            ),
        )
        if remaining_seconds is not None:
            elapsed = active_seconds(run, now) or 0.0
            limit = max(1, math.ceil(elapsed + max(0.0, remaining_seconds)))
            if run.timeout_seconds is None or limit < run.timeout_seconds:
                db.execute(
                    "UPDATE runtime_jobs SET timeout_seconds=? WHERE job_id=?",
                    (limit, run.job_id),
                )
        if not settle_attempt(
            db,
            run,
            "waiting_input",
            "clarification_requested",
            timestamp=now.isoformat(),
        ):
            raise ClarificationConflict("claim_lost")
        db.commit()
        return question


def resume_question(
    db: sqlite3.Connection,
    storage: ProjectStorage,
    task: Task,
    run_id: str | None,
    version: str,
) -> RuntimeJobRecord:
    """Consume one answer and restore only the suspended generation and phase."""
    row = db.execute(
        "SELECT * FROM tasks WHERE id=? AND project_id IS ? AND updated_at=? "
        "AND status IN ('active','running')",
        (task.id, task.project_id, version),
    ).fetchone()
    if row is None:
        raise ClarificationConflict("clarification_already_settled")
    existing = storage._row_to_task(row)
    question = open_question(existing)
    if (
        not question
        or question.get("run_id") != run_id
        or question.get("task_id", task.id) != task.id
        or question.get("project_id", task.project_id) != task.project_id
        or question.get("task_status", task.status.value) != task.status.value
    ):
        raise ClarificationConflict("clarification_already_settled")
    if row["clarification_scope"] and row["clarification_scope"] != _scope(db, task):
        raise ClarificationConflict("clarification_scope_mismatch")
    requests = existing.metadata["clarification_requests"]
    submitted = task.metadata.get("clarification_requests")
    if not isinstance(submitted, list) or len(submitted) != len(requests):
        raise ClarificationConflict("clarification_already_settled")
    index = next(i for i, item in enumerate(requests) if item is question)
    reply = submitted[index]
    if (
        not isinstance(reply, dict)
        or reply.get("status") != "answered"
        or reply.get("question_id") != question.get("question_id")
        or not isinstance(reply.get("answer"), str)
        or not reply["answer"].strip()
        or len(reply["answer"]) > 16_384
    ):
        raise ClarificationConflict("invalid_clarification_answer")
    now = _utcnow()
    original = TaskPhase(
        question.get("task_phase") or question.get("phase") or task.phase.value
    )
    if task.phase == TaskPhase.BLOCKED and question.get("escalated") is True:
        task.set_phase(original)
    if task.phase != original or task.phase == TaskPhase.BLOCKED:
        raise ClarificationConflict("clarification_phase_changed")
    if run_id:
        run = _verified_run(db, storage, task, run_id, "waiting_input")
        identity = get_current_execution_context()
        if any(
            expected and expected != getattr(identity, key, None)
            for key, expected in (
                ("session_id", run.session_id),
                ("agent_id", run.agent_id),
            )
        ):
            raise ClarificationConflict("clarification_scope_mismatch")
        waited = max(0.0, (now - parse_utc(run.updated_at)).total_seconds())
        run = replace(
            run,
            status="running",
            status_reason="clarification_answered",
            heartbeat_at=now.isoformat(),
            updated_at=now.isoformat(),
            process_owner=local_process_owner(),
            waiting_seconds=run.waiting_seconds + waited,
            resume_generation=run.resume_generation + 1,
        )
        db.execute(
            "UPDATE runtime_jobs SET process_owner=?,waiting_seconds=?,"
            "resume_generation=? WHERE job_id=?",
            (
                json.dumps(run.process_owner),
                run.waiting_seconds,
                run.resume_generation,
                run_id,
            ),
        )
        if not write_job(db, run):
            raise ClarificationConflict("clarification_already_settled")
    else:
        # Imported pre-Run questions must not attach to a newer execution.
        if storage.one_shot_active(db, task.id) or claim_attempt(db, storage, task.id):
            raise ClarificationConflict("claim_lost")
        requested = question.get("requested_at")
        waited = (
            max(0.0, (now - parse_utc(requested)).total_seconds()) if requested else 0.0
        )
        run = begin_attempt(db, task, claimed=False, kind="runmode_task")
    phase_start = question.get("phase_started_at", existing.phase_started_at)
    task.phase_started_at = shift_phase_start(phase_start, waited)
    question.update(
        status="answered",
        answer=reply["answer"],
        answered_by=reply.get("answered_by"),
        answered_at=now.isoformat(),
        waiting_seconds=waited,
    )
    task.metadata = existing.metadata
    task.updated_at = now.replace(tzinfo=None).isoformat()
    db.execute(
        "UPDATE tasks SET metadata=?,updated_at=?,phase=?,phase_started_at=?,"
        "clarification_due_at=NULL,clarification_scope=NULL WHERE id=?",
        (
            json.dumps(task.metadata),
            task.updated_at,
            task.phase.value,
            task.phase_started_at,
            task.id,
        ),
    )
    return run


def _escalate_one(storage: ProjectStorage, task_id: str, now: datetime) -> bool:
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM tasks WHERE id=? AND clarification_due_at<=?",
            (task_id, now.isoformat(timespec="microseconds")),
        ).fetchone()
        if row is None:
            return False
        task = storage._row_to_task(row)
        question = open_question(task)
        if (
            question is None
            or task.phase == TaskPhase.BLOCKED
            or task.status not in {TaskStatus.ACTIVE, TaskStatus.RUNNING}
        ):
            db.execute(
                "UPDATE tasks SET clarification_due_at=NULL WHERE id=?", (task.id,)
            )
            db.commit()
            return False
        due = deadline(task, question)
        if due > now:
            db.execute(
                "UPDATE tasks SET clarification_due_at=? WHERE id=?",
                (due.isoformat(timespec="microseconds"), task.id),
            )
            db.commit()
            return False
        if (
            question.get("task_id", task.id) != task.id
            or question.get("task_status", task.status.value) != task.status.value
            or question.get("task_phase", task.phase.value) != task.phase.value
        ):
            raise ClarificationConflict("clarification_phase_changed")
        run_id = question.get("run_id")
        if run_id:
            run = _verified_run(
                db, storage, task, run_id, "waiting_input", check_environment=False
            )
            append_event(
                db,
                run.job_id,
                "task.blocked",
                "waiting_input",
                now.isoformat(),
                "clarification_timeout",
            )
        elif storage.one_shot_active(db, task.id) or claim_attempt(
            db, storage, task.id
        ):
            raise ClarificationConflict("claim_lost")
        question.setdefault("task_phase", task.phase.value)
        question.setdefault("phase_started_at", task.phase_started_at)
        question.update(
            escalated=True,
            escalated_at=now.isoformat(),
            escalation_reason="clarification_timeout",
        )
        task.set_phase(TaskPhase.BLOCKED)
        stamp = now.replace(tzinfo=None).isoformat()
        db.execute(
            "UPDATE tasks SET metadata=?,phase=?,phase_started_at=?,updated_at=?,"
            "clarification_due_at=NULL WHERE id=?",
            (json.dumps(task.metadata), task.phase.value, stamp, stamp, task.id),
        )
        db.commit()
        return True


def escalate_overdue(storage: ProjectStorage, now: datetime) -> int:
    """Block overdue tasks without answering, claiming or dispatching work."""
    total = 0
    cursor = 0
    while True:
        with storage._get_connection() as db:
            rows = db.execute(
                "SELECT rowid,id FROM tasks WHERE clarification_due_at<=? AND rowid>? "
                "ORDER BY rowid LIMIT 128",
                (
                    now.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                    cursor,
                ),
            ).fetchall()
        for row in rows:
            cursor = row["rowid"]
            try:
                total += int(_escalate_one(storage, row["id"], now))
            except (
                ClarificationConflict,
                StateTransitionError,
                ValidationError,
                ValueError,
                KeyError,
                TypeError,
                OverflowError,
            ):
                logger.warning("Skipped an inconsistent project clarification")
        if len(rows) < 128:
            return total
