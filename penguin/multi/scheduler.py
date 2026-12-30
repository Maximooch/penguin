"""Fair admission for child turns sharing a runtime, including nested waits."""

from __future__ import annotations

import asyncio
import os
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = ["ChildScheduler", "ChildSlot"]


@dataclass(eq=False)
class _Ticket:
    future: asyncio.Future[None]
    granted: bool = False

    def wake(self) -> None:
        """Handle cancellation after handoff but before the owning loop wakes."""
        if not self.future.done():
            self.future.set_result(None)


class ChildScheduler:
    """A FIFO admission queue shared by every root on one core.

    The queue tracks active child turns. Network requests have independent
    provider limits. A suspended parent never holds the final slot its children
    need to run.
    """

    def __init__(self, limit: int | None = None) -> None:
        self.limit = (
            int(os.getenv("PENGUIN_MAX_CONCURRENT_TASKS", "10"))
            if limit is None
            else limit
        )
        if self.limit < 1:
            raise ValueError("Child concurrency must be positive")
        self._lock = Lock()
        self._active = 0
        self._waiting = 0
        self._queue: deque[_Ticket] = deque()

    def stats(self) -> dict[str, int]:
        """Snapshot observability counters without exposing queue internals."""
        with self._lock:
            return {
                "limit": self.limit,
                "running": self._active,
                "queued": len(self._queue),
                "waiting": self._waiting,
                "available": self.limit - self._active,
            }

    def try_acquire(self) -> bool:
        """Resume immediately only if no older queued turn has a claim."""
        with self._lock:
            if self._active == self.limit or self._queue:
                return False
            self._active += 1
            return True

    async def acquire(self) -> None:
        """Queue without a deadline and return a raced grant on cancellation."""
        with self._lock:
            if self._active < self.limit and not self._queue:
                self._active += 1
                return
            ticket = _Ticket(asyncio.get_running_loop().create_future())
            self._queue.append(ticket)
        try:
            await ticket.future
        except BaseException:
            with self._lock:
                if ticket.granted:
                    self._handoff()
                elif ticket in self._queue:
                    self._queue.remove(ticket)
            raise

    def _handoff(self) -> None:
        while self._queue:
            ticket = self._queue.popleft()
            if ticket.future.cancelled():
                continue
            ticket.granted = True
            try:
                ticket.future.get_loop().call_soon_threadsafe(ticket.wake)
            except RuntimeError:
                # The waiting loop closed before the queued work could start.
                ticket.granted = False
                continue
            return
        self._active -= 1

    def release(self) -> None:
        """Transfer a slot directly to the oldest live ticket."""
        with self._lock:
            self._handoff()

    def note_wait(self, delta: int) -> None:
        """Count parked parent turns separately from turns waiting to start."""
        with self._lock:
            self._waiting += delta


class ChildSlot:
    """One cancellable admission, temporarily returned during nested observation."""

    def __init__(self, scheduler: ChildScheduler) -> None:
        self.scheduler = scheduler
        self._held = False
        self._closed = False
        self._observers = 0
        self._parked = False
        self._resume_lock = asyncio.Lock()
        self.owner: asyncio.Task | None = None

    @property
    def phase(self) -> str:
        """Expose the scheduler state independently of execution outcome."""
        if self._closed:
            return "released"
        if self._parked:
            return "waiting"
        return "running" if self._held else "queued"

    async def __aenter__(self) -> ChildSlot:
        self.owner = asyncio.current_task()
        try:
            await self.scheduler.acquire()
        except BaseException:
            self._closed = True
            raise
        self._held = True
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._closed = True
        self.owner = None
        self._stop_waiting()
        if self._held:
            self._held = False
            self.scheduler.release()

    def _stop_waiting(self) -> None:
        if self._parked:
            self._parked = False
            self.scheduler.note_wait(-1)

    async def resume(self) -> None:
        """Reacquire capacity before the next provider step after a bounded wait."""
        async with self._resume_lock:
            if self._closed or self._held:
                return
            self._stop_waiting()
            await self.scheduler.acquire()
            if self._closed:
                self.scheduler.release()
            else:
                self._held = True

    @asynccontextmanager
    async def observe(self, *, bounded: bool) -> AsyncIterator[None]:
        """Allow nested tasks to make progress and rejoin the same FIFO queue."""
        self._observers += 1
        if not self._parked:
            self._parked = True
            self.scheduler.note_wait(1)
        if self._held:
            self._held = False
            self.scheduler.release()
        try:
            yield
        finally:
            self._observers -= 1
            if not self._observers and not self._closed and not self._held:
                observer = asyncio.current_task()
                cancelled = (self.owner and self.owner.cancelling()) or (
                    observer and observer.cancelling()
                )
                if not cancelled and self.scheduler.try_acquire():
                    self._held = True
                    self._stop_waiting()
                elif not cancelled and not bounded:
                    await self.resume()
