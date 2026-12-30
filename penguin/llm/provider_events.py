"""Project provider outcomes onto the UI without exposing provider payloads."""

from __future__ import annotations

import inspect
import logging
import re
from secrets import token_hex
from typing import TYPE_CHECKING, Any

from penguin.system.execution_context import get_current_execution_context
from penguin.system.runtime_events import wrap_opencode_event

from .contracts import FinishReason, LLMProviderError
from .provider_transform import extract_retry_after_seconds

if TYPE_CHECKING:
    from collections.abc import Mapping

    from penguin.utils.errors import LLMEmptyResponseError

    from .retry import RetryNotice

__all__ = [
    "emit_provider_event",
    "failure_result",
    "is_identifier_only_reply",
    "public_provider_error",
    "retry_properties",
]

logger = logging.getLogger(__name__)

_MESSAGES = {
    "auth": "Provider authentication failed. Check your credentials or reconnect.",
    "billing": "Provider quota exhausted. Add credits or check billing limits.",
    "network": "Provider connection lost. Check your connection and retry.",
    "timeout": "The provider timed out. Try again in a moment.",
    "provider_unavailable": "The provider is unavailable. Try again in a moment.",
    "bad_request": "Provider rejected the request. Check the model and token limits.",
    "rate_limit": "The provider rate limit was reached. Wait a moment and retry.",
    "runtime": "The provider could not complete the request.",
    "empty_response": "The provider returned no answer. Try again with less context.",
    "identifier_only": (
        "The provider returned only a message identifier. Check the last tool "
        "result before continuing. Do not repeat an unconfirmed action."
    ),
    "unknown": "The provider request failed.",
}
_FAILURES = frozenset(
    {"provider_recoverable_error", "provider_error", "llm_empty_response_error"}
)


def is_identifier_only_reply(
    text: str, session_id: str | None, messages: list[dict[str, Any]]
) -> bool:
    """Identify bare local message IDs, allowing literals from the latest prompt."""
    if not isinstance(text, str) or not text.strip().startswith("msg_"):
        return False
    if not isinstance(session_id, str) or not session_id:
        return False
    # Match PartEventAdapter._next_id exactly for this conversation. Never
    # treat arbitrary IDs in a code example or a different session as an error.
    fragment = re.sub(r"[^a-zA-Z0-9]+", "_", session_id).strip("_")
    token = text.strip()
    if not fragment or not re.fullmatch(
        rf"msg_{fragment}_[0-9]{{13}}_[0-9]{{2,}}", token
    ):
        return False
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return token not in content
        if isinstance(content, list):
            return not any(
                token in block["text"]
                for block in content
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            )
        break
    return True


def _diagnostic_id(value: Any) -> str:
    # Only locally generated identifiers are safe. An upstream error can
    # contain arbitrary text, including a forged "diag_id=" fragment.
    if isinstance(value, str) and re.fullmatch(
        r"(?:llm|oaoc|or|ant)_[0-9a-f]{8,32}", value
    ):
        return value
    return f"llm_{token_hex(5)}"


def public_provider_error(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """Select safe fields from a current or legacy engine failure."""
    status = result.get("status")
    if not isinstance(status, str) or status not in _FAILURES:
        return None
    error = result.get("error")
    if not isinstance(error, dict):
        error = {}
    category = error.get("category")
    if status == "llm_empty_response_error" and category != "identifier_only":
        category = "empty_response"
    elif not isinstance(category, str) or category not in _MESSAGES:
        category = "unknown"
    message = _MESSAGES[category]
    if error.get("finish_reason") == FinishReason.LENGTH.value:
        message = "The provider reached its output token limit before finishing."
    elif error.get("finish_reason") == FinishReason.CONTENT_FILTER.value:
        message = "The provider stopped this request because of its content filter."
    safe = {
        "category": category,
        "message": message,
        "retryable": status == "provider_recoverable_error",
        "diagnostic_id": _diagnostic_id(error.get("diagnostic_id")),
        "partial_output": error.get("partial_output") is True,
    }
    for key in ("attempt", "max_attempts", "status_code"):
        n = error.get(key)
        if type(n) is int and 0 < n <= 999:
            safe[key] = n
    if error.get("finish_reason") in tuple(reason.value for reason in FinishReason):
        safe["finish_reason"] = error["finish_reason"]
    group = error.get("attempt_group_id")
    if isinstance(group, str) and re.fullmatch(r"[0-9a-f]{32}", group):
        safe["attempt_group_id"] = group
    delay = extract_retry_after_seconds(
        {"retry_after_seconds": error.get("retry_after_seconds")}
    )
    if delay is not None:
        safe["retry_after_seconds"] = delay
    return safe


def failure_result(error: LLMProviderError | LLMEmptyResponseError) -> dict[str, Any]:
    """Build a terminal engine result with no assistant text or raw diagnostics."""
    details = {
        "diagnostic_id": error.diagnostic_id,
        "attempt": error.diagnostics.get("attempts"),
        "max_attempts": error.diagnostics.get("max_attempts"),
        "attempt_group_id": error.diagnostics.get("attempt_group_id"),
    }
    if isinstance(error, LLMProviderError):
        status = "provider_recoverable_error" if error.retryable else "provider_error"
        details.update(
            category=error.category.value,
            partial_output=error.partial_output,
            status_code=error.status_code,
            finish_reason=error.finish_reason.value if error.finish_reason else None,
            retry_after_seconds=error.retry_after_seconds,
        )
    else:
        status = "llm_empty_response_error"
        if error.diagnostics.get("identifier_only") is True:
            details["category"] = "identifier_only"
    return {
        "assistant_response": "",
        "status": status,
        "recoverable": status == "provider_recoverable_error",
        "error": public_provider_error({"status": status, "error": details}),
    }


def retry_properties(notice: RetryNotice) -> dict[str, Any]:
    """Project an automatic retry without relaying arbitrary upstream identifiers."""
    return {
        "category": notice.category,
        "attempt_group_id": notice.attempt_group_id,
        "attempt": notice.attempt,
        "max_attempts": notice.max_attempts,
        "retry_after_seconds": notice.retry_after_seconds,
        "diagnostic_id": _diagnostic_id(notice.diagnostic_id),
        "recoverable": True,
    }


async def emit_provider_event(
    core: Any,
    event_type: str,
    properties: dict[str, Any],
    *,
    session_id: str | None,
    agent_id: str | None,
) -> None:
    """Publish a scoped retry or final failure without masking its outcome."""
    emit = getattr(core, "emit_ui_event", None)
    if not callable(emit):
        return
    context = get_current_execution_context()
    sid = (context.session_id or context.conversation_id) if context else None
    sid = sid or session_id
    if not isinstance(sid, str) or not sid:
        return
    payload = {
        key: properties[key]
        for key in (
            "category",
            "diagnostic_id",
            "attempt_group_id",
            "attempt",
            "max_attempts",
            "retry_after_seconds",
            "status_code",
            "partial_output",
            "recoverable",
        )
        if key in properties
    }
    payload["sessionID"] = sid
    if context and context.request_id:
        payload["requestID"] = context.request_id
    if agent_id:
        payload["agentID"] = agent_id
    try:
        outcome = emit(
            "opencode_event",
            wrap_opencode_event(
                event_type,
                payload,
                default_session_id=sid,
                default_agent_id=agent_id,
                default_directory=context.directory if context else None,
            ),
        )
        if inspect.isawaitable(outcome):
            await outcome
    except Exception:
        logger.warning("Could not publish %s", event_type, exc_info=True)
