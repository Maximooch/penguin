"""Bound the time a stream consumer waits for its producer to cancel."""

import asyncio
import logging
from typing import Any

__all__ = ["stop_producer"]

logger = logging.getLogger(__name__)

_STOP_TIMEOUT_SECONDS = 1.0
_retiring: set[asyncio.Task[Any]] = set()


def _observe_completion(task: asyncio.Task[Any]) -> None:
    _retiring.discard(task)
    if not task.cancelled():
        # On normal exhaustion the consumer has already received the result.
        # Late exceptions must not replace a caller's cancellation.
        task.exception()


async def stop_producer(task: asyncio.Task[Any]) -> None:
    """Cancel and drain a producer without suppressing consumer cancellation."""
    if task.done():
        _observe_completion(task)
        return
    _retiring.add(task)
    task.add_done_callback(_observe_completion)
    task.cancel()
    # wait_for() would keep waiting if a transport swallowed cancellation.
    _, pending = await asyncio.wait({task}, timeout=_STOP_TIMEOUT_SECONDS)
    if pending:
        logger.warning("A cancelled stream producer is still closing")
