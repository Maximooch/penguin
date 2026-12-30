"""Keep each MCP transport's AnyIO cancel scopes on one dedicated task."""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

__all__ = ["owned_session"]

logger = logging.getLogger(__name__)


@asynccontextmanager
async def owned_session(
    open_session: Callable[[AsyncExitStack], Awaitable[Any]],
    timeout: float,
    disconnected: Callable[[Any, Exception], None],
) -> AsyncIterator[Any]:
    """Open and close one connection in the same task, in any server order.

    Entering multiple SDK transports on the shared manager task would nest
    their cancel scopes. Closing the first while a later one remains open
    would then violate AnyIO's last-in-first-out ordering.
    """
    ready: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    release = asyncio.Event()

    async def own_connection() -> None:
        try:
            async with AsyncExitStack() as resources:
                session = await open_session(resources)
                if ready.cancelled():
                    return
                ready.set_result(session)
                await release.wait()
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            elif not release.is_set() and not ready.cancelled():
                disconnected(ready.result(), ConnectionError("MCP connection closed"))
            raise
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            elif not release.is_set() and not ready.cancelled():
                disconnected(ready.result(), exc)
            else:
                logger.warning("MCP transport cleanup failed (%s)", type(exc).__name__)

    owner = asyncio.create_task(own_connection(), name="penguin-mcp-connection")
    try:
        yield await asyncio.wait_for(ready, timeout)
    finally:
        release.set()
        if ready.cancelled():
            owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
