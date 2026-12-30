"""Read Run history from the project database without exposing private job data."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Sequence
    from pathlib import Path

    from penguin.project.runtime_jobs import RuntimeJobRecord
    from penguin.project.storage import ProjectStorage

    from .action_files import FileObservation
    from .actions import Action, ActionResolution
    from .connectors import KeyedConnector
    from .evidence import TaskEvidence
    from .outcomes import Completion
    from .verification_plans import Acceptance
    from .verifiers import Check

__all__ = ["Run", "RunEvent", "Runs", "public_status"]

_ALIASES = {
    "pending": "queued",
    "cancel_requested": "cancelling",
    "completed": "succeeded",
}
_TOKEN = re.compile(r"[a-zA-Z0-9_.:-]{1,256}")


def public_status(status: str) -> str:
    """Keep waiting and review outcomes distinct from successful completion."""
    return _ALIASES.get(status, status)


def _token(value: str | None) -> str | None:
    return value if value and _TOKEN.fullmatch(value) else None


@dataclass(frozen=True)
class Run:
    """An execution attempt. Result text, metadata and ownership stay private."""

    run_id: str
    kind: str
    status: str
    status_reason: str | None
    project_id: str | None
    task_id: str | None
    session_id: str | None
    agent_id: str | None
    environment_id: str | None
    parent_run_id: str | None
    attempt_number: int
    idempotency_key: str | None
    started_at: str
    updated_at: str
    finished_at: str | None
    heartbeat_at: str | None
    cancel_requested: bool
    cancel_requested_at: str | None

    @classmethod
    def from_record(cls, record: RuntimeJobRecord) -> Run:
        """Use a field allowlist so job internals cannot become public by accident."""
        return cls(
            run_id=record.job_id,
            kind=_token(record.kind) or "unknown",
            status=_token(public_status(record.status)) or "unknown",
            status_reason=_token(record.status_reason),
            project_id=record.project_id,
            task_id=record.task_id,
            session_id=_token(record.session_id),
            agent_id=_token(record.agent_id),
            environment_id=_token(record.environment_id),
            parent_run_id=_token(record.parent_run_id),
            attempt_number=record.attempt_number,
            idempotency_key=_token(record.idempotency_key),
            started_at=record.started_at,
            updated_at=record.updated_at,
            finished_at=record.finished_at,
            heartbeat_at=record.heartbeat_at,
            cancel_requested=record.cancel_requested,
            cancel_requested_at=record.cancel_requested_at,
        )

    def to_dict(self) -> dict[str, Any]:
        """Include stable public links without exposing database identifiers."""
        prefix = f"/api/v1/runs/{quote(self.run_id, safe='')}"
        links = {
            key: f"{prefix}/{key}"
            for key in ("events", "evidence", "actions", "completion")
        }
        if self.task_id:
            links["task"] = f"/api/v1/tasks/{quote(self.task_id, safe='')}"
        return {**asdict(self), "id": self.run_id, "links": links}


@dataclass(frozen=True)
class RunEvent:
    """A committed lifecycle transition with a durable pagination cursor."""

    event_id: str
    sequence: int
    timestamp: str
    run_id: str
    type: str
    status: str
    reason: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> RunEvent:
        """Return the bounded lifecycle fact with the public status vocabulary."""
        return cls(
            event_id=row["event_id"],
            sequence=row["sequence"],
            timestamp=row["timestamp"],
            run_id=row["run_id"],
            type=_token(row["type"]) or "run.updated",
            status=_token(public_status(row["status"])) or "unknown",
            reason=_token(row["reason"]),
        )


class Runs:
    """Python API for the current workspace's Run history."""

    def __init__(self, storage: ProjectStorage) -> None:
        self.storage = storage

    def get(self, run_id: str) -> Run | None:
        """Find one attempt, including attempts started by an older server."""
        record = self.storage.get_runtime_job(run_id)
        return Run.from_record(record) if record else None

    def actions(
        self, run_id: str, *, limit: int = 100, offset: int = 0
    ) -> list[Action]:
        """List durable intents and receipts without exposing arguments or output."""
        from .actions import list_actions

        with self.storage._get_connection() as db:
            return list_actions(db, run_id, limit=limit, offset=offset)

    def approve_checks(self, task_id: str, checks: Sequence[Check]) -> str:
        """Pin one operator-owned verifier per task criterion before execution."""
        from .verification_plans import approve_checks

        return approve_checks(self.storage, task_id, checks)

    def verify(self, run_id: str) -> Acceptance:
        """Run the approved checks locally and retain new immutable observations."""
        from .verification_plans import verify

        return verify(self.storage, run_id)

    def completion(self, run_id: str) -> Completion | None:
        """Inspect execution, independent acceptance, review and delivery."""
        from .outcomes import completion

        return completion(self.storage, run_id)

    async def reconcile_connector(
        self,
        run_id: str,
        operation_id: str,
        connector: KeyedConnector,
        payload: bytes,
        *,
        retry: bool = False,
    ) -> str:
        """Ask a trusted recipient for a receipt under current permissions."""
        from .connectors import reconcile_connector

        return await reconcile_connector(
            self.storage, run_id, operation_id, connector, payload, retry=retry
        )

    def reconcile_files(
        self, run_id: str, operation_id: str, *, root: Path
    ) -> list[FileObservation]:
        """Compare a held edit under the operator's currently authorized root."""
        from .action_files import reconcile_files

        return reconcile_files(self.storage, run_id, operation_id, root)

    def resolve_action(
        self,
        run_id: str,
        operation_id: str,
        decision: ActionResolution,
        *,
        proof: str,
    ) -> Action:
        """Settle an uncertain effect after an independent operator observation."""
        from .actions import resolve_action

        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            action = resolve_action(db, run_id, operation_id, decision, proof)
            db.commit()
            return action

    def evidence(self, run_id: str) -> list[TaskEvidence]:
        """Read workspace-local evidence including bounded private review details."""
        from .evidence import list_evidence

        with self.storage._get_connection() as db:
            return list_evidence(db, run_id)

    def cancel(self, run_id: str) -> Run | None:
        """Persist one cooperative stop request, whoever owns the live attempt."""
        from .lifecycle import LifecyclePolicy, evaluate_cancel_request
        from .persistence import write_job

        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM runtime_jobs WHERE job_id=?", (run_id,)
            ).fetchone()
            if row is None:
                return None
            record = self.storage._row_to_runtime_job(row)
            if record.terminal or record.cancel_requested:
                return Run.from_record(record)
            now = datetime.now(timezone.utc)
            decision = evaluate_cancel_request(
                record, owner_exited=False, policy=LifecyclePolicy(), now=now
            )
            if (
                decision is None
                or record.process_owner is None
                or record.kind
                not in {
                    "task_execution",
                    "runmode_task",
                    "automation",
                    "scheduled_job",
                    "session_goal",
                }
            ):
                raise ValueError("This attempt cannot accept cancellation")
            record = replace(
                record,
                cancel_requested=True,
                cancel_requested_at=now.isoformat(),
                updated_at=now.isoformat(),
                status=decision.status,
                status_reason=decision.reason,
            )
            write_job(db, record)
            db.commit()
            return Run.from_record(record)

    def list(
        self,
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        needs_attention: bool = False,
    ) -> list[Run]:
        """Filter before limiting, including legacy spellings of public statuses."""
        query = "SELECT * FROM runtime_jobs WHERE 1=1"
        params: list[Any] = []
        if needs_attention:
            query += (
                " AND (EXISTS(SELECT 1 FROM run_actions a WHERE "
                "a.run_id=runtime_jobs.job_id AND a.review_required=1) "
                "OR EXISTS(SELECT 1 FROM verification_submissions s "
                "WHERE s.run_id=runtime_jobs.job_id))"
            )
        for column, value in (("project_id", project_id), ("task_id", task_id)):
            if value is not None:
                query += f" AND {column}=?"
                params.append(value)
        if status is not None:
            status = public_status(status)
            aliases = [key for key, name in _ALIASES.items() if name == status]
            query += (
                " AND status IN (" + ",".join("?" for _ in [status, *aliases]) + ")"
            )
            params.extend([status, *aliases])
        query += " ORDER BY started_at DESC, job_id DESC LIMIT ?"
        params.append(min(500, max(1, limit)))
        with self.storage._get_connection() as db:
            return [
                Run.from_record(self.storage._row_to_runtime_job(row))
                for row in db.execute(query, params)
            ]

    def events(
        self, run_id: str, *, after: int = 0, limit: int = 100
    ) -> list[RunEvent]:
        """Read attempts in ascending commit order after an exclusive cursor."""
        with self.storage._get_connection() as db:
            rows = db.execute(
                "SELECT * FROM run_events WHERE run_id=? AND sequence>? "
                "ORDER BY sequence LIMIT ?",
                (run_id, max(after, 0), min(500, max(1, limit))),
            )
            return [RunEvent.from_row(row) for row in rows]
