"""Durable, payload-free tool intents, receipts and operator decisions."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from penguin.system.execution_context import get_current_execution_context
from penguin.system.process_owner import local_process_owner, owner_has_exited

if TYPE_CHECKING:
    import sqlite3

    from penguin.project.storage import ProjectStorage
    from penguin.tools.runtime import ToolCall

__all__ = [
    "Action",
    "ActionBlocked",
    "ActionJournal",
    "ActionResolution",
    "action_hold",
    "close_actions",
    "ensure_action_schema",
    "held_task_ids",
    "list_actions",
    "resolve_action",
]

ActionResolution = Literal["applied", "not_applied"]
_SUCCESS = {"completed", "succeeded", "pending_review"}
_NON_MUTATING = {"read", "signal"}


class ActionBlocked(RuntimeError):
    """A tool cannot run or settle safely under the caller's authority."""


@dataclass(frozen=True)
class Action:
    """One invocation. Neither arguments, provider IDs nor output are published."""

    operation_id: str
    run_id: str
    tool: str
    effect: str
    input_digest: str
    scope_digest: str
    authorization_digest: str | None
    authorized_at: str | None
    generation: int
    state: str
    created_at: str
    dispatched_at: str | None
    finished_at: str | None
    result_status: str | None
    result_digest: str | None
    review_required: bool
    resolution: str | None
    resolved_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Action:
        """Publish only fields in the public record."""
        fields = {key: row[key] for key in cls.__dataclass_fields__}
        fields["review_required"] = bool(fields["review_required"])
        return cls(**fields)


def ensure_action_schema(db: sqlite3.Connection) -> None:
    """Install the journal inside the workspace writer transaction."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS run_actions (
            operation_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
            work_key TEXT NOT NULL, tool TEXT NOT NULL, effect TEXT NOT NULL,
            input_digest TEXT NOT NULL, scope_digest TEXT NOT NULL,
            authorization_digest TEXT, authorized_at TEXT,
            generation INTEGER NOT NULL, state TEXT NOT NULL,
            created_at TEXT NOT NULL, dispatched_at TEXT, finished_at TEXT,
            result_status TEXT, result_digest TEXT,
            review_required INTEGER NOT NULL DEFAULT 0,
            resolution TEXT, resolved_at TEXT, resolution_proof TEXT
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_actions_run ON run_actions(run_id)")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_actions_work ON run_actions"
        "(work_key,review_required,state)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_actions_review ON run_actions(work_key) "
        "WHERE review_required=1"
    )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _digest(value: Any) -> str:
    # Do not use repr, default=str or a truncated preview as a retry identity.
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _event(db: sqlite3.Connection, run_id: str, state: str, at: str) -> None:
    from .persistence import append_event

    status = db.execute(
        "SELECT status FROM runtime_jobs WHERE job_id=?", (run_id,)
    ).fetchone()["status"]
    append_event(db, run_id, f"action.{state}", status, at)


def list_actions(
    db: sqlite3.Connection, run_id: str, *, limit: int = 100, offset: int = 0
) -> list[Action]:
    """Return invocations in durable intent order, including interrupted reads."""
    return [
        Action.from_row(row)
        for row in db.execute(
            "SELECT * FROM run_actions WHERE run_id=? ORDER BY rowid LIMIT ? OFFSET ?",
            (run_id, min(500, max(1, limit)), max(offset, 0)),
        )
    ]


def _work_key(db: sqlite3.Connection, run: sqlite3.Row) -> str:
    """Hold related work across fresh model call IDs and worker generations."""
    if run["task_id"]:
        return f"task:{run['task_id']}"
    if run["kind"] in {"scheduled_job", "session_goal"}:
        key = run["idempotency_key"]
        if key and key.startswith(("schedule:", "goal:")):
            return key.rsplit(":", 1)[0]
    if run["kind"] == "automation":
        row = db.execute(
            "SELECT automation_id FROM automation_runs WHERE run_id=?",
            (run["job_id"],),
        ).fetchone()
        if row:
            return f"automation:{row['automation_id']}"
    return f"run:{run['job_id']}"


_HELD_WORK = """
    SELECT work_key FROM run_actions WHERE review_required=1
    UNION ALL
    SELECT a.work_key FROM runtime_jobs r JOIN run_actions a ON a.run_id=r.job_id
    WHERE r.status IN ('pending','queued','starting','running',
                       'cancelling','cancel_requested','waiting_input')
      AND a.run_id IS NOT :current_run
      AND a.effect NOT IN ('read','signal')
      AND a.state IN ('prepared','dispatching','acknowledged')
"""


def held_task_ids(db: sqlite3.Connection) -> set[str]:
    """Read the same exclusions as the atomic claim for an entire ready list."""
    rows = db.execute(
        f"SELECT DISTINCT work_key FROM ({_HELD_WORK}) WHERE work_key GLOB 'task:*'",
        {"current_run": None},
    )
    return {row["work_key"].removeprefix("task:") for row in rows}


def action_hold(
    db: sqlite3.Connection, work_key: str, *, current_run: str | None = None
) -> bool:
    """Block related work even before the recovery sweep can declare an exit.

    An acknowledged write may still be missing its enclosing checkpoint.
    Only its original Run can continue, including a clarification resume.
    A review hold applies to every Run, including its original owner.
    """
    return (
        db.execute(
            f"SELECT 1 FROM ({_HELD_WORK}) WHERE work_key=:key LIMIT 1",
            {"key": work_key, "current_run": current_run},
        ).fetchone()
        is not None
    )


def _interrupt(db: sqlite3.Connection, row: sqlite3.Row, run_id: str, at: str) -> None:
    state = "not_dispatched" if row["state"] == "prepared" else "unknown"
    if row["effect"] in _NON_MUTATING and state == "unknown":
        state = "interrupted"
    db.execute(
        "UPDATE run_actions SET state=?, finished_at=?, review_required=? "
        "WHERE operation_id=?",
        (state, at, state == "unknown", row["operation_id"]),
    )
    _event(db, run_id, state, at)


def close_actions(db: sqlite3.Connection, run_id: str, status: str, at: str) -> None:
    """Fence this worker and reconcile its last durable boundary atomically."""
    pending = db.execute(
        "SELECT * FROM run_actions WHERE run_id=? AND state IN "
        "('prepared','dispatching')",
        (run_id,),
    ).fetchall()
    if status in _SUCCESS | {"waiting_input"} and (
        pending
        or db.execute(
            "SELECT 1 FROM run_actions WHERE run_id=? AND review_required=1",
            (run_id,),
        ).fetchone()
    ):
        raise ActionBlocked("action_requires_review")
    db.execute("UPDATE runtime_jobs SET action_owner=NULL WHERE job_id=?", (run_id,))
    for row in pending:
        _interrupt(db, row, run_id, at)
    # A worker can die after acknowledging a write but before checkpointing
    # the model turn. Even a replacement with entirely new call IDs must stop.
    if status not in _SUCCESS | {"waiting_input"}:
        held = db.execute(
            """UPDATE run_actions SET review_required=1 WHERE run_id=?
               AND effect NOT IN ('read','signal') AND state='acknowledged'
               AND resolution IS NULL""",
            (run_id,),
        )
        if held.rowcount:
            _event(db, run_id, "review_required", at)


def resolve_action(
    db: sqlite3.Connection,
    run_id: str,
    operation_id: str,
    decision: ActionResolution,
    proof: str,
) -> Action:
    """Record an operator's observation once. Never execute or resurrect a Run."""
    from penguin.project.runtime_jobs import TERMINAL_RUNTIME_JOB_STATUSES

    from .attempts import require_local_operator

    require_local_operator()
    if (
        decision not in {"applied", "not_applied"}
        or not isinstance(proof, str)
        or not 1 <= len(proof.strip()) <= 2048
    ):
        raise ValueError("Provide an outcome and a bounded evidence reference")
    row = db.execute(
        """SELECT a.*, r.status FROM run_actions a JOIN runtime_jobs r
           ON r.job_id=a.run_id WHERE a.run_id=? AND a.operation_id=?""",
        (run_id, operation_id),
    ).fetchone()
    if not row or row["status"] not in TERMINAL_RUNTIME_JOB_STATUSES:
        raise ValueError("A settled Run and matching action are required")
    if not row["review_required"]:
        if row["resolution"] == decision and row["resolution_proof"] == proof:
            return Action.from_row(row)
        raise ValueError("This action is not awaiting a decision")
    connector = db.execute(
        "SELECT retry_owner,receipt_digest FROM action_connectors WHERE operation_id=?",
        (operation_id,),
    ).fetchone()
    if connector:
        owner = connector["retry_owner"]
        if owner and not owner_has_exited(json.loads(owner)):
            raise ValueError("A connector reconciliation is still in progress")
        if connector["receipt_digest"] and decision != "applied":
            raise ValueError("This effect already has a recipient receipt")
    at = _now()
    db.execute(
        "UPDATE run_actions SET resolution=?,resolved_at=?,resolution_proof=?,"
        "review_required=0 WHERE operation_id=?",
        (decision, at, proof, operation_id),
    )
    _event(db, run_id, f"resolved_{decision}", at)
    return Action.from_row(
        db.execute(
            "SELECT * FROM run_actions WHERE operation_id=?", (operation_id,)
        ).fetchone()
    )


class ActionJournal:
    """Authority for one execution scope. Every transition checks its generation."""

    def __init__(self, storage: ProjectStorage, run_id: str) -> None:
        self.storage = storage
        self.run_id = run_id
        self._token = uuid.uuid4().hex
        self._generation: int | None = None
        self._closed = False
        self.stop_reason: str | None = None

    def _live(self, db: sqlite3.Connection) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM runtime_jobs WHERE job_id=?", (self.run_id,)
        ).fetchone()
        if (
            self._closed
            or not row
            or row["status"] != "running"
            or row["cancel_requested"]
            or row["action_owner"] != self._token
            or json.loads(row["process_owner"] or "null") != local_process_owner()
        ):
            raise ActionBlocked("lost_action_owner")
        return row

    def acquire(self) -> None:
        """Acquire one generation before admitting any worker operation."""
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            claimed = db.execute(
                """UPDATE runtime_jobs SET action_owner=?,
                       action_generation=action_generation+1
                   WHERE job_id=? AND status='running' AND cancel_requested=0
                     AND action_owner IS NULL""",
                (self._token, self.run_id),
            )
            if not claimed.rowcount:
                raise ActionBlocked("lost_action_owner")
            run = self._live(db)
            if action_hold(db, _work_key(db, run), current_run=self.run_id):
                raise ActionBlocked("action_requires_review")
            db.commit()
            self._generation = run["action_generation"]

    def release(self) -> None:
        """Fence any outstanding callbacks, including copied async contexts."""
        self._closed = True
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # A copied context may outlive the callback that created it.
            # Relinquishing the lease must never permit a second dispatch.
            if db.execute(
                "SELECT 1 FROM runtime_jobs WHERE job_id=? AND action_owner=? "
                "AND status='running'",
                (self.run_id, self._token),
            ).fetchone():
                for row in db.execute(
                    "SELECT operation_id, state, effect FROM run_actions "
                    "WHERE run_id=? AND state IN ('prepared','dispatching')",
                    (self.run_id,),
                ).fetchall():
                    _interrupt(db, row, self.run_id, _now())
            db.execute(
                "UPDATE runtime_jobs SET action_owner=NULL WHERE job_id=? "
                "AND action_owner=?",
                (self.run_id, self._token),
            )
            db.commit()

    def check_completion(self) -> None:
        """Prevent a swallowed tool exception from becoming a successful turn."""
        if self.stop_reason:
            raise ActionBlocked(self.stop_reason)
        with self.storage._get_connection() as db:
            current = db.execute(
                "SELECT action_owner,action_generation,status,cancel_requested "
                "FROM runtime_jobs "
                "WHERE job_id=?",
                (self.run_id,),
            ).fetchone()
            if (
                self._closed
                or not current
                or current["action_generation"] != self._generation
                or current["cancel_requested"]
                or (
                    current["action_owner"] != self._token
                    and current["status"] not in _SUCCESS | {"waiting_input"}
                )
            ):
                raise ActionBlocked("lost_action_owner")
            if db.execute(
                "SELECT 1 FROM run_actions WHERE run_id=? AND "
                "(review_required OR state IN ('prepared','dispatching')) LIMIT 1",
                (self.run_id,),
            ).fetchone():
                raise ActionBlocked("action_requires_review")

    def prepare(self, call: ToolCall) -> str:
        """Record intent before dispatch. A repeated effect is never invoked."""
        if self.stop_reason:
            raise ActionBlocked(self.stop_reason)
        ctx = get_current_execution_context()
        principal = ctx.agent_id if ctx else None
        arguments = call.arguments
        if call.source == "responses" and isinstance(arguments, str):
            try:
                parsed = json.loads(arguments)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                arguments = parsed
        identity = _digest([call.name, arguments])
        scope = _digest(
            [
                principal,
                ctx.session_id if ctx else None,
                ctx.project_root if ctx else None,
                ctx.workspace_root if ctx else None,
                ctx.directory if ctx else None,
                ctx.permission_mode if ctx else None,
                ctx.allowed_roots if ctx else None,
                call.resources,
            ]
        )
        # ActionXML IDs are positions within a single message. Different
        # arguments in another turn must not collide with the first position.
        key = [self.run_id, principal, call.source, call.parent_call_id, call.id]
        if call.source == "action_xml" or (
            call.source == "internal" and call.id == "direct"
        ):
            key.append(identity)
        if (
            call.source == "responses"
            and isinstance(call.raw, dict)
            and not any(
                call.raw.get(k) for k in ("call_id", "tool_call_id", "item_id", "id")
            )
        ):
            key[-1] = identity
        if call.effect in _NON_MUTATING:
            key.append(uuid.uuid4().hex)
        operation_id = "op_" + _digest(key)
        tool = call.name if re.fullmatch(r"[\w.:-]{1,128}", call.name) else "unknown"
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = self._live(db)
            work = _work_key(db, run)
            prior = db.execute(
                "SELECT * FROM run_actions WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if prior:
                if prior["input_digest"] != identity or prior["scope_digest"] != scope:
                    raise ActionBlocked("action_identity_conflict")
                raise ActionBlocked("action_already_recorded")
            if call.effect not in _NON_MUTATING:
                if action_hold(db, work, current_run=self.run_id):
                    raise ActionBlocked("action_requires_review")
                if db.execute(
                    """SELECT 1 FROM run_actions WHERE work_key=? AND input_digest=?
                       AND ((? AND resolution='applied') OR
                            (run_id=? AND generation<? AND state='acknowledged'))
                       LIMIT 1""",
                    (
                        work,
                        identity,
                        bool(run["task_id"] or run["kind"] == "session_goal"),
                        self.run_id,
                        run["action_generation"],
                    ),
                ).fetchone():
                    raise ActionBlocked("action_already_applied")
            at = _now()
            db.execute(
                """INSERT INTO run_actions(operation_id,run_id,work_key,tool,
                       effect,input_digest,scope_digest,generation,state,created_at)
                   VALUES (?,?,?,?,?,?,?,?,'prepared',?)""",
                (
                    operation_id,
                    self.run_id,
                    work,
                    tool,
                    call.effect,
                    identity,
                    scope,
                    run["action_generation"],
                    at,
                ),
            )
            _event(db, self.run_id, "prepared", at)
            db.commit()
        return operation_id

    def require_dispatch(
        self, db: sqlite3.Connection, operation_id: str
    ) -> sqlite3.Row:
        """Recheck ownership at the effect boundary, including after approvals."""
        run = self._live(db)
        row = db.execute(
            "SELECT * FROM run_actions WHERE operation_id=? AND run_id=? "
            "AND generation=? AND state='dispatching'",
            (operation_id, self.run_id, run["action_generation"]),
        ).fetchone()
        if not row:
            raise ActionBlocked("lost_action_owner")
        return row

    def authorize(
        self,
        operation_id: str,
        name: str,
        arguments: dict[str, Any],
        resources: list[str],
    ) -> None:
        """Record the concrete permission boundary, never a reusable grant."""
        digest = _digest([name, arguments, resources])
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.require_dispatch(db, operation_id)
            if action_hold(db, row["work_key"], current_run=self.run_id):
                raise ActionBlocked("action_requires_review")
            if row["authorization_digest"] not in (None, digest):
                raise ActionBlocked("action_scope_changed")
            db.execute(
                "UPDATE run_actions SET authorization_digest=?,authorized_at=? "
                "WHERE operation_id=?",
                (digest, _now(), operation_id),
            )
            db.commit()

    def dispatch(self, operation_id: str) -> None:
        """Cross the last durable boundary before invoking external code."""
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            run = self._live(db)
            if action_hold(db, _work_key(db, run), current_run=self.run_id):
                raise ActionBlocked("action_requires_review")
            at = _now()
            changed = db.execute(
                "UPDATE run_actions SET state='dispatching',dispatched_at=? "
                "WHERE run_id=? AND operation_id=? AND generation=? "
                "AND state='prepared'",
                (at, self.run_id, operation_id, run["action_generation"]),
            )
            if not changed.rowcount:
                raise ActionBlocked("action_already_recorded")
            _event(db, self.run_id, "dispatching", at)
            db.commit()

    def finish(
        self,
        operation_id: str,
        *,
        status: str | None = None,
        result_digest: str | None = None,
        rejected: bool = False,
    ) -> str:
        """Record the adapter receipt. No receipt implies an uncertain effect."""
        if status not in {None, "completed", "cancelled", "error", "requires_approval"}:
            raise ValueError("Expected a normalized tool outcome")
        if result_digest is not None and not re.fullmatch(
            "[a-f0-9]{64}", result_digest
        ):
            raise ValueError("Expected a SHA-256 tool result digest")
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.require_dispatch(db, operation_id)
            state = "acknowledged"
            if rejected:
                state = "rejected"
            elif status != "completed":
                state = "interrupted" if row["effect"] in _NON_MUTATING else "unknown"
            at = _now()
            db.execute(
                "UPDATE run_actions SET state=?,finished_at=?,result_status=?,"
                "result_digest=?,review_required=? WHERE operation_id=?",
                (state, at, status, result_digest, state == "unknown", operation_id),
            )
            _event(db, self.run_id, state, at)
            db.commit()
            return state
