"""Operator-pinned criteria and immutable, per-Run verification observations."""

from __future__ import annotations

import json
import re
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from penguin.daemon.state import Layout, indirect
from penguin.system.atomic_storage import atomic_write_text

from .actions import action_hold
from .attempts import require_local_operator
from .persistence import append_event
from .verifiers import (
    Check,
    CodeCheck,
    FileCheck,
    Finding,
    capture,
    check_file,
    digest,
    read_input,
    validator_bytes,
)

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Sequence

    from penguin.project.storage import ProjectStorage

__all__ = [
    "Acceptance",
    "CheckResult",
    "OperatorCheckRequired",
    "approve_checks",
    "approve_checks_file",
    "assess",
    "ensure_verification_schema",
    "verify",
]

_CONTROL_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


class OperatorCheckRequired(ValueError):
    """A check would execute project code and needs an explicit local request."""


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _Plan(_Record):
    task_id: str
    root: Path
    checks: tuple[Check, ...] = Field(min_length=1, max_length=50)
    pins: tuple[str, ...]


class CheckResult(_Record):
    """Provenance for one criterion. Human review remains independent."""

    evidence_id: str
    criterion: str
    ordinal: int
    checker: str
    validator_digest: str
    input_digest: str | None
    revision: str | None
    observed_at: str
    status: Literal["passed", "failed", "unavailable", "stale"]
    reason: str
    counts: dict[str, int]
    details: dict[str, Any]

    def public_view(self) -> dict[str, Any]:
        """Keep criterion text, paths, test names and command details private."""
        return self.model_dump(exclude={"criterion", "details"})


class _Report(_Record):
    task_id: str
    run_id: str
    plan_id: str
    results: tuple[CheckResult, ...]


class Acceptance(_Record):
    """Fresh interpretation of observations. Historical reports never change."""

    status: Literal["verified", "unverified", "failed", "unavailable", "stale"]
    required: bool
    criteria: int
    checks: tuple[CheckResult, ...] = ()
    report_id: str | None = None


def ensure_verification_schema(db: sqlite3.Connection) -> None:
    """Reference private, content-pinned files from the Run journal."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS verification_plans (
            task_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, digest TEXT NOT NULL,
            approved_at TEXT NOT NULL
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS verification_reports (
            report_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, plan_id TEXT NOT NULL,
            digest TEXT NOT NULL, created_at TEXT NOT NULL
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_reports_run ON verification_reports(run_id)"
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS run_reviews (
            run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, decision TEXT NOT NULL,
            report_id TEXT, decided_at TEXT, reviewer TEXT
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS verification_submissions (
            run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL UNIQUE,
            request_json TEXT NOT NULL
        )"""
    )


def _task(
    db: sqlite3.Connection, storage: ProjectStorage, task_id: str
) -> tuple[Path, tuple[str, ...]]:
    row = db.execute(
        "SELECT t.acceptance_criteria,p.workspace_path FROM tasks t LEFT JOIN "
        "projects p ON p.id=t.project_id WHERE t.id=?",
        (task_id,),
    ).fetchone()
    if row is None:
        raise ValueError("Unknown task")
    root = Path(row["workspace_path"] or storage.db_path.parent).resolve()
    return root, tuple(json.loads(row["acceptance_criteria"] or "[]"))


def _control(storage: ProjectStorage, root: Path) -> Layout:
    layout = Layout.for_workspace(storage.db_path.parent)
    if (
        layout.directory.is_relative_to(root)
        or layout.directory.is_relative_to(layout.workspace)
        or indirect(layout.directory)
    ):
        raise ValueError("Verification controls must be outside worker roots")
    return layout


def _save(layout: Layout, identity: str, value: _Record) -> str:
    layout.prepare()
    body = value.model_dump_json()
    if len(body.encode()) > 2 * 1024 * 1024:
        raise ValueError("Verification record exceeds the size limit")
    path = layout.directory / f"{identity}.json"
    if path.exists() or indirect(path):
        raise ValueError("Refusing to overwrite verification evidence")
    atomic_write_text(path, body)
    return digest(body.encode())


def _read(layout: Layout, identity: str, expected: str) -> bytes:
    if not re.fullmatch(r"(plan|report)_[a-f0-9]{32}", identity):
        raise ValueError("Invalid verification reference")
    data = read_input(layout.directory / f"{identity}.json", limit=2 * 1024 * 1024)
    if digest(data) != expected:
        raise ValueError("Verification record changed")
    return data


def _load_plan(storage: ProjectStorage, root: Path, row: sqlite3.Row) -> _Plan:
    plan = _Plan.model_validate_json(
        _read(_control(storage, root), row["plan_id"], row["digest"])
    )
    if (
        plan.task_id != row["task_id"]
        or plan.root != root
        or len(plan.checks) != len(plan.pins)
    ):
        raise ValueError("Verification plan does not match the project")
    return plan


def approve_checks_file(storage: ProjectStorage, task_id: str, path: Path) -> str:
    """Load an operator's JSON array from outside both worker roots."""
    require_local_operator()
    path = path.expanduser().absolute()
    with storage._get_connection() as db:
        root, _ = _task(db, storage, task_id)
    if path.is_relative_to(root) or path.is_relative_to(
        storage.db_path.parent.resolve()
    ):
        raise ValueError("Keep the approved check file outside worker roots")
    checks = TypeAdapter(list[Check]).validate_json(read_input(path, limit=1024 * 1024))
    return approve_checks(storage, task_id, checks)


def approve_checks(
    storage: ProjectStorage, task_id: str, checks: Sequence[Check]
) -> str:
    """Approve exactly one check per criterion before a worker owns the task."""
    require_local_operator()
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        root, criteria = _task(db, storage, task_id)
        if not criteria or tuple(c.criterion for c in checks) != criteria:
            raise ValueError("Checks must match all approved criteria in order")
        if (
            not db.execute(
                "SELECT 1 FROM tasks WHERE id=? AND status='active'", (task_id,)
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM runtime_jobs WHERE task_id=? AND status IN "
                "('running','waiting_input','cancelling','cancel_requested',"
                "'pending','queued','starting')",
                (task_id,),
            ).fetchone()
        ):
            raise ValueError("Approve checks before starting the task")
        layout = _control(storage, root)
        pins = tuple(
            digest(validator_bytes(check, root, layout.workspace))
            if isinstance(check, CodeCheck)
            else digest(check.version.encode())
            for check in checks
        )
        plan = _Plan(task_id=task_id, root=root, checks=tuple(checks), pins=pins)
        identity = f"plan_{uuid.uuid4().hex}"
        fingerprint = _save(layout, identity, plan)
        db.execute(
            """INSERT INTO verification_plans VALUES(?,?,?,?)
               ON CONFLICT(task_id) DO UPDATE SET plan_id=excluded.plan_id,
               digest=excluded.digest,approved_at=excluded.approved_at""",
            (task_id, identity, fingerprint, datetime.now(timezone.utc).isoformat()),
        )
        db.commit()
        return identity


def _measure(
    check: Check, pin: str, root: Path, workspace: Path, index: int
) -> CheckResult:
    snapshot = None
    try:
        snapshot = capture(check, root, workspace)
        if snapshot.validator_digest != pin:
            finding = Finding("stale", "validator_changed")
        elif isinstance(check, FileCheck):
            finding = check_file(check, snapshot)
        else:
            from .code_verifier import check_code

            finding = check_code(check, snapshot, root)
    except FileNotFoundError:
        finding = Finding("failed", "missing_input")
    except _CONTROL_ERRORS:
        finding = Finding("unavailable", "input_unavailable")
    return CheckResult(
        evidence_id=f"check_{uuid.uuid4().hex}",
        criterion=check.criterion,
        ordinal=index,
        checker=check.version,
        validator_digest=pin,
        input_digest=snapshot.identity if snapshot else None,
        revision=snapshot.revision if snapshot else None,
        observed_at=datetime.now(timezone.utc).isoformat(),
        status=finding.outcome,
        reason=finding.reason,
        counts=finding.counts,
        details=finding.details,
    )


def _fresh(
    record: CheckResult, check: Check, pin: str, root: Path, workspace: Path
) -> CheckResult:
    if record.input_digest is None:
        return record
    reason = None
    try:
        snapshot = capture(check, root, workspace)
        if (
            record.checker != check.version
            or record.validator_digest != pin
            or snapshot.validator_digest != pin
        ):
            reason = "validator_changed"
        elif (
            record.revision != snapshot.revision
            or record.input_digest != snapshot.identity
        ):
            reason = "input_changed"
    except _CONTROL_ERRORS:
        reason = "input_unavailable"
    if not reason:
        return record
    return record.model_copy(update={"status": "stale", "reason": reason})


def assess(
    db: sqlite3.Connection,
    storage: ProjectStorage,
    run_id: str,
    task_id: str | None,
) -> Acceptance:
    """Read evidence for this exact Run. Always recheck current input identities."""
    if not task_id:
        return Acceptance(status="unverified", required=False, criteria=0)
    row = db.execute(
        "SELECT * FROM verification_plans WHERE task_id=?", (task_id,)
    ).fetchone()
    try:
        root, criteria = _task(db, storage, task_id)
    except _CONTROL_ERRORS:
        return Acceptance(
            status="unavailable" if row else "unverified",
            required=bool(row),
            criteria=0,
        )
    count = len(criteria)
    if row is None:
        return Acceptance(status="unverified", required=False, criteria=count)
    ref = db.execute(
        "SELECT * FROM verification_reports WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    try:
        plan = _load_plan(storage, root, row)
        if tuple(c.criterion for c in plan.checks) != criteria:
            return Acceptance(status="stale", required=True, criteria=count)
        if ref is None:
            return Acceptance(status="unverified", required=True, criteria=count)
        layout = _control(storage, root)
        report = _Report.model_validate_json(
            _read(layout, ref["report_id"], ref["digest"])
        )
        if (
            report.run_id != run_id
            or report.task_id != task_id
            or report.plan_id != row["plan_id"]
            or ref["plan_id"] != row["plan_id"]
            or tuple(item.criterion for item in report.results) != criteria
            or [item.ordinal for item in report.results] != list(range(1, count + 1))
        ):
            return Acceptance(status="stale", required=True, criteria=count)
    except _CONTROL_ERRORS:
        return Acceptance(status="unavailable", required=True, criteria=count)
    checks = tuple(
        _fresh(record, check, pin, root, layout.workspace)
        for record, check, pin in zip(
            report.results, plan.checks, plan.pins, strict=True
        )
    )
    outcomes = {c.status for c in checks}
    result = next(
        (s for s in ("stale", "failed", "unavailable") if s in outcomes), "verified"
    )
    return Acceptance(
        status=result,
        required=True,
        criteria=count,
        checks=checks,
        report_id=ref["report_id"],
    )


def _eligible(db: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    row = db.execute(
        """SELECT p.*,r.status FROM runtime_jobs r
           JOIN verification_plans p ON p.task_id=r.task_id
           WHERE r.job_id=? AND r.kind IN ('task_execution','runmode_task')
             AND r.started_at>=p.approved_at AND r.cancel_requested=0
             AND r.status IN ('running','completed','succeeded','pending_review')
             AND NOT EXISTS (SELECT 1 FROM run_reviews v WHERE v.run_id=r.job_id)
             AND NOT EXISTS (SELECT 1 FROM runtime_jobs n WHERE n.task_id=r.task_id
               AND n.kind IN ('task_execution','runmode_task') AND n.rowid>r.rowid)""",
        (run_id,),
    ).fetchone()
    if (
        not row
        or action_hold(db, f"task:{row['task_id']}", current_run=run_id)
        or db.execute(
            "SELECT 1 FROM run_actions WHERE run_id=? AND state IN "
            "('prepared','dispatching') LIMIT 1",
            (run_id,),
        ).fetchone()
    ):
        raise ValueError("Expected the current eligible Run with approved checks")
    return row


def verify(
    storage: ProjectStorage, run_id: str, *, files_only: bool = False
) -> Acceptance:
    """Collect evidence without running a command supplied by the worker."""
    if not files_only:
        require_local_operator()
    with storage._get_connection() as db:
        row = _eligible(db, run_id)
        task_id = row["task_id"]
        root, criteria = _task(db, storage, task_id)
        plan = _load_plan(storage, root, row)
    if tuple(c.criterion for c in plan.checks) != criteria:
        raise ValueError("Approved criteria changed")
    if files_only and any(isinstance(c, CodeCheck) for c in plan.checks):
        raise OperatorCheckRequired("Code checks require local verification")
    layout = _control(storage, root)
    results = tuple(
        _measure(check, pin, root, layout.workspace, index)
        for index, (check, pin) in enumerate(
            zip(plan.checks, plan.pins, strict=True), 1
        )
    )
    report = _Report(
        task_id=task_id,
        run_id=run_id,
        plan_id=row["plan_id"],
        results=results,
    )
    identity = f"report_{uuid.uuid4().hex}"
    with storage._get_connection() as db:
        db.execute("BEGIN IMMEDIATE")
        current = _eligible(db, run_id)
        if current["plan_id"] != report.plan_id or current["digest"] != row["digest"]:
            raise ValueError("Verification authorization changed")
        fingerprint = _save(layout, identity, report)
        now = datetime.now(timezone.utc).isoformat()
        db.execute(
            "INSERT INTO verification_reports VALUES(?,?,?,?,?)",
            (identity, run_id, report.plan_id, fingerprint, now),
        )
        result = assess(db, storage, run_id, task_id)
        append_event(db, run_id, f"acceptance.{result.status}", current["status"], now)
        db.commit()
        return result
