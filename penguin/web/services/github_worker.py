"""One durable GitHub consumer per application with explicit shutdown."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from threading import Event
from typing import TYPE_CHECKING, Any

from .github_authority import GitHubAuthority, authorize_destination
from .github_commands import answer_command, render_comment
from .github_delivery import DeliveryQueue

if TYPE_CHECKING:
    from .github_authority import Authority
    from .github_commands import FixProvider
    from .github_delivery import Work

__all__ = ["GitHubWorker", "start_github_worker", "stop_github_worker"]

logger = logging.getLogger(__name__)


class GitHubWorker:
    """Use durable claims for work. An event only reduces polling latency."""

    def __init__(
        self,
        queue: DeliveryQueue,
        authority: Authority,
        client: Any,
        fixes: FixProvider | None = None,
    ) -> None:
        self.queue = queue
        self.authority = authority
        self.client = client
        self.fixes = fixes
        self.wake = asyncio.Event()
        self.stopping = False

    async def reconcile(self) -> None:
        """Only a verified read can convert an uncertain write into success."""
        for job, fingerprint in await asyncio.to_thread(self.queue.unresolved):
            try:
                authorize_destination(job)
                async with asyncio.timeout(30):
                    comment = await asyncio.to_thread(
                        self.authority.reconcile, job, fingerprint
                    )
                if comment is not None:
                    await asyncio.to_thread(
                        self.queue.confirm, job, fingerprint, comment
                    )
            except Exception as exc:
                logger.warning(
                    "GitHub reply remains unconfirmed (%s)", type(exc).__name__
                )

    async def handle(self, work: Work) -> None:
        """Reload authority, process once and save intent before publication."""
        job = work.delivery
        outcome = "interrupted"
        comment = None
        cancelled = Event()
        try:
            async with asyncio.timeout(180):
                authorize_destination(job)
                subject = await asyncio.to_thread(self.authority.load, job)
                if subject.key != job.key or (job.head and subject.head != job.head):
                    raise PermissionError("GitHub subject mismatch")
                text = await answer_command(job, subject, self.client, self.fixes)
                body = render_comment(job, text)
                authorize_destination(job)
                await asyncio.to_thread(self.queue.publishing, work, body)
                receipt = await asyncio.to_thread(
                    self.authority.publish, job, subject, body, cancelled=cancelled
                )
                if type(receipt) is not int or not 0 < receipt < 2**63:
                    raise RuntimeError("Missing GitHub comment receipt")
                comment = receipt
                outcome = "complete"
        except PermissionError:
            outcome = "denied"
        except Exception as exc:
            outcome = "failed"
            logger.warning("GitHub command failed (%s)", type(exc).__name__)
        finally:
            # Cancelling an await cannot terminate a blocking HTTP client.
            cancelled.set()
            await asyncio.shield(
                asyncio.to_thread(self.queue.finish, work, outcome, comment)
            )

    async def run(self) -> None:
        """Drain work on startup and after every wake, including across workers."""
        await self.reconcile()
        while not self.stopping:
            self.wake.clear()
            try:
                claim = asyncio.create_task(asyncio.to_thread(self.queue.claim))
                try:
                    work = await asyncio.shield(claim)
                except asyncio.CancelledError:
                    work = await claim
                    if work is not None:
                        await asyncio.to_thread(self.queue.finish, work, "interrupted")
                    raise
                if work is not None:
                    await self.handle(work)
                    continue
            except (sqlite3.Error, OSError, ValueError) as exc:
                logger.warning(
                    "GitHub delivery store unavailable (%s)", type(exc).__name__
                )
            try:
                await asyncio.wait_for(self.wake.wait(), 5)
            except TimeoutError:
                continue


async def start_github_worker(app: Any, core: Any) -> None:
    """Start only configured integrations. Hosted deployments must supply authority."""
    if not os.getenv("GITHUB_WEBHOOK_SECRET") or not os.getenv("GITHUB_REPOSITORY"):
        return
    if getattr(app.state, "github_task", None) is not None:
        return
    from penguin.project.contribution_git import hosted_execution

    authority = getattr(app.state, "github_authority", None)
    if authority is None:
        if hosted_execution():
            logger.warning("GitHub commands disabled without a hosted authority")
            return
        if not (
            os.getenv("GITHUB_TOKEN")
            or all(
                os.getenv(k)
                for k in (
                    "GITHUB_APP_ID",
                    "GITHUB_APP_INSTALLATION_ID",
                    "GITHUB_APP_PRIVATE_KEY_PATH",
                )
            )
        ):
            logger.warning("GitHub commands disabled without local authorization")
            return
        authority = GitHubAuthority()
    queue = await asyncio.to_thread(DeliveryQueue)
    await asyncio.to_thread(queue.recover)
    worker = GitHubWorker(
        queue,
        authority,
        getattr(core, "api_client", None),
        getattr(app.state, "github_fixes", None),
    )
    app.state.github_worker = worker
    app.state.github_task = asyncio.create_task(worker.run(), name="github-deliveries")


async def stop_github_worker(app: Any) -> None:
    """Stop admission and join the current worker. Queued claims survive shutdown."""
    task = getattr(app.state, "github_task", None)
    if task is None:
        return
    worker = app.state.github_worker
    worker.stopping = True
    worker.wake.set()
    app.state.github_worker = None
    app.state.github_task = None
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.to_thread(worker.queue.close)
