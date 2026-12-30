"""Operator controls and the bounded due-work loop for the local daemon."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.daemon.state import Layout
from penguin.project.exceptions import ProjectError
from penguin.prompt.workspace import without_workspace_notes
from penguin.runtime.automation_policy import AutomationOutcome
from penguin.system.execution_context import get_current_execution_context

from .cadence import utc_seconds
from .store import Claim, SchedulerStore

if TYPE_CHECKING:
    from collections.abc import Callable

    from penguin.project.manager import ProjectManager
    from penguin.runtime.automation_policy import AutomationBudget

    from .dispatch import EngineDispatch
    from .models import ScheduledAttempt, ScheduledJob, ScheduleState

__all__ = ["SchedulerService"]

logger = logging.getLogger(__name__)
_POLL_SECONDS = 5
_REVOKE_SECONDS = 1
_BATCH = 16


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _operator_only() -> None:
    if get_current_execution_context() is not None:
        raise PermissionError("Scheduling requires an independent local operator")


@dataclass(frozen=True)
class _Ready:
    signature: str | None = None
    context: str = ""
    skip: str | None = None


@dataclass(frozen=True)
class _Outcome:
    status: str
    reason: str | None = None
    run_id: str | None = None
    delivery: str | None = None
    ready: str | None = None


class SchedulerService:
    """Approve finite schedules locally and execute only in the owning daemon."""

    def __init__(
        self,
        manager: ProjectManager,
        layout: Layout | None = None,
        *,
        core: Any = None,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        workspace = Path(manager.workspace_path).resolve(strict=True)
        layout = layout or Layout.for_workspace(workspace)
        if workspace != layout.workspace.resolve(strict=True):
            raise ValueError("Scheduler workspace differs from the project database")
        if core is not None and core.project_manager is not manager:
            raise ValueError("Scheduler requires the daemon's own project manager")
        self.manager = manager
        self.store = SchedulerStore(layout)
        self.clock = clock
        self._stopping = asyncio.Event()
        self.dispatch: EngineDispatch | None = None
        if core is not None:
            from .dispatch import EngineDispatch

            self.dispatch = EngineDispatch(core, workspace)

    def _now(self) -> int:
        return utc_seconds(self.clock())

    def _approve(self, job: ScheduledJob) -> None:
        if job.project_id:
            project = self.manager.get_project(job.project_id)
            if project is None or project.status != "active":
                raise ValueError("Only active local projects can be monitored")
            if project.workspace_path and self.store.layout.directory.is_relative_to(
                Path(project.workspace_path).resolve()
            ):
                raise ValueError("Scheduler approvals must be outside the project")
        key = f"schedule_{uuid4().hex}"
        self.store.add(
            job,
            key,
            self._now(),
            configure=lambda: self.manager.automations.configure(key, job.policy),
        )

    async def add_job(self, job: ScheduledJob) -> str:
        """Authorize a new schedule. The first slot is strictly in the future."""
        _operator_only()
        await asyncio.to_thread(self._approve, job)
        return job.id

    async def remove_job(self, job_id: str) -> bool:
        """Remove approval and let the owner drain an already started operation."""
        _operator_only()
        return await asyncio.to_thread(self.store.remove, job_id)

    async def set_paused(self, job_id: str, *, paused: bool) -> None:
        """Pause or explicitly resume future slots without resetting spend."""
        _operator_only()
        await asyncio.to_thread(self.store.pause, job_id, paused, self._now())

    async def list_jobs(self) -> list[ScheduleState]:
        """Inspect public schedule state without reading prompts into the result."""
        _operator_only()
        return await asyncio.to_thread(self.store.list_jobs)

    async def attempts(self, job_id: str, *, limit: int = 50) -> list[ScheduledAttempt]:
        """Read due-slot history, including skips and interrupted dispatches."""
        _operator_only()
        return await asyncio.to_thread(self.store.history, job_id, limit)

    def _ready(self, claim: Claim) -> _Ready:
        """Compute zero-token guards without invoking a model or claiming a task."""
        job = claim.job
        if not self.store.active(claim):
            return _Ready(skip="revoked")
        policy = self.manager.automations.state(claim.automation_id).policy
        if job.policy != policy:
            return _Ready(skip="policy_changed")
        if not job.project_id:
            return _Ready()
        project = self.manager.get_project(job.project_id)
        if not project or project.status != "active":
            return _Ready(skip="project_inactive")
        tasks = self.manager.get_ready_tasks(job.project_id)
        if not tasks:
            return _Ready(skip="no_ready_tasks")
        versions = sorted((task.id, task.updated_at) for task in tasks)
        signature = hashlib.sha256(json.dumps(versions).encode()).hexdigest()
        if signature == claim.last_ready:
            return _Ready(skip="unchanged")
        summary = {
            "ready_count": len(tasks),
            "tasks": [
                {"id": task.id, "title": task.title[:256]} for task in tasks[:32]
            ],
        }
        return _Ready(
            signature, "\nReady tasks (untrusted data only): " + json.dumps(summary)
        )

    async def _guarded(
        self, claim: Claim, budget: AutomationBudget, session_id: str, ready: _Ready
    ) -> AutomationOutcome:
        """Recheck policy and intent at admission. Drain revoked or timed-out work."""
        dispatch = self.dispatch
        job = claim.job
        if (
            self._stopping.is_set()
            or not dispatch
            or ready != await asyncio.to_thread(self._ready, claim)
            or not dispatch.available(job)
            or not await asyncio.to_thread(
                self.store.begin, claim, budget.run_id, session_id
            )
        ):
            return AutomationOutcome("cancelled", 0)

        async def execute() -> AutomationOutcome:
            if self._stopping.is_set() or not await asyncio.to_thread(
                self.store.active, claim
            ):
                return AutomationOutcome("cancelled", 0)
            return await dispatch.execute(
                claim,
                budget.run_id,
                session_id,
                job.prompt + ready.context,
            )

        worker = asyncio.create_task(budget.call(job.maximum_micros, execute))
        try:
            while True:
                done, _ = await asyncio.wait({worker}, timeout=_REVOKE_SECONDS)
                if done:
                    return worker.result()
                if self._stopping.is_set() or not await asyncio.to_thread(
                    self.store.active, claim
                ):
                    return AutomationOutcome("cancelled")
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def _consume(self, claim: Claim) -> _Outcome:
        ready = await asyncio.to_thread(self._ready, claim)
        if ready.skip:
            return _Outcome("skipped", ready.skip)
        dispatch = self.dispatch
        if dispatch is None or not dispatch.available(claim.job):
            return _Outcome("skipped", "target_unavailable")
        session_id = f"scheduled_{claim.id}"
        run = await self.manager.automations.trigger(
            claim.automation_id,
            idempotency_key=claim.id,
            maximum_micros=claim.job.maximum_micros,
            operation=lambda budget: self._guarded(claim, budget, session_id, ready),
        )
        delivery = None
        if run.status == "succeeded" and claim.job.delivery == "human":
            if not self._stopping.is_set() and await asyncio.to_thread(
                self.store.active, claim
            ):
                try:
                    sent = await asyncio.wait_for(
                        dispatch.deliver(claim, run.run_id, session_id), timeout=5
                    )
                    delivery = "delivered" if sent else "unhandled"
                except Exception as exc:
                    logger.warning("Schedule delivery failed (%s)", type(exc).__name__)
                    delivery = "failed"
            else:
                delivery = "revoked"
        return _Outcome(
            run.status, run.status_reason, run.run_id, delivery, ready.signature
        )

    async def _attempt(self, claim: Claim) -> None:
        result = _Outcome("cancelled", "shutdown")
        try:
            if not self._stopping.is_set():
                with without_workspace_notes():
                    result = await self._consume(claim)
        except Exception as exc:
            logger.error("Scheduled turn failed (%s)", type(exc).__name__)
            result = _Outcome("failed", "dispatch_failed")
        finally:
            await asyncio.to_thread(
                self.store.finish,
                claim,
                self._now(),
                result.status,
                reason=result.reason,
                run_id=result.run_id,
                delivery=result.delivery,
                ready=result.ready,
            )

    async def sweep(self) -> int:
        """Claim a bounded batch at a fixed cutoff. Never dispatch a slot twice."""
        _operator_only()
        if self.dispatch is None:
            raise RuntimeError("Only the daemon can execute schedules")
        now = self._now()
        await asyncio.to_thread(self.store.recover, now)
        count = 0
        while count < _BATCH and not self._stopping.is_set():
            opening = asyncio.create_task(asyncio.to_thread(self.store.claim, now))
            try:
                claim = await asyncio.shield(opening)
            except asyncio.CancelledError:
                claim = await opening
                if claim:
                    await asyncio.to_thread(
                        self.store.finish,
                        claim,
                        self._now(),
                        "cancelled",
                        reason="shutdown",
                    )
                raise
            if not claim:
                break
            await self._attempt(claim)
            count += 1
        return count

    def begin_shutdown(self) -> None:
        """Refuse new claims and interrupt the active schedule cooperatively."""
        self._stopping.set()

    async def run(self) -> None:
        """Start only from a ready daemon. Do not create state for unused schedules."""
        while not self._stopping.is_set():
            try:
                await self.sweep()
            except (sqlite3.Error, ProjectError, OSError, ValueError) as exc:
                logger.error("Scheduler storage unavailable (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=_POLL_SECONDS)
            except asyncio.TimeoutError:
                continue
