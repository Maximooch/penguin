"""Process streaming helpers for :mod:`penguin.core`."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .stream_scope import StreamScope, resolve_stream_scope

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = [
    "EngineProcessContext",
    "prepare_engine_process_context",
    "stream_callback_scope",
]


@dataclass(frozen=True)
class EngineProcessContext:
    """Resolved stream context for an engine-backed process call."""

    stream_callback: Callable[[str, str], Awaitable[None]] | None
    scoped_conversation_id: str | None
    scoped_session_id: str | None
    stream_scope_id: str | None


def _callback_accepts_message_type(callback: Any) -> bool:
    try:
        return len(inspect.signature(callback).parameters) >= 2
    except Exception:
        return False


async def _invoke_external_stream_callback(
    callback: Any,
    chunk: str,
    message_type: str,
) -> None:
    accepts_message_type = _callback_accepts_message_type(callback)
    if asyncio.iscoroutinefunction(callback):
        if accepts_message_type:
            await callback(chunk, message_type)
        else:
            await callback(chunk)
        return

    if accepts_message_type:
        await asyncio.to_thread(callback, chunk, message_type)
    else:
        await asyncio.to_thread(callback, chunk)


@dataclass(frozen=True)
class _ProcessStream:
    """Capture the original scope even if callbacks run under another context."""

    owner: Any
    scope: StreamScope
    external: Any
    log: Any

    async def receive(self, chunk: str, message_type: str = "assistant") -> None:
        await self.owner._handle_stream_chunk(
            chunk,
            message_type=message_type,
            agent_id=self.scope.agent_id,
            stream_scope_id=self.scope.key,
            session_id=self.scope.session_id,
            conversation_id=self.scope.conversation_id,
        )
        if self.external:
            try:
                await _invoke_external_stream_callback(
                    self.external, chunk, message_type
                )
            except Exception as exc:
                self.log.error("Error in external stream_callback: %s", exc)


def stream_callback_scope(callback: Any) -> StreamScope | None:
    """Return the identity bound to a process callback, if it has one."""
    stream = getattr(callback, "__self__", None)
    return stream.scope if isinstance(stream, _ProcessStream) else None


def _fallback_session_id(
    conversation_manager: Any, conversation_id: str | None, execution_context: Any
) -> str | None:
    if (
        conversation_id
        or getattr(execution_context, "session_id", None)
        or getattr(execution_context, "conversation_id", None)
    ):
        return conversation_id
    getter = getattr(conversation_manager, "get_current_session", None)
    if not callable(getter):
        return None
    return getattr(getter(), "id", None)


def _prime_engine_conversation_manager(
    owner: Any,
    conversation_manager: Any,
    *,
    agent_id: str | None,
) -> None:
    engine = getattr(owner, "engine", None)
    if engine is None or not hasattr(engine, "prime_scoped_conversation_manager"):
        return
    prime_agent_id = agent_id or getattr(engine, "default_agent_id", "default")
    engine.prime_scoped_conversation_manager(prime_agent_id, conversation_manager)


def prepare_engine_process_context(
    owner: Any,
    *,
    conversation_manager: Any,
    conversation_id: str | None,
    agent_id: str | None,
    streaming: bool | None,
    stream_callback: Any,
    execution_context: Any,
    log: Any,
) -> EngineProcessContext:
    """Resolve engine process scope and build the optional stream callback."""
    engine_default = getattr(getattr(owner, "engine", None), "default_agent_id", None)
    scope = resolve_stream_scope(
        conversation_manager=conversation_manager,
        execution_context=execution_context,
        agent_id=agent_id
        or getattr(execution_context, "agent_id", None)
        or engine_default,
        fallback_session_id=_fallback_session_id(
            conversation_manager, conversation_id, execution_context
        ),
    )
    _prime_engine_conversation_manager(
        owner,
        conversation_manager,
        agent_id=scope.agent_id,
    )
    callback = _ProcessStream(owner, scope, stream_callback, log).receive
    return EngineProcessContext(
        stream_callback=callback if streaming else None,
        scoped_conversation_id=scope.conversation_id,
        scoped_session_id=scope.session_id,
        stream_scope_id=scope.key,
    )
