"""Bind admission limits to authenticated callers and bounded route templates."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from dataclasses import dataclass
from ipaddress import ip_address
from typing import TYPE_CHECKING, Any

from fastapi.responses import JSONResponse
from starlette.routing import Match

from penguin.security.approval_owner import credential_owner
from penguin.web.services.quota_store import Bucket, attempt
from penguin.web.services.web_admission import AdmissionUnavailable
from penguin.web.services.web_redis import configured_redis

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from fastapi import WebSocket
    from starlette.requests import HTTPConnection

__all__ = [
    "RateLimited",
    "WebLimits",
    "allow_chat_turn",
    "credential_bucket",
    "http_failure",
]

_MINUTE = 60
_DAY = 86400
_MAX = 1_000_000_000
_FREE_READS = frozenset(
    {
        "/",
        "/authorize",
        "/chat",
        "/dashboard",
        "/api/v1/health",
        "/api/v1/auth/session",
        "/favicon.ico",
    }
)


class RateLimited(Exception):
    """A caller has exhausted one or more fixed admission windows."""

    def __init__(self, delay: int) -> None:
        super().__init__("Web request limit reached")
        self.retry_after = delay


def _configured(name: str, default: int = 0) -> int:
    key = "PENGUIN_WEB_" + name
    value = os.getenv(key, str(default)).strip()
    if (
        not value.isascii()
        or not value.isdecimal()
        or len(value) > 10
        or int(value) > _MAX
    ):
        raise ValueError(f"{key} must be an integer between 0 and {_MAX}")
    return int(value)


def _peer(connection: HTTPConnection) -> str:
    """Use the transport's verified peer, never a caller-supplied header."""
    client = getattr(connection, "client", None)
    if not client:
        return "unknown"
    host = client[0] if isinstance(client, tuple) else getattr(client, "host", "")
    try:
        address = ip_address(host)
    except ValueError:
        return "unknown"
    return str(getattr(address, "ipv4_mapped", None) or address)


def _templates(entries: Iterable[Any]) -> Iterator[Any]:
    """Walk included routers with their mount prefixes on newer FastAPI releases."""
    for entry in entries:
        candidates = getattr(entry, "effective_candidates", None)
        if callable(candidates):
            yield from _templates(candidates())
        else:
            yield getattr(entry, "starlette_route", None) or entry


def _route(connection: HTTPConnection) -> str:
    """Use registered route patterns so path IDs do not mint new budgets."""
    scope = connection.scope
    method = scope.get("method", "WS")
    if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "WS"}:
        method = "OTHER"
    for entry in _templates(connection.app.router.routes):
        match, child = entry.matches(scope)
        if match == Match.FULL:
            route = child.get("route", entry)
            pattern = getattr(route, "path_format", None) or getattr(
                route, "path", None
            )
            if pattern:
                return f"{method} {pattern}"
    return "unmatched"


def _exempt(connection: HTTPConnection) -> bool:
    if connection.scope["type"] != "http":
        return False
    method = connection.scope["method"]
    path = connection.url.path
    if method in {"GET", "HEAD"}:
        return path in _FREE_READS or path.startswith("/static/")
    if method == "POST":
        return path in {"/api/v1/auth/session", "/api/v1/auth/logout"}
    return False


def credential_bucket(
    method: str | None,
    owner: str | None,
    metadata: dict[str, Any],
    jwt_secret: str | None,
) -> str | None:
    """Map a verified credential to a quota principal, separate from approval grants."""
    if method in {None, "anonymous"}:
        return None
    if method in {"a2a_service", "link_service"}:
        # Each service has a single configured credential. Approval grants for
        # these callers are deliberately isolated per request.
        return method
    subject = metadata.get("sub")
    if method == "jwt" and isinstance(subject, str) and subject and jwt_secret:
        issuer = metadata.get("iss")
        return credential_owner(
            "web-quota-jwt",
            json.dumps([issuer if isinstance(issuer, str) else "", subject]),
            key=jwt_secret.encode(),
        )
    if not owner:
        raise AdmissionUnavailable("Missing authenticated quota principal")
    return owner


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class _Rule:
    name: str
    cap: int
    period: int
    per_route: bool


class WebLimits:
    """Charge only failed credentials by default. Content quotas are opt-in."""

    def __init__(self) -> None:
        self._failures = _configured("RATE_AUTH_PER_MINUTE", 60)
        self._rules = tuple(
            _Rule(name, cap, period, per_route)
            for name, period, per_route in (
                ("RATE_USER_PER_MINUTE", _MINUTE, False),
                ("RATE_ROUTE_PER_MINUTE", _MINUTE, True),
                ("QUOTA_USER_PER_DAY", _DAY, False),
                ("QUOTA_ROUTE_PER_DAY", _DAY, True),
            )
            if (cap := _configured(name))
        )
        self._backend = configured_redis()

    @property
    def enabled(self) -> bool:
        """Whether ordinary authenticated traffic requires budget admission."""
        return bool(self._rules)

    async def close(self) -> None:
        """Close any lazily opened Redis pool."""
        if self._backend is not None:
            await asyncio.to_thread(self._backend.close)

    async def _charge(self, buckets: tuple[Bucket, ...]) -> None:
        if buckets:
            delay = await asyncio.to_thread(attempt, buckets, self._backend)
            if delay:
                raise RateLimited(delay)

    async def failed(self, connection: HTTPConnection) -> None:
        """Throttle failed credentials without locking out other users behind NAT."""
        if self._failures:
            key = _digest("failed-auth", _peer(connection))
            await self._charge((Bucket(key, _MINUTE, self._failures),))

    async def admit(
        self, connection: HTTPConnection, principal: str | None
    ) -> tuple[Bucket, ...]:
        """Charge an HTTP request or the first request on a socket."""
        if not self.enabled or _exempt(connection):
            return ()
        caller = "user:" + principal if principal else "peer:" + _peer(connection)
        route = (
            _route(connection) if any(rule.per_route for rule in self._rules) else ""
        )
        buckets = tuple(
            Bucket(
                _digest(rule.name, caller, route if rule.per_route else ""),
                rule.period,
                rule.cap,
            )
            for rule in self._rules
        )
        await self._charge(buckets)
        return buckets

    async def next_turn(self, buckets: tuple[Bucket, ...]) -> None:
        """Debit another chat request under the identity verified at upgrade."""
        await self._charge(buckets)


def _error(exc: RateLimited | AdmissionUnavailable) -> dict[str, Any]:
    if isinstance(exc, RateLimited):
        return {
            "code": "RATE_LIMITED",
            "message": "Request limit reached. Try again later.",
            "retry_after": exc.retry_after,
        }
    return {
        "code": "ADMISSION_UNAVAILABLE",
        "message": "Request admission temporarily unavailable.",
        "retry_after": 1,
    }


def http_failure(exc: RateLimited | AdmissionUnavailable) -> JSONResponse:
    """Give the caller a bounded public error and an explicit retry interval."""
    error = _error(exc)
    return JSONResponse(
        {"detail": {"error": error}},
        status_code=429 if isinstance(exc, RateLimited) else 503,
        headers={"Retry-After": str(error["retry_after"]), "Cache-Control": "no-store"},
    )


async def allow_chat_turn(socket: WebSocket) -> bool:
    """Count additional turns, never streamed response fragments or heartbeats."""
    admission = getattr(getattr(socket, "state", None), "chat_admission", None)
    if not isinstance(admission, tuple):
        return True
    limits, buckets, prepaid = admission
    if prepaid:
        socket.state.chat_admission = (limits, buckets, False)
        return True
    try:
        await limits.next_turn(buckets)
    except (RateLimited, AdmissionUnavailable) as exc:
        await socket.send_json({"event": "error", "data": _error(exc)})
        await socket.close(code=1013)
        return False
    return True
