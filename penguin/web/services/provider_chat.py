"""Keep provider retries and failures separate from chat answer content."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from penguin.llm.contracts import LLMProviderError
from penguin.llm.provider_events import failure_result, public_provider_error
from penguin.utils.errors import LLMEmptyResponseError

if TYPE_CHECKING:
    from asyncio import Queue

    from penguin.system.execution_context import ExecutionContext

__all__ = ["chat_failure", "process_chat_turn"]

logger = logging.getLogger(__name__)


def chat_failure(
    result: dict[str, Any], session_id: str | None
) -> dict[str, Any] | None:
    """Project an unsuccessful engine turn for both REST and WebSocket."""
    error = public_provider_error(result)
    if error is None:
        return None
    payload = {
        "response": "",
        "action_results": result.get("action_results", []),
        "aborted": bool(result.get("aborted")),
        "session_id": session_id,
        "status": result["status"],
        "recoverable": error["retryable"],
        "error": error,
    }
    usage = result.get("usage")
    if isinstance(usage, dict):
        payload["usage"] = {
            key: value
            for key, value in usage.items()
            if key
            in {
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "reasoning_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "cached_tokens",
            }
            and type(value) is int
            and value >= 0
        }
    return payload


async def process_chat_turn(
    core: Any,
    scope: ExecutionContext,
    *,
    reasoning_buffer: list[str] | None = None,
    stream_queue: Queue[Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Observe only retries belonging to this session and this request."""
    sid = scope.session_id or scope.conversation_id
    request_id = scope.request_id
    bus = getattr(core, "event_bus", None)
    observe = bool(
        sid
        and request_id
        and (reasoning_buffer is not None or stream_queue is not None)
        and callable(getattr(bus, "subscribe", None))
        and callable(getattr(bus, "unsubscribe", None))
    )

    async def retry(name: str, event: Any) -> None:
        if name != "opencode_event" or not isinstance(event, dict):
            return
        data = event.get("properties")
        if (
            event.get("type") != "provider.retry"
            or not isinstance(data, dict)
            or data.get("sessionID") != sid
            or data.get("requestID") != request_id
        ):
            return
        if reasoning_buffer is not None:
            reasoning_buffer.clear()
        if stream_queue is not None:
            safe = public_provider_error(
                {
                    "status": "provider_recoverable_error",
                    "error": data,
                }
            )
            if safe is None:
                return
            if data.get("category") in ("reservation", "empty_response"):
                safe["category"] = data["category"]
            safe.pop("message", None)
            safe.pop("partial_output", None)
            safe.pop("retryable", None)
            safe.update(sessionID=sid, requestID=request_id, recoverable=True)
            await stream_queue.put({"event": "provider.retry", "data": safe})

    if observe:
        try:
            bus.subscribe("opencode_event", retry)
        except Exception:
            logger.warning("Could not listen for provider retries", exc_info=True)
            observe = False
    try:
        return await core.process(**kwargs)
    except (LLMProviderError, LLMEmptyResponseError) as exc:
        # A custom core may propagate a typed failure instead of returning
        # the standard Engine result. Keep the same transport contract.
        return failure_result(exc)
    finally:
        if observe:
            try:
                bus.unsubscribe("opencode_event", retry)
            except Exception:
                logger.warning(
                    "Could not release provider retry listener", exc_info=True
                )
