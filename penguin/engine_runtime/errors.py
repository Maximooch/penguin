"""Failures that must stop a request before a shared conversation is changed."""

from __future__ import annotations

from penguin.utils.errors import PenguinError

__all__ = ["ConversationScopeError"]


class ConversationScopeError(PenguinError):
    """The selected conversation cannot be isolated or is no longer writable."""

    def __init__(self) -> None:
        super().__init__(
            "The selected conversation is unavailable for this request.",
            code="CONVERSATION_SCOPE_UNAVAILABLE",
            recoverable=True,
            suggested_action="reload_conversation",
        )
