"""Explicit local automation deliveries, serialized with their budget reservations."""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING, Any

from penguin.system.process_owner import local_process_owner

from .actions import action_hold
from .attempts import settle_attempt
from .automation_policy import (
    AutomationBudget,
    AutomationOutcome,
    AutomationPolicy,
    AutomationState,
    evaluate_trigger,
    validate_amount,
)
from .execution import RunStopped, observe_attempt
from .persistence import write_job
from .runs import Run

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Awaitable, Callable

    from penguin.project.runtime_jobs import RuntimeJobRecord
    from penguin.project.storage import ProjectStorage
    from penguin.run_mode import RunMode

__all__ = ["Automations", "close_automation", "ensure_automation_schema"]


def ensure_automation_schema(db: sqlite3.Connection) -> None:
    """Store execution limits and delivery receipts in the project transaction."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS automations (
            automation_id TEXT PRIMARY KEY,
            total_cost_micros INTEGER NOT NULL,
            max_run_cost_micros INTEGER NOT NULL,
            max_concurrent INTEGER NOT NULL,
            pause_after_failures INTEGER NOT NULL,
            timeout_seconds INTEGER,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            accounted_micros INTEGER NOT NULL DEFAULT 0,
            unknown_cost_runs INTEGER NOT NULL DEFAULT 0,
            pause_reason TEXT
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS automation_runs (
            run_id TEXT PRIMARY KEY REFERENCES runtime_jobs(job_id),
            automation_id TEXT NOT NULL REFERENCES automations(automation_id),
            maximum_micros INTEGER NOT NULL,
            actual_micros INTEGER,
            settled INTEGER NOT NULL DEFAULT 0
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_active_automation "
        "ON automation_runs(automation_id,settled)"
    )


def _state(db: sqlite3.Connection, name: str) -> AutomationState:
    row = db.execute(
        "SELECT * FROM automations WHERE automation_id=?", (name,)
    ).fetchone()
    if not row:
        raise ValueError("Configure this automation before triggering it")
    active = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(maximum_micros),0) FROM automation_runs "
        "WHERE automation_id=? AND settled=0",
        (name,),
    ).fetchone()
    return AutomationState(
        name,
        AutomationPolicy(
            row["total_cost_micros"],
            row["max_run_cost_micros"],
            row["max_concurrent"],
            row["pause_after_failures"],
            row["timeout_seconds"],
        ),
        active[0],
        active[1],
        row["accounted_micros"],
        row["unknown_cost_runs"],
        row["consecutive_failures"],
        row["pause_reason"],
    )


def close_automation(db: sqlite3.Connection, run: RuntimeJobRecord) -> None:
    """Account exactly once, including terminal outcomes produced by recovery."""
    receipt = db.execute(
        "SELECT * FROM automation_runs WHERE run_id=? AND settled=0", (run.job_id,)
    ).fetchone()
    if not receipt:
        return
    name = receipt["automation_id"]
    state = _state(db, name)
    actual = receipt["actual_micros"]
    limit = receipt["maximum_micros"]
    failures = state.consecutive_failures
    if run.status in {"failed", "stale", "timed_out"}:
        failures += 1
    elif run.status in {"completed", "succeeded", "pending_review"}:
        failures = 0
    pause = state.pause_reason
    if actual is not None and actual > limit:
        pause = "cost_overrun"
    elif failures >= state.policy.pause_after_failures and not pause:
        pause = "failure_limit"
    db.execute("UPDATE automation_runs SET settled=1 WHERE run_id=?", (run.job_id,))
    db.execute(
        """UPDATE automations SET accounted_micros=accounted_micros+?,
            unknown_cost_runs=unknown_cost_runs+?, consecutive_failures=?,
            pause_reason=?
            WHERE automation_id=?""",
        (
            limit if actual is None else actual,
            int(actual is None),
            failures,
            pause,
            name,
        ),
    )


def _reported_cost(usage: Any) -> int | None:
    """Round up billed dollars and leave estimates or missing values unknown."""
    if not isinstance(usage, dict) or usage.get("cost_source") not in (
        None,
        "reported",
        "provider",
    ):
        return None
    cost = usage.get("cost")
    if type(cost) not in (float, int) or cost < 0:
        return None
    amount = Decimal(str(cost))
    if not amount.is_finite() or amount > Decimal(2**53 - 1) / 1_000_000:
        return None
    return validate_amount(
        int((amount * 1_000_000).to_integral_value(rounding=ROUND_CEILING))
    )


def _validate_name(name: str) -> None:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", name):
        raise ValueError("Expected a local automation name")


class Automations:
    """Operators explicitly configure and invoke callbacks. Nothing starts on load."""

    def __init__(self, storage: ProjectStorage) -> None:
        self.storage = storage

    def configure(self, name: str, policy: AutomationPolicy) -> None:
        """Set limits without resetting spend, failure history or delivery keys."""
        _validate_name(name)
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO automations(
                    automation_id,total_cost_micros,max_run_cost_micros,
                    max_concurrent,pause_after_failures,timeout_seconds
                ) VALUES(
                    :name,:total_cost_micros,:max_run_cost_micros,
                    :max_concurrent,:pause_after_failures,:timeout_seconds
                ) ON CONFLICT(automation_id) DO UPDATE SET
                    total_cost_micros=excluded.total_cost_micros,
                    max_run_cost_micros=excluded.max_run_cost_micros,
                    max_concurrent=excluded.max_concurrent,
                    pause_after_failures=excluded.pause_after_failures,
                    timeout_seconds=excluded.timeout_seconds""",
                {"name": name, **asdict(policy)},
            )
            if _state(db, name).running:
                raise ValueError("Wait for in-flight deliveries before reconfiguring")
            db.commit()

    def state(self, name: str) -> AutomationState:
        """Read policy, commitments, active reservations and pause reason together."""
        with self.storage._get_connection() as db:
            db.execute("BEGIN")
            return _state(db, name)

    def set_paused(self, name: str, *, paused: bool) -> None:
        """Pause future deliveries. Explicit resume resets the failure count."""
        if type(paused) is not bool:
            raise ValueError("Expected a boolean pause flag")
        with self.storage._get_connection() as db:
            row = db.execute(
                "UPDATE automations SET pause_reason=?, consecutive_failures="
                "CASE WHEN ? THEN consecutive_failures ELSE 0 END "
                "WHERE automation_id=?",
                ("manual" if paused else None, paused, name),
            )
            if not row.rowcount:
                raise ValueError("Unknown automation")
            db.commit()

    def _admit(
        self, name: str, key: str, maximum: int, task_id: str | None
    ) -> tuple[Run, bool]:
        from penguin.project.runtime_jobs import build_runtime_job_record

        _validate_name(name)
        if task_id is not None and (
            not isinstance(task_id, str) or not task_id.strip()
        ):
            raise ValueError("Expected a task ID")
        if not isinstance(key, str) or not key.strip() or len(key) > 256:
            raise ValueError(
                "Expected a nonempty delivery key of at most 256 characters"
            )
        validate_amount(maximum)
        digest = hashlib.sha256(f"{name}\0{key}".encode()).hexdigest()
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT r.*, a.maximum_micros FROM runtime_jobs r "
                "JOIN automation_runs a "
                "ON a.run_id=r.job_id WHERE r.idempotency_key=?",
                (digest,),
            ).fetchone()
            if existing:
                if (
                    existing["task_id"] != task_id
                    or existing["maximum_micros"] != maximum
                ):
                    raise ValueError("Conflicting automation delivery")
                return Run.from_record(
                    self.storage._row_to_runtime_job(existing)
                ), False
            state = _state(db, name)
            reason = evaluate_trigger(state, maximum)
            if action_hold(db, f"automation:{name}") or (
                task_id and action_hold(db, f"task:{task_id}")
            ):
                reason = reason or "action_requires_review"
            project_id = None
            if task_id:
                task = db.execute(
                    "SELECT * FROM tasks WHERE id=?", (task_id,)
                ).fetchone()
                if not task or task["status"] != "active":
                    reason = reason or "task_unavailable"
                elif db.execute(
                    "SELECT 1 FROM automation_runs a JOIN runtime_jobs r "
                    "ON r.job_id=a.run_id "
                    "WHERE a.settled=0 AND r.task_id=?",
                    (task_id,),
                ).fetchone():
                    reason = reason or "task_in_flight"
                else:
                    project_id = task["project_id"]
            now = datetime.now(timezone.utc).isoformat()
            run = build_runtime_job_record(
                job_id=f"run_{uuid.uuid4().hex}",
                kind="automation",
                status="skipped" if reason else "running",
                started_at=now,
                updated_at=now,
                heartbeat_at=None if reason else now,
                finished_at=now if reason else None,
                process_owner=local_process_owner(),
                status_reason=reason,
                idempotency_key=digest,
                timeout_seconds=state.policy.timeout_seconds,
                task_id=task_id,
                project_id=project_id,
            )
            write_job(db, run)
            db.execute(
                "INSERT INTO automation_runs"
                "(run_id,automation_id,maximum_micros,settled) "
                "VALUES (?,?,?,?)",
                (run.job_id, name, maximum, int(reason is not None)),
            )
            db.commit()
            return Run.from_record(run), reason is None

    def _settle(
        self, budget: AutomationBudget, result: AutomationOutcome, maximum: int
    ) -> Run:
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM runtime_jobs WHERE job_id=?", (budget.run_id,)
            ).fetchone()
            run = self.storage._row_to_runtime_job(row)
            if not run.terminal:
                actual = result.actual_cost_micros
                db.execute(
                    "UPDATE automation_runs SET actual_micros=? "
                    "WHERE run_id=? AND settled=0",
                    (actual, run.job_id),
                )
                over = actual is not None and actual > maximum
                settle_attempt(
                    db,
                    run,
                    "failed" if over else result.status,
                    "cost_overrun" if over else None,
                )
                db.commit()
        return Run.from_record(self.storage.get_runtime_job(budget.run_id))

    async def trigger(
        self,
        name: str,
        *,
        idempotency_key: str,
        maximum_micros: int,
        operation: Callable[[AutomationBudget], Awaitable[AutomationOutcome]],
        task_id: str | None = None,
    ) -> Run:
        """Reserve before dispatch. Replayed deliveries always return the first Run."""
        admission = asyncio.create_task(
            asyncio.to_thread(
                self._admit, name, idempotency_key, maximum_micros, task_id
            )
        )
        try:
            run, accepted = await asyncio.shield(admission)
        except asyncio.CancelledError:
            run, accepted = await admission
            if accepted:
                await asyncio.to_thread(
                    self._settle,
                    AutomationBudget(run.run_id, maximum_micros),
                    AutomationOutcome("cancelled", 0),
                    maximum_micros,
                )
            raise
        if not accepted:
            return run
        budget = AutomationBudget(run.run_id, maximum_micros)

        async def dispatch() -> AutomationOutcome:
            outcome = await operation(budget)
            if not isinstance(outcome, AutomationOutcome):
                raise ValueError("Expected an explicit AutomationOutcome")
            return outcome

        try:
            result = await observe_attempt(self.storage, run.run_id, dispatch)
        except RunStopped:
            return Run.from_record(
                await asyncio.to_thread(self.storage.get_runtime_job, run.run_id)
            )
        except BaseException as exc:
            cancelled = isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt))
            await asyncio.to_thread(
                self._settle,
                budget,
                AutomationOutcome("cancelled" if cancelled else "failed"),
                maximum_micros,
            )
            raise
        return await asyncio.to_thread(self._settle, budget, result, maximum_micros)

    async def run_task(
        self,
        name: str,
        run_mode: RunMode,
        task_id: str,
        *,
        idempotency_key: str,
        maximum_micros: int,
    ) -> Run:
        """Execute a local project task through its normal permission-aware RunMode."""
        manager = run_mode.core.project_manager
        if manager.storage is not self.storage:
            raise ValueError("Automation and RunMode must share the same workspace")

        async def dispatch(budget: AutomationBudget) -> AutomationOutcome:
            from penguin.project.claims import scheduled_task
            from penguin.project.exceptions import VerificationPending
            from penguin.runtime.evidence import observed_changes
            from penguin.runtime.execution import execute_claim

            async with scheduled_task(manager, task_id) as claim:
                if not claim.acquired or not claim.owner:
                    return AutomationOutcome("failed", 0)
                task = await manager.get_task_async(task_id)
                if task is None or not manager.owns_task(task, claim.owner):
                    return AutomationOutcome("failed", 0)

                async def launch() -> dict[str, Any]:
                    return await budget.call(
                        maximum_micros,
                        lambda: run_mode.start(
                            task.title,
                            task.description,
                            {"task_id": task.id, "project_id": task.project_id},
                        ),
                    )

                value = await execute_claim(manager, task.id, claim.owner, launch)
                status = value.get("status")
                cost = _reported_cost(value.get("usage"))
                if status in {"waiting_input", "cancelled"}:
                    return AutomationOutcome(status, cost)
                if (
                    status not in {"completed", "succeeded", "pending_review"}
                    or value.get("finish_status") != "done"
                    or value.get("error")
                ):
                    return AutomationOutcome("failed", cost)
                try:
                    await manager.mark_task_execution_ready_for_review_async(
                        task.id,
                        claim_id=claim.owner,
                        executor_id="automation",
                        response=value.get("message") or "",
                        context=observed_changes(value),
                    )
                except VerificationPending:
                    return AutomationOutcome("succeeded", cost)
                return AutomationOutcome("pending_review", cost)

        return await self.trigger(
            name,
            task_id=task_id,
            idempotency_key=idempotency_key,
            maximum_micros=maximum_micros,
            operation=dispatch,
        )
