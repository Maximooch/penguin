"""Dispatch one typed model attempt and account for it exactly once."""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import TYPE_CHECKING, Any

from .contracts import (
    LLMCallResult,
    LLMError,
    LLMProviderError,
    LLMRequestLifecycle,
    classify_call_outcome,
)
from .provider_limiter import ProviderQueueCancelled, limit_external_client

if TYPE_CHECKING:
    from collections.abc import Callable

    from .retry import AttemptGroup

logger = logging.getLogger(__name__)

__all__ = [
    "handler_has_pending_tool_call",
    "invoke_attempt",
    "notify_observer",
    "should_retry_provider_failure",
]


def _get_last_provider_error(api_client: Any) -> LLMError | None:
    try:
        getter = getattr(api_client, "get_last_error", None)
        provider_error = getter() if callable(getter) else None
    except Exception:
        return None
    return provider_error if isinstance(provider_error, LLMError) else None


def _get_last_request_lifecycle(api_client: Any) -> LLMRequestLifecycle | None:
    """Return the last request lifecycle from the client or its handler."""
    for source in (api_client, getattr(api_client, "client_handler", None)):
        getter = getattr(source, "get_last_request_lifecycle", None)
        if not callable(getter):
            continue
        try:
            lifecycle = getter()
        except Exception:
            logger.debug("Failed to read the request lifecycle", exc_info=True)
            continue
        if isinstance(lifecycle, LLMRequestLifecycle):
            return lifecycle
    return None


def _get_last_call_result(api_client: Any) -> LLMCallResult | None:
    try:
        getter = getattr(api_client, "get_last_response_result", None)
        result = getter() if callable(getter) else None
    except Exception:
        return None
    return result if isinstance(result, LLMCallResult) else None


async def _get_response_result(
    *,
    api_client: Any,
    messages: list[dict[str, Any]],
    stream: bool | None,
    stream_callback: Callable[..., Any] | None,
    extra_kwargs: dict[str, Any],
) -> LLMCallResult:
    result_getter = getattr(api_client, "get_response_result", None)
    if callable(result_getter):
        result = await result_getter(
            messages,
            stream=stream,
            stream_callback=stream_callback,
            **extra_kwargs,
        )
        if isinstance(result, LLMCallResult):
            return result
        # A provider call already happened. Never dispatch it again to
        # compensate for an invalid typed response.
        raise TypeError("get_response_result() must return LLMCallResult")

    text = await api_client.get_response(
        messages,
        stream=stream,
        stream_callback=stream_callback,
        **extra_kwargs,
    )
    result = _get_last_call_result(api_client)
    if result is not None:
        return result
    lifecycle = _get_last_request_lifecycle(api_client)
    provider_error = _get_last_provider_error(api_client) or (
        lifecycle.error if lifecycle is not None else None
    )
    return LLMCallResult(
        text=""
        if provider_error and _is_provider_error_response(text)
        else str(text or ""),
        status=classify_call_outcome(
            lifecycle_status=lifecycle.status if lifecycle is not None else None,
            error=provider_error,
        ),
        error=provider_error,
        lifecycle=lifecycle,
    )


def _is_provider_error_response(response: str | None) -> bool:
    if not isinstance(response, str):
        return False
    stripped = response.strip()
    return stripped.startswith("[Error:") or stripped.startswith("Error:")


def should_retry_provider_failure(
    *,
    provider_error: LLMError | None,
    response: str | None,
    streamed_assistant_chunk: bool,
    pending_tool_call: bool,
) -> bool:
    """Compatibility predicate for legacy error-string clients."""

    if provider_error is None or not provider_error.retryable:
        return False
    if streamed_assistant_chunk or pending_tool_call:
        return False
    if response and response.strip() and not _is_provider_error_response(response):
        return False
    return True


def handler_has_pending_tool_call(api_client: Any) -> bool:
    """Return whether the active handler captured a tool call to execute."""

    try:
        handler = getattr(api_client, "client_handler", None)
        checker = getattr(handler, "has_pending_tool_call", None)
        if callable(checker):
            return bool(checker())
    except Exception:
        return False
    return False


async def notify_observer(callback: Callable[..., Any] | None, data: Any) -> None:
    """Keep optional telemetry failures separate from provider outcomes."""
    if callback is None:
        return
    try:
        report = callback(data)
        if inspect.isawaitable(report):
            await report
    except Exception:
        logger.warning("Provider attempt observer failed", exc_info=True)


async def invoke_attempt(
    *,
    api_client: Any,
    messages: list[dict[str, Any]],
    stream: bool | None,
    stream_callback: Callable[..., Any] | None,
    extra_kwargs: dict[str, Any],
    group: AttemptGroup,
    attempt: int,
    usage_callback: Callable[[dict[str, Any]], Any] | None,
) -> LLMCallResult:
    """Dispatch exactly once, including when a legacy client raises."""
    result = None
    try:
        try:
            async with limit_external_client(api_client):
                result = await _get_response_result(
                    api_client=api_client,
                    messages=messages,
                    stream=stream,
                    stream_callback=stream_callback,
                    extra_kwargs=extra_kwargs,
                )
        except LLMProviderError as exc:
            lifecycle = _get_last_request_lifecycle(api_client)
            result = LLMCallResult(
                status=classify_call_outcome(
                    lifecycle_status=lifecycle.status if lifecycle else None,
                    error=exc.error,
                ),
                error=exc.error,
                lifecycle=lifecycle,
                streamed_assistant_chunks=exc.partial_output,
                diagnostic_id=exc.diagnostic_id,
            )
        group.record(result.lifecycle, attempt)
        return result
    except ProviderQueueCancelled:
        # Getters may still describe a previous attempt. A queued request
        # never reached the provider and must not claim that usage or ID.
        usage_callback = None
        raise
    except asyncio.CancelledError:
        group.record(_get_last_request_lifecycle(api_client), attempt)
        raise
    finally:
        if usage_callback is not None:
            usage = result.usage if result else {}
            if not usage:
                getter = getattr(
                    getattr(api_client, "client_handler", None), "get_last_usage", None
                )
                try:
                    usage = getter() if callable(getter) else {}
                except Exception:
                    logger.warning("Failed to collect provider usage", exc_info=True)
            await notify_observer(
                usage_callback, dict(usage) if isinstance(usage, dict) else {}
            )
