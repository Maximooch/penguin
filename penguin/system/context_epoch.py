"""Request-local, append-only context selection with protected native exchanges."""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from penguin.llm.contracts import stable_payload_hash
from penguin.system.context_messages import (
    message_tokens,
    native_exchanges,
    project_messages,
    render_message,
)
from penguin.system.state import MessageCategory, Session
from penguin.system.tool_result_compactor import ToolResultCompactor
from penguin.utils.errors import ContextWindowExceededError

if TYPE_CHECKING:
    from penguin.prompt.request import RequestPrompt
    from penguin.system.context_window import ContextWindowManager
    from penguin.system.project_context import ProjectReferences
    from penguin.system.state import Message
    from penguin.system.summary_history import HistoryReference

__all__ = ["ContextEpoch"]
logger = logging.getLogger(__name__)


@dataclass
class ContextEpoch:
    """Freeze the model-visible prefix until source edits or safety limits."""

    session_id: str = ""
    source_signatures: list[str] = field(default_factory=list)
    selected_messages: list[Message] = field(default_factory=list, repr=False)
    prefix_ids: frozenset[str] = frozenset()
    shortened_outputs: int = 0
    generation: int = 0
    reason: str = "initial"
    limits: str | None = None
    prompt: RequestPrompt | None = field(default=None, repr=False)
    references: ProjectReferences | None = field(default=None, repr=False)
    summary_checked: bool = False
    summary: HistoryReference | None = field(default=None, repr=False)
    summary_scope: str | None = field(default=None, repr=False)

    @staticmethod
    def _limits(manager: ContextWindowManager | None) -> str | None:
        if manager is None:
            return None
        return stable_payload_hash(
            {
                "window": manager.max_context_window_tokens,
                "images": manager.max_context_images,
                "provider": getattr(manager.model_config, "provider", None),
                "model": getattr(manager.model_config, "model", None),
                "framing": manager.include_message_framing,
                "policy": manager.policy.model_dump(),
            }
        )

    @staticmethod
    def _size(messages: list[Message], manager: ContextWindowManager) -> None:
        # The raw transcript's cached counts can belong to a different model.
        for message in messages:
            message.tokens = message_tokens(
                message,
                manager.estimate_tokens,
                include_framing=manager.include_message_framing,
            )
            if manager.extra_message_tokens:
                message.tokens += manager.extra_message_tokens(message)

    def select(self, source: Session, manager: ContextWindowManager | None) -> Session:
        """Select a detached request packet, leaving the durable session intact."""
        projected = project_messages(source)
        signatures = [
            stable_payload_hash(
                (message.id, message.category.name, render_message(message))
            )
            for message in projected
        ]
        limits = self._limits(manager)
        previous = len(self.source_signatures)
        reason = "initial"
        if self.generation:
            if self.session_id != source.id:
                reason = "session_changed"
            elif self.limits != limits:
                reason = "limits_changed"
            elif signatures[:previous] != self.source_signatures:
                reason = "source_changed"
            elif any(
                message.category is MessageCategory.SYSTEM
                for message in projected[previous:]
            ):
                reason = "prefix_changed"
            elif (
                0 < previous < len(projected)
                and projected[previous].role == "tool"
                and projected[previous - 1].role in {"assistant", "tool"}
                and not any(
                    message.id == projected[previous - 1].id
                    for message in self.selected_messages
                )
            ):
                # A caller can inspect a still-incomplete multi-tool exchange.
                # Once the missing result arrives, reconsider its omitted owner.
                reason = "tool_group_completed"
            else:
                reason = "append"

        # The packet only needs the projected tool fields. Never deep-copy raw
        # tool artifacts, lifecycle events or session metadata on every step.
        packet = Session(
            id=source.id,
            created_at=source.created_at,
            last_active=source.last_active,
        )
        compactor = (
            ToolResultCompactor(
                source,
                manager.policy.tool_outputs,
                manager.estimate_tokens,
                artifact_dir=manager.artifact_dir,
            )
            if manager
            else None
        )
        if reason == "append":
            additions = copy.deepcopy(projected[previous:])
            if manager and compactor:
                compactor.apply(additions, historical=False)
                self._size(additions, manager)
            packet.messages = [*copy.deepcopy(self.selected_messages), *additions]
            if manager:
                stats = manager.analyze_session(packet)
                if stats["image_count"] > manager.max_context_images:
                    reason = "image_limit"
                elif stats["total_tokens"] > manager.max_context_window_tokens:
                    reason = "safety_limit"

        if reason != "append":
            packet.messages = copy.deepcopy(projected)
            if manager and compactor:
                if (
                    sum(
                        manager._image_part_count(message.content)
                        for message in packet.messages
                    )
                    > manager.max_context_images
                ):
                    packet = manager._handle_image_trimming(packet)
                manager.recent_output_ids = compactor.apply(
                    packet.messages, historical=True
                )
                self._size(packet.messages, manager)
                packet = manager.process_session(packet)
                if packet.total_tokens > manager.max_context_window_tokens:
                    raise ContextWindowExceededError(
                        "Context exceeds model limit after priority trimming"
                    )
            # A safety rebase may replace an image or trim an exchange. It
            # must not promote unrelated notes ahead of the current dialogue.
            if reason in {
                "initial",
                "session_changed",
                "prefix_changed",
                "source_changed",
            }:
                self.prefix_ids = frozenset(
                    message.id
                    for message in packet.messages
                    if message.category is MessageCategory.CONTEXT
                    and (message.metadata or {}).get("type") != "history_summary"
                )
            self.generation += 1
            logger.info(
                "cwm.epoch.rebase generation=%s reason=%s "
                "source_messages=%s selected_messages=%s",
                self.generation,
                reason,
                len(projected),
                len(packet.messages),
            )

        packet.messages = self._complete_tool_groups(projected, packet.messages)
        if manager:
            manager.reset_usage()
            for message in packet.messages:
                manager.update_usage(message.category, message.tokens)
        self.reason = reason
        self.limits = limits
        self.session_id = source.id
        self.source_signatures = signatures
        self.selected_messages = copy.deepcopy(packet.messages)
        self.shortened_outputs = sum(
            (message.metadata or {}).get("output_shortened") is True
            for message in packet.messages
        )
        return packet

    @staticmethod
    def _complete_tool_groups(
        source: list[Message], selected: list[Message]
    ) -> list[Message]:
        """Drop incomplete native exchanges and keep legacy standalone results."""
        kept = {message.id for message in selected}
        incomplete: set[str] = set()
        declared: set[str] = set()
        paired: set[str] = set()
        for group, complete in native_exchanges(source):
            members = {message.id for message in group}
            declared.update(
                str(call.get("id") or "").strip()
                for call in group[0].metadata["tool_calls"]
                if isinstance(call, dict)
            )
            if not complete or not members <= kept:
                incomplete.update(members)
            else:
                paired.update(members)
        # A result separated from its native owner by another role is invalid,
        # even if some unrelated messages were later trimmed between them.
        return [
            message
            for message in selected
            if message.id not in incomplete
            and not (
                message.role == "tool"
                and message.id not in paired
                and (message.metadata or {}).get("tool_call_id") in declared
            )
        ]
