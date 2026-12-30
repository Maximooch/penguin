"""Keep provider retries and failures separate from chat answer content."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from penguin.channels.service import ChatService, ChatTurn
from penguin.llm.provider_events import public_provider_error

if TYPE_CHECKING:
    from asyncio import Queue
    from collections.abc import Awaitable, Callable

    from penguin.system.execution_context import ExecutionContext

__all__ = ["chat_failure", "process_chat_turn"]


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
    input_data: dict[str, Any],
    context: dict[str, Any] | None,
    context_files: list[str] | None,
    max_iterations: int | None,
    streaming: bool,
    stream_callback: Callable[[str, str], Awaitable[None]] | None,
    api_client_override: Any,
    model_config_override: Any,
    reasoning_buffer: list[str] | None = None,
    stream_queue: Queue[Any] | None = None,
) -> dict[str, Any]:
    """Bridge prepared UI input and retry notices to the shared ChatService."""

    async def on_retry(notice: dict[str, Any]) -> None:
        if reasoning_buffer is not None:
            reasoning_buffer.clear()
        if stream_queue is not None:
            await stream_queue.put({"event": "provider.retry", "data": notice})

    turn = ChatTurn(
        text=input_data["text"],
        scope=scope,
        client_message_id=input_data.get("client_message_id"),
        context=context,
        image_paths=tuple(input_data.get("image_paths") or ()),
        context_files=tuple(context_files or ()),
        max_iterations=max_iterations,
        streaming=streaming,
        model_config=model_config_override,
        api_client=api_client_override,
        tools_enabled=not (
            isinstance(context, dict) and context.get("tools_enabled") is False
        ),
    )
    return await ChatService(core).process_admitted(
        turn,
        on_fragment=stream_callback,
        on_retry=on_retry
        if reasoning_buffer is not None or stream_queue is not None
        else None,
    )
