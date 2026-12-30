"""Bind in-memory permission decisions to the authenticated caller."""

from __future__ import annotations

import hmac
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "approval_owner",
    "approval_owner_scope",
    "credential_owner",
    "isolated_approval_owner",
]

# Local grants are process-scoped. Authenticated web callers supply a stable
# secret so their persisted records remain scoped across server restarts.
# Never put the credential itself in a context shared with a tool or child task.
_key = secrets.token_bytes(32)
_owner: ContextVar[str | None] = ContextVar("approval_owner", default=None)


def credential_owner(method: str, credential: str, *, key: bytes | None = None) -> str:
    """Identify a verified credential without retaining it or its public prefix."""
    if not method or not credential:
        raise ValueError("An authenticated credential is required")
    payload = f"penguin-approval-owner\0{method}\0{credential}".encode()
    return hmac.digest(key or _key, payload, "sha256").hex()


def approval_owner() -> str | None:
    """Return the current owner. Local, unauthenticated calls share one scope."""
    return _owner.get()


@contextmanager
def approval_owner_scope(owner: str | None) -> Iterator[None]:
    """Propagate the verified owner through dispatch and restore the caller."""
    token = _owner.set(owner)
    try:
        yield
    finally:
        _owner.reset(token)


@contextmanager
def isolated_approval_owner() -> Iterator[None]:
    """Keep a delegated execution separate from every interactive principal."""
    with approval_owner_scope(secrets.token_hex(32)):
        yield
