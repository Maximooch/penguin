"""Authorize and settle the OpenCode and native HTTP approval surfaces."""

from __future__ import annotations

import os
from typing import Any

from penguin.security.approval import ApprovalManager, ApprovalRequest, ApprovalScope

__all__ = [
    "REQUIRE_SESSION_ENV",
    "PermissionReplyRefused",
    "authorize_permission_reply",
    "reply_session_required",
    "resolve_permission_reply",
]

# When true, a reply that names no session is refused. Off by default so
# clients that predate the check keep working; a named session is always
# checked.
REQUIRE_SESSION_ENV = "PENGUIN_PERMISSION_REPLY_REQUIRE_SESSION"


class PermissionReplyRefused(PermissionError):
    """A reply may not resolve this request; ``status_code`` is the HTTP answer."""

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def reply_session_required() -> bool:
    """Return whether a reply must name its session."""
    return os.environ.get(REQUIRE_SESSION_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def authorize_permission_reply(request: Any, *claimed_sessions: Any) -> None:
    """Require every supplied body and header session to agree."""
    if request is None:
        return
    owner = getattr(request, "session_id", None)
    claims = {
        value.strip()
        for value in claimed_sessions
        if isinstance(value, str) and value.strip()
    }
    if not claims:
        if owner and reply_session_required():
            raise PermissionReplyRefused(
                "This permission request belongs to a session; the reply must "
                "name it (sessionID).",
                status_code=400,
            )
        return
    if len(claims) != 1 or (owner and owner not in claims):
        raise PermissionReplyRefused(
            "This permission request belongs to another session.",
            status_code=403,
        )


def resolve_permission_reply(
    manager: ApprovalManager,
    request_id: str,
    *claimed_sessions: Any,
    reply: str | None = None,
    scope: str | None = None,
    pattern: str | None = None,
    message: str | None = None,
) -> ApprovalRequest:
    """Apply one owner-checked reply, preserving the first terminal decision.

    OpenCode's ``always`` and native ``session`` remember the literal target.
    Only native ``pattern`` explicitly opts into glob matching.
    """
    request = manager.get_request(request_id)
    if request is None:
        raise PermissionReplyRefused("Permission request not found.", status_code=404)
    authorize_permission_reply(request, *claimed_sessions)
    if (reply is None) == (scope is None):
        raise PermissionReplyRefused("Provide a reply or scope.", status_code=400)
    if reply is not None:
        choices = {
            "once": ApprovalScope.ONCE,
            "always": ApprovalScope.SESSION,
            "reject": None,
        }
        decision = reply.strip().lower()
        if decision not in choices:
            raise PermissionReplyRefused(
                "Expected once, always or reject.", status_code=400
            )
        approval = choices[decision]
    else:
        try:
            approval = ApprovalScope((scope or "").strip().lower())
        except ValueError as exc:
            raise PermissionReplyRefused(
                "Expected once, session or pattern.", status_code=400
            ) from exc
    if approval == ApprovalScope.PATTERN:
        if not pattern or not pattern.strip():
            raise PermissionReplyRefused("A pattern is required.", status_code=400)
    elif pattern is not None:
        raise PermissionReplyRefused("Patterns require pattern scope.", status_code=400)

    result = (
        manager.deny(request_id, message=message)
        if approval is None
        else manager.approve(request_id, scope=approval, pattern=pattern)
    )
    if result is None:
        raise PermissionReplyRefused(
            "Permission request already resolved or expired.", status_code=409
        )
    return result
