"""Positive admission of private workspace notes for local chat clients."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from penguin.prompt.workspace import workspace_session
from penguin.web.middleware.auth import _is_loopback_peer

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

__all__ = ["local_workspace_session"]


def local_workspace_session(
    connection: Any,
    *,
    message: Any = None,
) -> AbstractContextManager[None]:
    """Only loopback UI credentials admit the operator's prompt and memory."""
    state = getattr(connection, "state", None)
    assigned = any(
        getattr(message, name, None) is not None
        for name in (
            "link_execution",
            "external_subscription_execution",
            "approval_policy",
        )
    )
    return workspace_session(
        enabled=(
            not assigned
            and getattr(state, "authenticated", False) is True
            and getattr(state, "auth_method", None) in {"startup_token", "session"}
            and _is_loopback_peer(connection)
        )
    )
