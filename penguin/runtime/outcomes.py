"""Keep execution, independent acceptance, human review and delivery separate."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from .actions import action_hold
from .attempts import claim_attempt, is_local_operator
from .lifecycle.review import Evidence
from .persistence import append_event
from .runs import public_status
from .verification_plans import Acceptance, OperatorCheckRequired, assess, verify

if TYPE_CHECKING:
    import sqlite3

    from penguin.project.models import Task
    from penguin.project.storage import ProjectStorage

__all__ = [
    "Completion",
    "completion",
    "prepare_file_review",
    "record_review_decision",
    "verified_evidence",
]


@dataclass(frozen=True)
class Completion:
    """A fresh operator view. Reading it never executes a validator program."""

    run_id: str
    execution: str
    acceptance: Acceptance
    review: str
    delivery: str
    unresolved_actions: int

    def public_view(self) -> dict[str, Any]:
        """Publish only bounded identities, counts and outcome codes."""
        return {
            "run_id": self.run_id,
            "execution": self.execution,
            "acceptance": self.acceptance.status,
            "review": self.review,
            "delivery": self.delivery,
            "unresolved_actions": self.unresolved_actions,
            "criteria": self.acceptance.criteria,
            "report_id": self.acceptance.report_id,
            "checks": [c.public_view() for c in self.acceptance.checks],
        }


def completion(storage: ProjectStorage, run_id: str) -> Completion | None:
    """Read one committed state, then evaluate only the pinned input identities."""
    with storage._get_connection() as db:
        db.execute("BEGIN")
        row = db.execute(
            """SELECT r.kind,r.status,r.task_id,v.decision,
               EXISTS(SELECT 1 FROM verification_submissions
                      WHERE run_id=r.job_id) AS awaiting,
               (SELECT COUNT(*) FROM run_actions WHERE run_id=r.job_id
                AND review_required=1) AS unresolved
               FROM runtime_jobs r LEFT JOIN run_reviews v ON v.run_id=r.job_id
               WHERE r.job_id=?""",
            (run_id,),
        ).fetchone()
        if not row:
            return None
        delivery = "not_applicable"
        if row["kind"] == "scheduled_job":
            # Events outlive the gateway's bounded metadata history.
            last = db.execute(
                "SELECT type FROM run_events WHERE run_id=? AND type LIKE 'delivery.%' "
                "ORDER BY sequence DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            delivery = last["type"].split(".", 1)[1] if last else "not_attempted"
            if (
                not last
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='gateway_runs'"
                ).fetchone()
            ):
                imported = db.execute(
                    "SELECT delivery_status FROM gateway_runs WHERE run_id=?",
                    (run_id,),
                ).fetchone()
                if imported:
                    delivery = imported["delivery_status"]
        review = row["decision"] or (
            "pending" if row["status"] == "pending_review" else "none"
        )
        if row["awaiting"]:
            review = "awaiting_verification"
        return Completion(
            run_id,
            public_status(row["status"]),
            assess(db, storage, run_id, row["task_id"]),
            review,
            delivery,
            row["unresolved"],
        )


def prepare_file_review(
    storage: ProjectStorage,
    task: Task,
    *,
    executor_id: str,
    task_prompt: str | None,
    response: str,
    context: dict[str, Any],
) -> None:
    """Run passive readers on first submission. Never execute code on worker input."""
    from penguin.project.exceptions import StateTransitionError, VerificationPending

    task_id = task.id
    reference = context.get("run_id")
    with storage._get_connection() as db:
        if not db.execute(
            "SELECT 1 FROM verification_plans WHERE task_id=?", (task_id,)
        ).fetchone():
            return
        claim = claim_attempt(db, storage, task_id)
        run_id = claim.job_id if claim else reference
        if not run_id or (reference and run_id != reference):
            return
        if (
            not claim
            and not db.execute(
                "SELECT 1 FROM runtime_jobs WHERE job_id=? AND task_id=?",
                (run_id, task_id),
            ).fetchone()
        ):
            return
        if db.execute(
            "SELECT 1 FROM verification_reports WHERE run_id=?", (run_id,)
        ).fetchone():
            return
    try:
        verify(storage, run_id, files_only=True)
    except OperatorCheckRequired as exc:
        if claim:
            from .submissions import await_verification

            await_verification(
                storage, task, claim, executor_id, task_prompt, response, context
            )
        raise VerificationPending(task_id, run_id) from exc
    except (ValueError, OSError, RuntimeError) as exc:
        raise StateTransitionError(
            "Review requires current operator verification for this Run",
            "running",
            "pending_review",
            task_id,
        ) from exc


def verified_evidence(
    acceptance: Acceptance,
    prior: list[Evidence],
    *,
    recipe: str | None,
    reported_change: bool,
) -> list[Evidence]:
    """Bridge successful reader and regression evidence into the task contract."""
    if not acceptance.required or acceptance.status != "verified":
        return []
    present = {e.evidence_type for e in prior}
    items = []
    results = acceptance.checks
    changed = sorted(
        {name for c in results for name in c.details.get("changed_files", [])}
    )
    if changed and not reported_change and "change" not in present:
        items.append(
            Evidence(
                "change",
                "recorded",
                {"paths": changed, "summary": "Compared with the approved base."},
            )
        )
    if "test" not in present:
        count = sum(c.counts.get("executed", 1) for c in results)
        items.append(
            Evidence(
                "test",
                "validated",
                {
                    "command": "Penguin verification",
                    "executed": count,
                    "exit_code": 0,
                    "timestamp": max(c.observed_at for c in results),
                    "summary": (
                        f"{len(results)} approved criteria met. "
                        "See the verification report for baseline failures."
                    ),
                    "report_id": acceptance.report_id,
                },
            )
        )
    if "acceptance" not in present:
        items.append(
            Evidence(
                "acceptance",
                "validated",
                {
                    "checks": [
                        {
                            "criterion": c.criterion,
                            "status": "covered_by_test_evidence",
                            "evidence_id": c.evidence_id,
                            "checker": c.checker,
                        }
                        for c in results
                    ]
                },
            )
        )
    if not recipe and "usage" not in present:
        items.append(
            Evidence(
                "usage",
                "validated",
                {
                    "summary": "Approved downstream reader or CLI checks passed.",
                    "steps": len(results),
                    "report_id": acceptance.report_id,
                },
            )
        )
    return items


def record_review_decision(
    db: sqlite3.Connection, storage: ProjectStorage, task: Task, previous: str
) -> None:
    """Revalidate submitted inputs at approval, under the task writer lock."""
    from penguin.project.exceptions import StateTransitionError

    target = task.status.value
    if previous == target or (previous != "pending_review" and target != "completed"):
        return
    row = db.execute(
        """SELECT v.*,r.status FROM run_reviews v
           JOIN runtime_jobs r ON r.job_id=v.run_id
           WHERE v.task_id=? AND v.decision='pending' ORDER BY v.rowid DESC LIMIT 1""",
        (task.id,),
    ).fetchone()
    configured = db.execute(
        "SELECT 1 FROM verification_plans WHERE task_id=?", (task.id,)
    ).fetchone()
    transition = task.transition_history[-1] if task.transition_history else None
    approved = (
        target == "completed"
        and previous == "pending_review"
        and is_local_operator()
        and task.reviewed_by
        and task.reviewed_by.strip()
        and task.reviewed_at
        and transition
        and transition.from_state.value == previous
        and transition.to_state.value == target
        and transition.user_id == task.reviewed_by
        and transition.reason == "Approved by reviewer"
    )
    if target == "completed":
        if action_hold(db, f"task:{task.id}"):
            raise StateTransitionError(
                "Reconcile outstanding actions before approval",
                previous,
                target,
                task.id,
            )
        if configured or (row and row["report_id"]):
            submission = db.execute(
                "SELECT timestamp FROM state_transitions WHERE task_id=? "
                "AND to_state='pending_review' ORDER BY id DESC LIMIT 1",
                (task.id,),
            ).fetchone()
            if (
                not row
                or not approved
                or not submission
                or len(task.transition_history) < 2
                or task.transition_history[-2].timestamp != submission["timestamp"]
            ):
                raise StateTransitionError(
                    "An explicit reviewer decision is required",
                    previous,
                    target,
                    task.id,
                )
            acceptance = assess(db, storage, row["run_id"], task.id)
            if (
                acceptance.status != "verified"
                or acceptance.report_id != row["report_id"]
                or [c.criterion for c in acceptance.checks] != task.acceptance_criteria
                or db.execute(
                    "SELECT 1 FROM runtime_jobs WHERE task_id=? AND kind IN "
                    "('task_execution','runmode_task') AND rowid > "
                    "(SELECT rowid FROM runtime_jobs WHERE job_id=?) LIMIT 1",
                    (task.id, row["run_id"]),
                ).fetchone()
            ):
                raise StateTransitionError(
                    "Verification changed since review was requested",
                    previous,
                    target,
                    task.id,
                )
    if not row:
        return
    decision = "changes_requested" if target == "active" else "closed"
    if approved:
        decision = "approved"
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "UPDATE run_reviews SET decision=?,reviewer=?,decided_at=? WHERE run_id=?",
        (decision, task.reviewed_by, now, row["run_id"]),
    )
    append_event(db, row["run_id"], f"review.{decision}", row["status"], now)
