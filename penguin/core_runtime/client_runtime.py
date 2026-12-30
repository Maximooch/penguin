"""Stream delivery and shutdown for locally owned Python clients."""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

from penguin.core_runtime.stream_cleanup import stop_producer
from penguin.utils.errors import PenguinError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from penguin.core import PenguinCore

__all__ = ["ClientStream", "close_owned_core", "response_text"]

logger = logging.getLogger(__name__)


def response_text(result: Any) -> str:
    """Project a process result to public text without exposing a raw failure."""
    if (
        not isinstance(result, dict)
        or result.get("error")
        or result.get("status") in {"error", "failed", "session_not_found"}
    ):
        raise PenguinError("Chat failed.", code="CHAT_FAILED", recoverable=False)
    text = result.get("assistant_response")
    return text if isinstance(text, str) else ""


class ClientStream:
    """Deliver assistant text with backpressure and one terminal result."""

    def __init__(self, core: PenguinCore, **options: Any) -> None:
        self._queue: asyncio.Queue[str | None] = asyncio.Queue(32)
        self._closed = False
        self._task = asyncio.create_task(self._run(core, options))

    async def _receive(self, text: str, message_type: str = "assistant") -> None:
        if not self._closed and text and message_type == "assistant":
            await self._queue.put(text)

    async def _run(self, core: PenguinCore, options: dict[str, Any]) -> dict[str, Any]:
        try:
            return await core.process(
                **options, streaming=True, stream_callback=self._receive
            )
        except Exception as exc:
            logger.error("Client stream failed (%s)", type(exc).__name__)
            raise PenguinError(
                "Chat stream failed.", code="CHAT_FAILED", recoverable=False
            ) from None
        finally:
            if not self._closed:
                await self._queue.put(None)

    async def __aiter__(self) -> AsyncIterator[str]:
        delivered = False
        while (text := await self._queue.get()) is not None:
            if self._closed:
                return
            delivered = True
            yield text
        if self._closed:
            return
        response = response_text(await self._task)
        if not delivered and response:
            yield response

    async def close(self) -> None:
        """Wake a waiting consumer and cancel a producer even when the queue is full."""
        if self._closed:
            return
        self._closed = True
        while not self._queue.empty():
            self._queue.get_nowait()
        self._queue.put_nowait(None)
        await stop_producer(self._task)


async def close_owned_core(core: PenguinCore) -> None:
    """Stop this instance's workers before flushing its conversation stores.

    The process-wide provider pools may still be in use by other clients.
    """
    manager = getattr(core, "tool_manager", None)
    process_tools = getattr(manager, "_process_tools", None)
    async with AsyncExitStack() as cleanup:
        close = getattr(getattr(core, "conversation_manager", None), "close", None)
        if callable(close):
            cleanup.push_async_callback(asyncio.to_thread, close)
        if process_tools is not None:
            cleanup.push_async_callback(asyncio.to_thread, process_tools.cleanup)
        stop_memory = getattr(manager, "close_memory_provider", None)
        if not callable(stop_memory):
            stop_memory = getattr(manager, "stop_memory_indexing", None)
        stop_mcp = getattr(getattr(manager, "mcp_service", None), "shutdown", None)
        for stop in (
            stop_memory,
            stop_mcp,
            getattr(manager, "shutdown_background_agents", None),
        ):
            if callable(stop):
                cleanup.push_async_callback(stop)
