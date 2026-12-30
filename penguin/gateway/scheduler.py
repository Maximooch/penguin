"""Background cron and heartbeat execution using the same Engine as chat."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from typing import TYPE_CHECKING

from filelock import FileLock, Timeout

from penguin.gateway.channels import (
    GatewayError,
    InboundContext,
    WebhookAdapter,
)
from penguin.gateway.jobs import Claim, JobStore, ScheduledJob
from penguin.gateway.outbox import DeliveryTicket
from penguin.gateway.run_journal import utc_time
from penguin.runtime.execution import RunStopped, monitor_attempt
from penguin.runtime.lifecycle import LifecyclePolicy
from penguin.system.message_bus import ProtocolMessage

if TYPE_CHECKING:
    from collections.abc import Callable

    from penguin.gateway.dispatch import Dispatcher

__all__ = ["ScheduledJob", "SchedulerService"]

logger = logging.getLogger(__name__)


class SchedulerService:
    """Own scheduler startup, crash recovery, bounded fan-out and cancellation."""

    def __init__(
        self,
        store: JobStore,
        dispatcher: Dispatcher,
        *,
        clock: Callable[[], float] = time.time,
        concurrency: int = 4,
        policy: LifecyclePolicy = LifecyclePolicy(heartbeat_seconds=1),
    ) -> None:
        if concurrency < 1:
            raise ValueError("Scheduler concurrency must be positive")
        self.store = store
        self.dispatcher = dispatcher
        self.clock = clock
        self.concurrency = concurrency
        self.policy = policy
        self.paused = False
        self._loop: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing = asyncio.Event()
        self._claim_lock = asyncio.Lock()
        self._owner = FileLock(
            store.database.parent / f".scheduler-{store.scope}.lock", timeout=0
        )

    @property
    def busy(self) -> bool:
        """Whether a scheduled run may still be executing or delivering."""
        return bool(self._tasks) or self._claim_lock.locked()

    async def add_job(self, job: ScheduledJob) -> str:
        """Validate delivery and persist a new recurring job."""
        if job.delivery.channel == "webhook":
            WebhookAdapter.destination(job.delivery.target or "")
        elif job.delivery.channel == "channel":
            self.dispatcher.push_channel(job.delivery.target)
        engine = self.dispatcher.core.engine
        if engine is None or engine.get_agent(job.agent_id) is None:
            raise GatewayError("Agent is not registered", code="UNKNOWN_AGENT")
        return await asyncio.to_thread(self.store.add, job, self.clock())

    async def remove_job(self, job_id: str) -> None:
        """Remove future ticks. Leave any already-claimed turn to finish once."""
        await asyncio.to_thread(self.store.remove, job_id)

    async def list_jobs(self) -> list[ScheduledJob]:
        """List all jobs owned by the current project."""
        entries = await asyncio.to_thread(self.store.entries)
        return [
            ScheduledJob.model_validate(
                {k: v for k, v in row.items() if k in ScheduledJob.model_fields}
            )
            for row in entries
        ]

    async def start(self) -> None:
        """Acquire exclusive scheduler ownership and recover interrupted runs."""
        if self._loop:
            return
        try:
            self._owner.acquire()
        except Timeout as exc:
            raise GatewayError(
                "Another scheduler owns this project", code="SCHEDULER_BUSY"
            ) from exc
        try:
            self._closing.clear()
            await asyncio.to_thread(self.store.recover, self.clock())
            self._loop = asyncio.create_task(self._poll(), name="penguin-scheduler")
        except BaseException:
            self._owner.release()
            raise

    async def stop(self) -> None:
        """Cancel turns and record outcomes before releasing ownership."""
        self._closing.set()
        try:
            if self._loop is not None:
                # Cancelling to_thread would leave SQLite claiming jobs after
                # ownership has passed to the next scheduler.
                await self._loop
                self._loop = None
            async with self._claim_lock:
                # Let newly created tasks enter their cleanup blocks.
                await asyncio.sleep(0)
                tasks = list(self._tasks)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._owner.release()

    async def tick(self) -> list[asyncio.Task[None]]:
        """Claim due work without waiting for long-running agents to finish."""
        async with self._claim_lock:
            capacity = self.concurrency - len(self._tasks)
            if capacity <= 0 or self._closing.is_set() or self.paused:
                return []
            claims: list[DeliveryTicket] | list[Claim] = await asyncio.to_thread(
                self.store.claim_deliveries, capacity
            )
            if not claims:
                # The gateway may have paused or shut down while we were
                # checking the outbox. No new work has been reserved yet.
                if self._closing.is_set() or self.paused:
                    return []
                claims = await asyncio.to_thread(
                    self.store.claim, self.clock(), capacity
                )
            started = []
            for claim in claims:
                task = asyncio.create_task(
                    self._execute(claim), name=f"job:{claim.run_id}"
                )
                self._tasks.add(task)
                task.add_done_callback(self._finished)
                started.append(task)
            return started

    def _finished(self, task: asyncio.Task[None]) -> None:
        """Release the concurrency slot and surface storage failures."""
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error(
                "Could not record scheduled job outcome", exc_info=task.exception()
            )

    async def _poll(self) -> None:
        """Coalesce missed ticks and keep polling across transient store errors."""
        while not self._closing.is_set():
            try:
                await self.tick()
            except (sqlite3.Error, ValueError, OSError):
                logger.exception("Could not claim scheduled jobs")
            try:
                await asyncio.wait_for(self._closing.wait(), timeout=1)
            except TimeoutError:
                continue

    async def _execute(self, claim: Claim | DeliveryTicket) -> None:
        """Resume only unsent envelopes. A delivery never starts another turn."""
        session = claim.session_id
        job_id = claim.job.id if isinstance(claim, Claim) else claim.job_id
        agent = claim.job.agent_id if isinstance(claim, Claim) else claim.agent_id
        ticket = claim if isinstance(claim, DeliveryTicket) else None
        status = "failed"
        error = None
        try:
            if self._closing.is_set():
                raise asyncio.CancelledError
            remaining = (
                claim.job.timeout_seconds - max(0, self.clock() - claim.started)
                if isinstance(claim, Claim)
                else claim.timeout_seconds
            )
            async with asyncio.timeout(remaining):
                if isinstance(claim, Claim):
                    request = InboundContext(agent_id=agent, text=claim.job.prompt)
                    result = await monitor_attempt(
                        self.store.storage,
                        claim.run_id,
                        lambda: self.dispatcher.run("job", request, session),
                        policy=self.policy,
                        clock=lambda: utc_time(self.clock()),
                    )
                    committing = asyncio.create_task(
                        asyncio.to_thread(
                            self.store.queue_result, claim, self.clock(), result
                        )
                    )
                    try:
                        ticket = await asyncio.shield(committing)
                    except asyncio.CancelledError:
                        # Release the committed, still-unsent lease on shutdown.
                        ticket = await committing
                        raise
                    if not ticket:
                        status = "cancelled"
                        return
                assert ticket is not None
                status = "delivery_failed"
                envelope = await asyncio.to_thread(
                    self.store.before_send, ticket, self.clock()
                )
                if envelope is None:
                    status = "lost_delivery"
                    return
                await self.dispatcher.deliver(*envelope)
                status = "completed"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except TimeoutError:
            status = "timed_out"
        except RunStopped as exc:
            status = exc.decision.status
            error = exc.decision.reason
        except GatewayError as exc:
            error = exc.code
            if status == "delivery_failed" and error == "DELIVERY_UNKNOWN":
                status = "delivery_unknown"
            logger.warning("Job %s failed (%s)", job_id, error)
        except Exception as exc:
            # Providers and third-party adapters may raise arbitrary exceptions.
            error = type(exc).__name__
            if status == "delivery_failed":
                status, error = "delivery_unknown", "DELIVERY_UNKNOWN"
            logger.error("Job %s failed (%s)", job_id, error)
        finally:
            finalizer = asyncio.create_task(
                asyncio.to_thread(
                    self.store.finish, ticket or claim, self.clock(), status, error
                )
            )
            try:
                outcome = await asyncio.shield(finalizer)
            except asyncio.CancelledError:
                await finalizer
                raise
            if outcome is not None:
                await self.dispatcher.bus.publish(
                    ProtocolMessage(
                        sender=agent,
                        recipient=None,
                        channel="job",
                        content=None,
                        message_type=f"gateway.job.{outcome}",
                        session_id=session,
                        metadata={
                            "job_id": job_id,
                            "run_id": claim.run_id,
                            "error": error,
                        },
                    )
                )
