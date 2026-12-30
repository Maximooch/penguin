"""Normalize OpenRouter HTTP and in-stream errors without recording raw payloads."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from .contracts import ErrorCategory, FinishReason
from .provider_transform import (
    build_llm_error,
    extract_retry_after_seconds,
    normalize_error_category,
)

if TYPE_CHECKING:
    from .contracts import LLMError

__all__ = ["openrouter_error"]

_AFFORDABLE = re.compile(r"\bcan only afford\s+([0-9][0-9,]{0,11})\b", re.I)


def _error_body(body: Any) -> dict[str, Any]:
    """The SDK may already have unwrapped the top-level error key."""
    if isinstance(body, str | bytes):
        try:
            body = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
    if not isinstance(body, dict):
        return {}
    error = body.get("error", body)
    return error if isinstance(error, dict) else {}


def openrouter_error(
    body: Any,
    *,
    provider: str,
    model: str,
    status: int | None = None,
    headers: Any = None,
    fallback: str = "Provider returned an error",
) -> LLMError:
    """Parse either a status failure or a provider error after HTTP 200.

    A 402 made temporary by in-flight reservations is retryable only when
    OpenRouter supplied an explicit wait. A token reservation correction is
    handled separately by the retry policy, once, before generation starts.
    """
    error = _error_body(body)
    message = str(error.get("message") or fallback)[:4096]
    code = error.get("code") or error.get("type") or status
    metadata = error.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    pre_generation = status is not None and status >= 400
    if (
        not status
        and str(code).isascii()
        and str(code).isdigit()
        and len(str(code)) == 3
    ):
        status = int(code)
    delay = extract_retry_after_seconds(headers)
    if delay is None:
        delay = extract_retry_after_seconds(metadata)
    details: dict[str, Any] = {
        "provider_name": str(metadata.get("provider_name") or "unknown provider")[:128],
        "error_code": code if isinstance(code, int | str) else None,
    }
    category = normalize_error_category(
        status_code=status, detail=f"{code} {error.get('type', '')} {message}"
    )
    if provider == "openrouter" and status == 402 and pre_generation:
        source = metadata.get("limit_source")
        if isinstance(source, str):
            details["limit_source"] = source[:128]
        if source == "openrouter_in_flight_budget":
            if delay is not None:
                category = ErrorCategory.RATE_LIMIT
        elif source in (None, "openrouter_credits"):
            match = _AFFORDABLE.search(message)
            if match:
                details["affordable_tokens"] = int(match[1].replace(",", ""))
    return build_llm_error(
        message=message,
        provider=provider,
        model=model,
        category=category,
        status_code=status,
        retry_after_seconds=delay,
        finish_reason=FinishReason.ERROR,
        provider_data=details,
    )
