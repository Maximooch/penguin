"""Apply administrative requests on the event loop that owns the child tasks."""

from __future__ import annotations

import asyncio
import logging
from contextvars import Context
from typing import TYPE_CHECKING

from penguin.multi.disposal import release_runtime, stop_processes

if TYPE_CHECKING:
    from penguin.multi.controller import AgentTreeController

__all__ = ["AgentControlMonitor"]

logger = logging.getLogger(__name__)


class AgentControlMonitor:
    """One bounded database read per active root, independent of child count."""

    interval = 0.5

    def __init__(self, tree: AgentTreeController) -> None:
        self.tree = tree
        self._timer: asyncio.TimerHandle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._work: asyncio.Task[None] | None = None
        self._closed = False

    def arm(self) -> None:
        """Subscribe only while an event loop owns durable runtimes."""
        if (
            self._closed
            or not self.tree.store
            or not self.tree.runtimes
            or self._work is not None
        ):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._timer is not None and not self._timer.cancelled():
            if self._loop is not None and not self._loop.is_closed():
                return
        # Do not capture a child task, tool grant or request's execution scope.
        self._loop = loop
        self._timer = loop.call_later(self.interval, self._start, context=Context())

    def _start(self) -> None:
        self._timer = None
        if self.tree.runtimes and not self._closed:
            self._work = asyncio.create_task(self._check())

    async def _check(self) -> None:
        try:
            await self.apply()
        except Exception as error:
            logger.warning(
                "Child administration check failed: %s", type(error).__name__
            )
        finally:
            self._work = None
            self.arm()

    async def apply(self) -> None:
        """Join cancelled attempts and dispose externally retired leaf runtimes."""
        tree = self.tree
        if not tree.store:
            return
        # Compare a pre-read snapshot. Children admitted during the read
        # must never be interpreted as retired.
        observed = sorted(tree.runtimes.values(), key=lambda item: -item.depth)
        live, requests = await asyncio.to_thread(tree.store.controls, tree.root_id)
        for task_id in requests:
            await tree.executor.cancel_task(task_id)
        tree.executor.retry_pending_writes()
        for agent in {
            task.agent_id for task in tree.executor.followups.records.values()
        }:
            tree.executor.followups.wake(agent)
        for spec in observed:
            agent = spec.agent_id
            if (
                spec.runtime_id in live
                or tree.runtimes.get(agent) is not spec
                or agent in tree.retiring
            ):
                continue
            tree.retiring.add(agent)
            try:
                await stop_processes(tree.core, spec)
                release_runtime(tree, spec)
            finally:
                tree.retiring.discard(agent)

    async def close(self) -> None:
        """Join an active reconciliation before the tree disposes remaining work."""
        self._closed = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._work is not None:
            await self._work
