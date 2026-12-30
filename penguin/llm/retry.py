"""Bounded replay decisions for a single provider step."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .contracts import (
    ErrorCategory,
    FinishReason,
    LLMCallStatus,
    ProviderRequestStatus,
)
from .provider_transform import MAX_RETRY_AFTER_SECONDS, extract_retry_after_seconds

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .contracts import LLMCallResult, LLMRequestLifecycle

__all__ = [
    "AttemptGroup",
    "ProviderRetryPolicy",
    "RetryNotice",
    "bounded_recovery_messages",
    "wait_for_retry",
]

# Extra generation requests. Unknown providers get one replay.
_RETRIES = {"openrouter": 2, "anthropic": 2, "openai": 1, "link": 1}
_RESERVATION_MARGIN = 64
_MIN_RESERVATION = 512
_RECOVERY_TOOL_CHARS = 8192
_RECOVERY_PER_TOOL_CHARS = 2048
_OMITTED = "\n[output shortened for retry]\n"


@dataclass(frozen=True)
class RetryNotice:
    """Safe metadata for a reconnect notification. Attempt is one-based."""

    attempt_group_id: str
    attempt: int
    max_attempts: int
    category: str
    retry_after_seconds: float
    previous_request_id: str | None
    diagnostic_id: str | None


@dataclass
class AttemptGroup:
    """Connect independent attempt records without reopening terminal lifecycles."""

    group_id: str = field(default_factory=lambda: uuid4().hex)
    previous_request_id: str | None = None
    previous_error_category: str | None = None
    _request_ids: set[str] = field(default_factory=set, repr=False)

    def record(self, lifecycle: LLMRequestLifecycle | None, attempt: int) -> None:
        """Bind this attempt to its predecessor, preserving provider response IDs."""
        if lifecycle is None:
            return
        if lifecycle.attempt_group_id and lifecycle.attempt_group_id != self.group_id:
            # An adapter with its own reconnect policy already owns this record.
            return
        if lifecycle.request_id in self._request_ids:
            # Some SDK adapters still generate millisecond-granularity local IDs.
            lifecycle.request_id = f"{lifecycle.request_id}-{uuid4().hex}"
        lifecycle.attempt_group_id = self.group_id
        lifecycle.attempt = attempt
        lifecycle.previous_request_id = self.previous_request_id
        lifecycle.previous_error_category = self.previous_error_category
        self._request_ids.add(lifecycle.request_id)
        self.previous_request_id = lifecycle.request_id


@dataclass(frozen=True)
class _Retry:
    category: str
    delay: float
    max_output_tokens: int | None = None


async def wait_for_retry(
    delay: float,
    lifecycle: LLMRequestLifecycle | None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> None:
    """Expose a failed attempt's wait and always settle it before dispatch."""
    if delay <= 0:
        return
    if lifecycle is not None:
        lifecycle.advance(ProviderRequestStatus.RETRYING)
    try:
        await (sleep or asyncio.sleep)(delay)
    except asyncio.CancelledError:
        if lifecycle is not None:
            lifecycle.advance(ProviderRequestStatus.CANCELLED)
        raise
    finally:
        if lifecycle and lifecycle.status is ProviderRequestStatus.RETRYING:
            lifecycle.advance(ProviderRequestStatus.FAILED)


@dataclass(frozen=True)
class ProviderRetryPolicy:
    """A shared finite budget covers backoff, reservation and empty retries."""

    max_retries: int = 1
    initial_delay_seconds: float = 0.5

    def __post_init__(self) -> None:
        if not isinstance(self.max_retries, int) or self.max_retries < 0:
            raise ValueError("max_retries must be a nonnegative integer")
        if (
            not math.isfinite(self.initial_delay_seconds)
            or self.initial_delay_seconds < 0
        ):
            raise ValueError("initial_delay_seconds must be finite and nonnegative")

    @classmethod
    def for_client(
        cls, api_client: Any, model_config: Any = None, settings: Any = None
    ) -> ProviderRetryPolicy:
        """Use provider defaults, respecting a smaller engine retry limit."""
        handler = getattr(api_client, "client_handler", None)
        config = getattr(api_client, "model_config", None) or model_config
        provider = getattr(handler, "provider", None)
        if not isinstance(provider, str):
            provider = getattr(config, "provider", "")
        retries = _RETRIES.get(str(provider).lower(), 1)
        if getattr(handler, "owns_reconnects", False) is True:
            retries = 2
        limit = getattr(settings, "retry_attempts", None)
        if isinstance(limit, int):
            retries = max(0, min(retries, limit))
        delay = getattr(settings, "backoff_seconds", None)
        if not isinstance(delay, int | float):
            delay = cls.initial_delay_seconds
        return cls(max_retries=retries, initial_delay_seconds=delay)

    def delay(self, attempt: int, hint: float | None) -> float:
        """Use a valid server delay or bounded exponential backoff."""
        seconds = extract_retry_after_seconds({"retry_after_seconds": hint})
        if seconds is not None:
            return seconds
        return min(
            self.initial_delay_seconds * 2 ** min(max(attempt - 1, 0), 32),
            MAX_RETRY_AFTER_SECONDS,
        )

    def next_retry(
        self,
        result: LLMCallResult,
        *,
        attempt: int,
        visible: bool,
        pending: bool,
        requested_tokens: int | None,
        adjusted_reservation: bool,
        recovered_empty: bool,
    ) -> _Retry | None:
        """Return a safe next attempt or stop without replaying side effects."""
        error = result.error
        if (
            attempt > self.max_retries
            or recovered_empty
            or visible
            or pending
            or result.streamed_assistant_chunks
            or result.tool_call_started
            or result.pending_tool_call
            or result.tool_calls
            or result.text.strip()
            or result.status is LLMCallStatus.CANCELLED
            or result.finish_reason
            in {
                FinishReason.LENGTH,
                FinishReason.CONTENT_FILTER,
                FinishReason.TOOL_CALLS,
            }
            or (
                result.lifecycle
                and result.lifecycle.status is ProviderRequestStatus.CANCELLED
            )
        ):
            return None
        if error is None:
            if result.lifecycle and result.lifecycle.provider == "link":
                # An accepted, billed invocation must not be resubmitted on empty.
                return None
            return _Retry("empty_response", 0) if result.succeeded else None
        data = error.provider_data
        if (
            data.get("tool_call_started")
            or (
                error.provider == "link"
                and data.get("dispatch_state")
                not in {"not_started", "provider_rejected"}
            )
            or data.get("dispatch_outcome") in {"uncertain", "terminal_failure"}
            or data.get("dispatch_state") in {"started", "accepted", "dispatched"}
            or error.finish_reason
            in {
                FinishReason.LENGTH,
                FinishReason.CONTENT_FILTER,
                FinishReason.TOOL_CALLS,
            }
        ):
            return None
        if (
            error.provider == "openrouter"
            and error.status_code == 402
            and error.category is ErrorCategory.BILLING
            and not adjusted_reservation
            and not data.get("generation_started")
        ):
            affordable = data.get("affordable_tokens")
            if isinstance(affordable, int) and affordable >= _MIN_RESERVATION:
                allowance = max(_MIN_RESERVATION, affordable - _RESERVATION_MARGIN)
                if requested_tokens is not None and allowance < requested_tokens:
                    return _Retry("reservation", 0, allowance)
        if (
            result.status is LLMCallStatus.RETRYABLE_ERROR
            and error.retryable
            and error.category
            in {
                ErrorCategory.NETWORK,
                ErrorCategory.TIMEOUT,
                ErrorCategory.RATE_LIMIT,
                ErrorCategory.PROVIDER_UNAVAILABLE,
            }
        ):
            return _Retry(
                error.category.value, self.delay(attempt, error.retry_after_seconds)
            )
        return None


def bounded_recovery_messages(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Bound tool text for one empty retry, preserving IDs and tool adjacency.

    The suffix can hold an existing artifact handle. Keep that as well as the
    beginning of each recent result. Nothing here modifies the stored history.
    """
    tool_count = sum(row.get("role") == "tool" for row in messages)
    remaining = _RECOVERY_TOOL_CHARS
    # Reserve a nonempty omission marker for older tool IDs. Keep recent text
    # and existing artifact references in preference to old result content.
    marker_size = min(len(_OMITTED), remaining // max(tool_count, 1))
    outgoing = list(messages)
    changed = False
    for index in range(len(messages) - 1, -1, -1):
        row = messages[index]
        if row.get("role") != "tool":
            continue
        tool_count -= 1
        text = row.get("content")
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False, default=str)
        allowance = min(remaining - marker_size * tool_count, _RECOVERY_PER_TOOL_CHARS)
        if len(text) <= allowance:
            remaining -= len(text)
            continue
        changed = True
        available = max(0, allowance - len(_OMITTED))
        head = (available + 1) // 2
        tail = available // 2
        marker = _OMITTED if allowance >= len(_OMITTED) else "…"[:allowance]
        preview = text[:head] + marker + (text[-tail:] if tail else "")
        outgoing[index] = {**row, "content": preview}
        remaining -= len(preview)
    if changed:
        outgoing.append(
            {
                "role": "user",
                "content": (
                    "Continue from the recorded tool results. Long outputs "
                    "were shortened for this retry. Answer using the available "
                    "evidence without rerunning completed tools."
                ),
            }
        )
    return outgoing
