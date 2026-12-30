"""Single-message processing helpers for :mod:`penguin.core`."""

from __future__ import annotations

import copy
from contextlib import aclosing
from inspect import isasyncgen
from typing import Any

from penguin.core_runtime.conversation_gate import resolved_turn
from penguin.system.execution_context import get_current_execution_context

__all__ = ["process_message"]


def _message_manager(owner: Any, manager: Any, agent_id: str | None) -> Any:
    """Keep legacy methods bound to the request's conversation and API client."""
    from penguin.system.conversation_manager import ConversationManager

    base = getattr(manager, "_base_manager", None)
    if not isinstance(base, ConversationManager):
        return manager
    # The Engine's scoped view forwards unknown methods to the live base. A
    # request-local binding keeps process_message, load and save on this view.
    local = copy.copy(base)
    local.conversation = manager.conversation
    local.session_manager = local.conversation.session_manager
    clients = getattr(owner, "_agent_api_clients", {})
    local.api_client = (
        clients.get(agent_id) or base.api_client or getattr(owner, "api_client", None)
    )
    return local


async def process_message(
    owner: Any,
    *,
    message: str,
    context: dict[str, Any] | None,
    conversation_id: str | None,
    agent_id: str | None,
    context_files: list[str] | None,
    streaming: bool,
    resolve_conversation_manager: Any,
    log_error: Any,
    log: Any,
) -> str:
    """Process one user message through a resolved conversation manager."""
    try:
        async with resolved_turn(
            owner, agent_id, conversation_id, resolve_conversation_manager, log=log
        ) as selected:
            manager = _message_manager(owner, selected, agent_id)
            target = getattr(manager, "conversation", None)
            if conversation_id and callable(getattr(target, "load", None)):
                scope = get_current_execution_context()
                strict = bool(scope and scope.require_existing_session)
                if not target.load(conversation_id, require_existing_session=strict):
                    raise LookupError("Conversation could not be loaded")
                # The selected conversation must own context too. Do not reload
                # it a second time after appending the caller's context.
                conversation_id = None
            if context:
                for key, value in context.items():
                    manager.add_context(f"{key}: {value}")

            client = getattr(manager, "api_client", None)
            if client and not hasattr(client, "get_streaming_response"):
                streaming = False
            response = await manager.process_message(
                message=message,
                conversation_id=conversation_id,
                streaming=streaming,
                context_files=context_files,
            )
            if isasyncgen(response):
                # The public process_message/chat contract returns a string.
                # Finish the generator's persistence before releasing the gate.
                async with aclosing(response):
                    return "".join([part async for part in response])
            return response

    except Exception as exc:
        log_error(
            exc,
            context={
                "component": "core",
                "method": "process_message",
                "message": message,
            },
        )
        return f"Error processing message: {exc!s}"
