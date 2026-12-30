"""Lazy file maps and demand-driven workspace memory indexing."""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine
    from typing import Any

    from penguin.utils.file_map import FileMap

__all__ = ["LazyFileMap", "MemoryIndex"]

logger = logging.getLogger(__name__)


class LazyFileMap:
    """Share a scan among callers using the same root snapshot.

    Root changes replace this object. A slow scan only holds a lock on the
    old snapshot and can never publish its result for the new root.
    """

    def __init__(self, root: str) -> None:
        self.root = root
        self._map: FileMap | None = None
        self._lock = threading.Lock()

    def load(self, factory: Callable[[str], FileMap]) -> FileMap:
        """Build the snapshot once, retrying the next read after a failure."""
        with self._lock:
            if self._map is None:
                self._map = factory(self.root)
            return self._map


class MemoryIndex:
    """Share initialization between worker loops and run one scan on demand."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._initialization: Future[None] | None = None
        self.task: asyncio.Task[None] | None = None
        self.completed = False

    async def initialize(self, initialize: Callable[[], Awaitable[None]]) -> None:
        """Await one provider initialization without tying it to a waiter loop."""
        with self._lock:
            pending = self._initialization
            if pending is None:
                pending = self._initialization = Future()
                owner = True
            else:
                owner = False
        if not owner:
            await asyncio.shield(asyncio.wrap_future(pending))
            return
        try:
            await initialize()
        except BaseException as exc:
            with self._lock:
                self._initialization = None
            pending.set_exception(exc)
            raise
        pending.set_result(None)

    def schedule(self, scan: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Retry only on demand after failure or cancellation."""
        with self._lock:
            if self.task is not None and self.task.done():
                self._settle(self.task)
            if self.completed or self.task is not None:
                return
            task = asyncio.create_task(scan(), name="penguin-workspace-index")
            self.task = task
            # A task can be cancelled before its coroutine enters a try block.
            task.add_done_callback(self._settle)

    def _settle(self, task: asyncio.Task[None]) -> None:
        with self._lock:
            if self.task is not task:
                return
            self.task = None
            if task.cancelled():
                return
            error = task.exception()
            if error is None:
                self.completed = True
            else:
                logger.warning("Background memory indexing failed", exc_info=error)

    async def stop(self) -> None:
        """Cancel the owned scan and let the indexer release its workers."""
        with self._lock:
            task = self.task
        if task is None:
            return
        if task.done():
            self._settle(task)
            return
        loop = task.get_loop()
        if loop is asyncio.get_running_loop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        elif loop.is_running():
            stopped: Future[None] = Future()

            def cancel() -> None:
                task.add_done_callback(lambda _: stopped.set_result(None))
                task.cancel()

            loop.call_soon_threadsafe(cancel)
            await asyncio.shield(asyncio.wrap_future(stopped))
