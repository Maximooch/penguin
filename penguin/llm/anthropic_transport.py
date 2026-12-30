"""Anthropic transport deadlines and cancellation-safe stream cleanup."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import anthropic
import httpx

from .contracts import ErrorCategory, FinishReason, LLMProviderError
from .provider_transform import build_llm_error

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = [
    "close_stream",
    "next_stream_event",
    "sdk_timeout",
    "stream_idle_seconds",
    "watch_stream",
]

logger = logging.getLogger(__name__)

_CONNECT_SECONDS = 5.0
_SETUP_SECONDS = 10.0
_DEFAULT_IDLE_SECONDS = 600.0
_IDLE_ENV = "PENGUIN_ANTHROPIC_STREAM_CHUNK_TIMEOUT_SECONDS"


def sdk_timeout(*, stream: bool) -> Any:
    """Use the SDK's native timeout type across httpx and httpx2 versions."""
    timeout_type = getattr(anthropic, "Timeout", httpx.Timeout)
    return timeout_type(
        connect=_CONNECT_SECONDS,
        write=_SETUP_SECONDS,
        pool=_SETUP_SECONDS,
        read=None if stream else _DEFAULT_IDLE_SECONDS,
    )


def stream_idle_seconds() -> float:
    """Keep the SDK's former idle allowance unless a positive override is set."""
    raw = os.getenv(_IDLE_ENV, "").strip()
    if not raw:
        return _DEFAULT_IDLE_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        seconds = 0.0
    if math.isfinite(seconds) and seconds > 0:
        return seconds
    logger.warning("Invalid %s, using %ss", _IDLE_ENV, _DEFAULT_IDLE_SECONDS)
    return _DEFAULT_IDLE_SECONDS


@asynccontextmanager
async def watch_stream(
    phase: str, *, seconds: float, model: str | None
) -> AsyncIterator[None]:
    """Bound one provider wait without moving request-local state to a task."""
    timer = asyncio.timeout(seconds)
    try:
        async with timer:
            yield
    except TimeoutError as exc:
        if not timer.expired():
            raise
        raise LLMProviderError(
            build_llm_error(
                message=f"Anthropic stream stalled during {phase}",
                provider="anthropic",
                model=model,
                category=ErrorCategory.TIMEOUT,
                retryable=True,
                finish_reason=FinishReason.ERROR,
                provider_data={"phase": phase, "chunk_timeout_seconds": seconds},
            )
        ) from exc


async def next_stream_event(iterator: AsyncIterator[Any]) -> Any:
    """Ignore keepalives within the current idle window."""
    while True:
        event = await anext(iterator, None)
        if event is None or event.type not in {"ping", "heartbeat"}:
            return event
        # Buffered keepalives can be returned synchronously in a tight loop.
        await asyncio.sleep(0)


async def close_stream(stream: Any) -> None:
    """Release a stream after success, failure or cancellation."""
    close = getattr(stream, "aclose", None) or getattr(stream, "close", None)
    if callable(close):
        try:
            async with asyncio.timeout(_SETUP_SECONDS):
                result = close()
                if inspect.isawaitable(result):
                    await result
        except Exception as exc:
            # Preserve the original provider outcome, including cancellation.
            logger.warning("Failed to close Anthropic stream (%s)", type(exc).__name__)
