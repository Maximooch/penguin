"""Fence autonomous goal turns across the session and workspace stores."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.project.runtime_jobs import build_runtime_job_record
from penguin.project.storage import ProjectStorage
from penguin.runtime.actions import ActionBlocked, action_hold
from penguin.runtime.attempts import settle_attempt
from penguin.runtime.execution import RunStopped, monitor_attempt
from penguin.runtime.persistence import append_event, write_job
from penguin.system.process_owner import local_process_owner, owner_has_exited

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Callable, Coroutine

__all__ = ["GoalAttempts"]


class GoalAttempts:
    """One goal's Run lineage, independent of a changeable session transcript."""

    def __init__(self, core: Any, session_id: str, goal_id: str) -> None:
        self.session_id = session_id
        self.key = (
            "goal:" + hashlib.sha256(f"{session_id}\0{goal_id}".encode()).hexdigest()
        )
        storage = getattr(getattr(core, "project_manager", None), "storage", None)
        self.storage: ProjectStorage | None = (
            storage if isinstance(storage, ProjectStorage) else None
        )
        if self.storage is None:
            manager = core.conversation_manager
            root = getattr(manager, "workspace_path", None)
            if root and getattr(manager.session_manager, "base_path", None):
                self.storage = ProjectStorage(Path(root) / "projects.db")

    def held(self) -> bool:
        """Check the durable hold even after a user reactivates a session goal."""
        if not self.storage:
            return False
        with self.storage._get_connection() as db:
            return action_hold(db, self.key) or self._active(db)

    def _active(self, db: sqlite3.Connection) -> bool:
        return (
            db.execute(
                "SELECT 1 FROM runtime_jobs WHERE kind='session_goal' AND session_id=? "
                "AND idempotency_key LIKE ? "
                "AND status IN ('running','cancelling') LIMIT 1",
                (self.session_id, f"{self.key}:%"),
            ).fetchone()
            is not None
        )

    def recover(self, run_id: str) -> bool | None:
        """Handle the gap between a tool receipt and saving the goal checkpoint.

        Return None for legacy sessions with no matching Run. They still use
        the existing transcript and owner checks.
        """
        if not self.storage:
            return None
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM runtime_jobs WHERE job_id=?", (run_id,)
            ).fetchone()
            if not row:
                return None
            if (
                row["kind"] != "session_goal"
                or row["session_id"] != self.session_id
                or row["idempotency_key"] != f"{self.key}:{run_id}"
            ):
                return True
            run = self.storage._row_to_runtime_job(row)
            if not run.terminal:
                if not owner_has_exited(run.process_owner):
                    return True
                settle_attempt(db, run, "interrupted", "goal_owner_exited")
            else:
                # The SQLite receipt committed but the session still points at
                # this in-flight turn. Never regenerate its actions from scratch.
                held = db.execute(
                    """UPDATE run_actions SET review_required=1 WHERE run_id=?
                       AND state='acknowledged' AND effect NOT IN ('read','signal')
                       AND resolution IS NULL AND review_required=0""",
                    (run_id,),
                )
                if held.rowcount:
                    append_event(
                        db,
                        run_id,
                        "action.review_required",
                        run.status,
                        run.updated_at,
                        "missing_goal_checkpoint",
                    )
            blocked = action_hold(db, self.key)
            db.commit()
            return blocked

    def _begin(self, run_id: str, agent: str) -> None:
        assert self.storage
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if (
                action_hold(db, self.key)
                or self._active(db)
                or db.execute(
                    "SELECT 1 FROM runtime_jobs WHERE job_id=?", (run_id,)
                ).fetchone()
            ):
                raise ActionBlocked("action_requires_review")
            prior = db.execute(
                "SELECT job_id,attempt_number FROM runtime_jobs "
                "WHERE kind='session_goal' AND session_id=? "
                "AND idempotency_key LIKE ? ORDER BY rowid DESC LIMIT 1",
                (self.session_id, f"{self.key}:%"),
            ).fetchone()
            record = build_runtime_job_record(
                job_id=run_id,
                kind="session_goal",
                status="running",
                session_id=self.session_id,
                agent_id=agent,
                parent_run_id=prior["job_id"] if prior else None,
                attempt_number=prior["attempt_number"] + 1 if prior else 1,
                idempotency_key=f"{self.key}:{run_id}",
                process_owner=local_process_owner(),
            )
            write_job(db, record)
            db.commit()

    def _finish(self, run_id: str, status: str, reason: str) -> None:
        assert self.storage
        with self.storage._get_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM runtime_jobs WHERE job_id=? AND idempotency_key=?",
                (run_id, f"{self.key}:{run_id}"),
            ).fetchone()
            if row:
                run = self.storage._row_to_runtime_job(row)
                if run.cancel_requested:
                    status, reason = "cancelled", "cancel_requested"
                settle_attempt(db, run, status, reason)
            db.commit()

    async def execute(
        self,
        run_id: str,
        agent: str,
        start: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
    ) -> dict[str, Any]:
        """Enter the regular Run and tool boundary for persisted goals."""
        if self.storage is None:
            return await start()
        opening = asyncio.create_task(asyncio.to_thread(self._begin, run_id, agent))
        try:
            await asyncio.shield(opening)
        except asyncio.CancelledError:
            await opening
            await asyncio.to_thread(
                self._finish, run_id, "cancelled", "executor_stopped"
            )
            raise
        status, reason = "interrupted", "goal_interrupted"
        try:
            result = await monitor_attempt(self.storage, run_id, start)
            if isinstance(result, dict):
                if result.get("status") in {
                    "partial",
                    "pending_review",
                    "completed",
                    "active",
                }:
                    if result.get("finish_status") == "done":
                        status, reason = "pending_review", "review_requested"
                    elif (
                        result.get("finish_status") == "partial"
                        or result.get("status") == "partial"
                    ):
                        status, reason = "completed", "goal_checkpoint"
                elif result.get("status") in {"error", "provider_error"}:
                    status, reason = "failed", "execution_failed"
            return result
        except RunStopped as exc:
            status, reason = exc.decision.status, exc.decision.reason
            return {"status": status, "message": reason}
        finally:
            await asyncio.to_thread(self._finish, run_id, status, reason)
