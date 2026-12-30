"""Assemble one provider input with a request-local context budget."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from penguin.prompt.request import RequestPrompt, activate_request_prompt
from penguin.prompt.workspace import add_workspace_context
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_loader import ContextFiles
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem
from penguin.system.project_context import ProjectReferences, reference_input
from penguin.system.state import MessageCategory

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager
    from pathlib import Path

    from penguin.llm.openrouter_reasoning import OpenRouterReplay

__all__ = ["ContextPacket", "build_context_packet", "prepare_context_packet"]
logger = logging.getLogger(__name__)
Messages = list[dict[str, Any]]


@dataclass(frozen=True)
class ContextPacket:
    """Provider rows and the matching usage snapshot for one model step."""

    messages: Messages
    window: ContextWindowManager | None = None
    prompt: RequestPrompt | None = field(default=None, repr=False)

    def activate(self, client: Any) -> AbstractContextManager[None]:
        """Bind only for the provider call, including its physical attempts."""
        return activate_request_prompt(client, self.prompt)


def _documents(
    conversation: Any, epoch: ContextEpoch, agent_id: str
) -> Callable[[], ProjectReferences] | None:
    source = getattr(conversation, "context_files", None)
    window = getattr(conversation, "context_window", None)
    if not isinstance(source, ContextFiles) or not isinstance(
        window, ContextWindowManager
    ):
        return None
    session = conversation.session
    identity = ProjectReferences.identity(source, session.id, agent_id)
    if epoch.references is not None and epoch.references.scope == identity:
        return None
    query, explicit = reference_input(session)
    return lambda: ProjectReferences.retrieve(
        source, window.policy, identity, query, explicit
    )


async def prepare_context_packet(
    conversation: Any,
    *,
    epoch: ContextEpoch | None = None,
    agent_id: str = "default",
    **kwargs: Any,
) -> ContextPacket:
    """Run cold filesystem reads outside the provider's event loop."""
    selection = epoch or ContextEpoch()
    load = _documents(conversation, selection, agent_id)
    if load is not None:
        selection.references = await asyncio.to_thread(load)
    return build_context_packet(
        conversation,
        epoch=selection if selection.references is not None else epoch,
        agent_id=agent_id,
        **kwargs,
    )


def build_context_packet(
    conversation: Any,
    *,
    api_client: Any,
    model_config: Any,
    tool_kwargs: dict[str, Any],
    apply_notice: Callable[[Messages], Messages],
    epoch: ContextEpoch | None = None,
    replay: OpenRouterReplay | None = None,
    artifact_dir: Path | None = None,
    core: Any = None,
    agent_id: str = "default",
) -> ContextPacket:
    """Reserve fixed overhead once, then select messages by category and recency."""
    window = getattr(conversation, "context_window", None)
    if not isinstance(conversation, ConversationSystem) or not isinstance(
        window, ContextWindowManager
    ):
        # Embedded clients may provide their own selection/formatting surface.
        messages = (
            conversation.get_formatted_messages(epoch=epoch)
            if epoch is not None
            else conversation.get_formatted_messages()
        )
        messages = apply_notice(messages)
        return ContextPacket(replay.prepare(messages) if replay else messages)

    manager = window.for_request(api_client=api_client, model_config=model_config)
    manager.artifact_dir = artifact_dir
    session = conversation.session
    selection = epoch or ContextEpoch()
    if selection.prompt is None:
        selection.prompt = RequestPrompt.capture(
            core, api_client, model_config, session.id, agent_id
        )
    if selection.prompt:
        if agent_id != selection.prompt.agent_id:
            raise ValueError("Prompt scope does not match agent")
        session = selection.prompt.project(session)
    latest_user = next(
        (
            message
            for message in reversed(session.messages)
            if message.role == "user" and message.category is MessageCategory.DIALOG
        ),
        None,
    )
    if latest_user:
        manager.protected_ids = frozenset((latest_user.id,))

    def count(value: Any) -> int:
        if not value:
            return 0
        return manager.estimate_tokens(
            json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        )

    # APIClient puts its prompt first, deduplicating an identical system row.
    prompt = (
        selection.prompt.text
        if selection.prompt
        else getattr(api_client, "system_prompt", None)
    )
    fixed = apply_notice([])
    system_rows = [
        {"role": row.role, "content": row.content}
        for row in session.messages
        if row.category is MessageCategory.SYSTEM and row.role == "system"
    ]
    fixed = [notice for notice in fixed if notice not in system_rows]
    injected = []
    if isinstance(prompt, str) and prompt:
        row = {"role": "system", "content": prompt}
        if row not in system_rows:
            injected.append(row)
    with activate_request_prompt(api_client, selection.prompt):
        injected = add_workspace_context(api_client, injected)
    schema_tokens = count(tool_kwargs)
    prompt_tokens = count([*injected, *fixed])
    manager.reserve_input(schema_tokens + prompt_tokens)
    load = _documents(conversation, selection, agent_id)
    if load is not None:
        selection.references = load()
    if selection.references is not None:
        session = selection.references.project(session, manager)
    if replay:
        manager.extra_message_tokens = lambda row: replay.token_overhead(
            (row.metadata or {}).get("tool_calls"), manager.estimate_tokens
        )
    try:
        messages = conversation.get_formatted_messages(
            epoch=selection, request_window=manager, request_session=session
        )
    finally:
        # Usage snapshots should not retain a provider or its opaque replay map.
        manager.extra_message_tokens = None
    messages = [*fixed, *messages]
    if replay:
        messages = replay.prepare(messages)
    logger.info(
        "cwm.packet strategy=%s model_window=%d input_limit=%d input_estimate=%d "
        "tool_schema_tokens=%d fixed_prompt_tokens=%d selected=%d skipped=%d "
        "shortened_outputs=%d categories=%s",
        manager.policy.strategy,
        manager.model_context_window_tokens,
        manager.input_ceiling,
        manager.get_token_usage()["total"],
        schema_tokens,
        prompt_tokens,
        len(selection.selected_messages),
        len(session.messages) - len(selection.selected_messages),
        selection.shortened_outputs,
        {category.name: manager.get_usage(category) for category in MessageCategory},
    )
    return ContextPacket(messages, manager, selection.prompt)
