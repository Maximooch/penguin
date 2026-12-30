"""Tie startup recovery and the periodic worker to the web application's lifespan."""

from __future__ import annotations

import asyncio
import logging
from math import isfinite
from typing import Any

from penguin.project.exceptions import StorageError
from penguin.project.storage import ProjectStorage
from penguin.runtime.recovery import recovery_sweep

__all__ = ["RunRecovery", "start_run_recovery", "stop_run_recovery"]

logger = logging.getLogger(__name__)


class RunRecovery:
    """Run one sweep at a time. Shutdown drains outstanding SQLite work."""

    def __init__(self, storage: ProjectStorage, *, interval: float = 60) -> None:
        if not isfinite(interval) or interval <= 0:
            raise ValueError("Recovery interval must be positive")
        self.storage = storage
        self.interval = interval
        self.stopping = asyncio.Event()
        self.worker: asyncio.Task[None] | None = None

    async def _sweep(self) -> None:
        try:
            result = await asyncio.to_thread(recovery_sweep, self.storage)
        except (OSError, StorageError):
            logger.warning(
                "Run recovery deferred because project storage is unavailable"
            )
            return
        if result.settled or result.repaired:
            logger.info(
                "Recovered %d interrupted Runs and %d orphaned task claims",
                result.settled,
                result.repaired,
            )
        if result.escalated:
            logger.info("Blocked %d tasks awaiting clarification", result.escalated)

    async def start(self) -> None:
        """Publish readiness only after inspecting any interrupted local work."""
        if self.worker is not None:
            return
        self.stopping.clear()
        await self._sweep()
        self.worker = asyncio.create_task(self._loop(), name="penguin-run-recovery")

    async def _loop(self) -> None:
        while not self.stopping.is_set():
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                await self._sweep()

    async def stop(self) -> None:
        """Signal the timer immediately and join the worker on this loop."""
        self.stopping.set()
        if self.worker is not None:
            await self.worker
            self.worker = None


async def start_run_recovery(app: Any, core: Any) -> None:
    """A lightweight or unconfigured server may have no project storage."""
    storage = getattr(getattr(core, "project_manager", None), "storage", None)
    if not isinstance(storage, ProjectStorage):
        return
    worker = getattr(app.state, "run_recovery", None)
    if not isinstance(worker, RunRecovery):
        worker = RunRecovery(storage)
        app.state.run_recovery = worker
    await worker.start()


async def stop_run_recovery(app: Any) -> None:
    """Stop the matching app's worker, including during partial shutdown."""
    worker = getattr(app.state, "run_recovery", None)
    if isinstance(worker, RunRecovery):
        await worker.stop()
        app.state.run_recovery = None
