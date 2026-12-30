"""Exchange a verified web credential for a single same-origin socket handshake."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import time
from typing import TYPE_CHECKING, Any, Literal, get_args

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from penguin.security.approval_owner import approval_owner
from penguin.web.middleware.auth import (
    AuthConfig,
    AuthenticationError,
    _browser_owner,
    _is_loopback_host,
    _is_loopback_peer,
    extract_session_cookie,
    get_session_secret,
    require_auth,
    require_local_owner,
    validate_session_token,
)
from penguin.web.middleware.origin import browser_origin
from penguin.web.middleware.web_limits import credential_bucket
from penguin.web.services.ticket_store import issue_ticket, take_ticket
from penguin.web.services.web_admission import AdmissionUnavailable

if TYPE_CHECKING:
    from fastapi import Request, Response, WebSocket
    from starlette.requests import HTTPConnection

__all__ = [
    "PROTOCOL",
    "TicketRequest",
    "WebSocketTicket",
    "check_ticket_handshake",
    "mint_ticket",
]

PROTOCOL = "penguin.ws.v1"
_PREFIX = "penguin.ticket."
_TTL = 30
_Target = Literal[
    "/api/v1/chat/stream",
    "/api/v1/tasks/stream",
    "/api/v1/events/ws",
    "/api/v1/ws/messages",
    "/api/v1/ws/telemetry",
]
_Method = Literal["api_key", "startup_token", "session", "jwt"]


class TicketRequest(BaseModel):
    """Choose exactly one supported socket path without query or fragment."""

    model_config = ConfigDict(strict=True, extra="forbid")
    path: _Target


class WebSocketTicket(BaseModel):
    """Offer the protocol and penguin.ticket.<ticket> in Sec-WebSocket-Protocol."""

    ticket: str = Field(repr=False, min_length=43, max_length=43)
    protocol: Literal["penguin.ws.v1"] = PROTOCOL
    expires_in: int = Field(ge=1, le=_TTL)


class _Grant(BaseModel):
    """Minimal persisted authority. No source token, user claims or network address."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    method: _Method
    issuer: Literal["api_key", "startup_token", "jwt"]
    owner: str = Field(pattern="^[a-f0-9]{64}$")
    quota_principal: str = Field(pattern="^[a-f0-9]{64}$")
    issued: int
    expires: int
    audience: str = Field(pattern="^[a-f0-9]{64}$")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _audience(connection: HTTPConnection, path: str, config: AuthConfig) -> str:
    if (
        not config.auth_enabled
        or path not in get_args(_Target)
        or config.is_public_endpoint(path)
    ):
        raise AuthenticationError("A protected WebSocket target is required")
    try:
        origin = browser_origin(connection)
    except ValueError as exc:
        raise AuthenticationError("Invalid WebSocket origin") from exc
    if origin.startswith("http://") and not (
        _is_loopback_peer(connection)
        and _is_loopback_host(connection.url.hostname or "")
    ):
        raise AuthenticationError("Tickets require HTTPS or loopback")
    return _hash(f"{origin}\0{path}")


def _seal(grant: _Grant, digest: str, config: AuthConfig) -> str:
    """Bind this receipt to the ticket and the current issuing authority."""
    proof = f"{digest}\0{grant.model_dump_json()}"
    if grant.method in {"session", "jwt"}:
        key = config.jwt_secret if grant.method == "jwt" else get_session_secret(config)
        if not key:
            raise AuthenticationError("Missing signing authority")
        data = f"penguin-websocket-v1\0{config.jwt_algorithm}\0{proof}".encode()
        proof = hmac.digest(key.encode(), data, "sha256").hex()
    return _browser_owner("ws-ticket-v1", proof, config)


def _current(grant: _Grant, connection: HTTPConnection, config: AuthConfig) -> None:
    if grant.issuer == "startup_token" and not _is_loopback_peer(connection):
        raise AuthenticationError("Local startup credentials require loopback")
    if grant.issuer != "jwt":
        require_local_owner(grant.issuer, grant.owner, config)


def _issue(request: Request, target: str, config: AuthConfig) -> WebSocketTicket:
    owner = approval_owner()
    method = getattr(request.state, "auth_method", None)
    if not owner or method not in get_args(_Method):
        raise AuthenticationError("A verified local credential is required")
    metadata = request.state.auth_metadata
    issuer = metadata.get("auth_method") if method == "session" else method
    if issuer not in {"api_key", "startup_token"} and method != "jwt":
        raise AuthenticationError("Invalid credential issuer")
    now = int(time.time())
    expires = now + _TTL
    if method in {"jwt", "session"} and "exp" in metadata:
        deadline = metadata["exp"]
        if type(deadline) not in (int, float) or deadline <= now:
            raise AuthenticationError("Expired credential")
        expires = min(expires, int(deadline))
    if expires <= now:
        raise AuthenticationError("Expired credential")
    grant = _Grant(
        method=method,
        issuer=issuer,
        owner=owner,
        quota_principal=credential_bucket(method, owner, metadata, config.jwt_secret)
        or owner,
        issued=now,
        expires=expires,
        audience=_audience(request, target, config),
    )
    _current(grant, request, config)
    token = secrets.token_urlsafe(32)
    digest = _hash(token)
    sealed = _seal(grant, digest, config) + "." + grant.model_dump_json()
    issue_ticket(digest, owner, expires, sealed)
    return WebSocketTicket(ticket=token, expires_in=expires - now)


async def mint_ticket(
    body: TicketRequest, request: Request, response: Response
) -> WebSocketTicket:
    """Only return the one-time secret after a durable, bounded reservation."""
    config = getattr(request.app.state, "auth_config", None) or AuthConfig()
    if not config.auth_enabled:
        raise HTTPException(
            401,
            "WebSocket tickets require authentication",
            headers={"X-Penguin-Auth": "disabled"},
        )
    await require_auth(request)
    try:
        ticket = await asyncio.to_thread(_issue, request, body.path, config)
    except AuthenticationError as exc:
        raise HTTPException(403, "WebSocket ticket issuance denied") from exc
    except AdmissionUnavailable as exc:
        raise HTTPException(503, "WebSocket admission unavailable") from exc
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "Referrer-Policy": "no-referrer",
        }
    )
    return ticket


def _consume(token: str, websocket: WebSocket, config: AuthConfig) -> _Grant:
    digest = _hash(token)
    receipt = take_ticket(digest)
    if not isinstance(receipt, str) or len(receipt) > 1024:
        raise AuthenticationError("Invalid WebSocket ticket")
    proof, _, payload = receipt.partition(".")
    try:
        grant = _Grant.model_validate_json(payload)
    except ValidationError as exc:
        raise AuthenticationError("Invalid WebSocket grant") from exc
    now = int(time.time())
    if (
        not proof.isascii()
        or not secrets.compare_digest(proof, _seal(grant, digest, config))
        or grant.audience != _audience(websocket, websocket.url.path, config)
        or not grant.issued <= now < grant.expires <= grant.issued + _TTL
    ):
        raise AuthenticationError("Invalid WebSocket grant")
    _current(grant, websocket, config)
    cookie = extract_session_cookie(websocket, config)
    if grant.method == "session" and not cookie:
        raise AuthenticationError("WebSocket session ended")
    if cookie:
        current = validate_session_token(cookie, config)["metadata"]["approval_owner"]
        if not secrets.compare_digest(current, grant.owner):
            raise AuthenticationError("WebSocket session changed")
    return grant


def _offer(websocket: WebSocket) -> str | None:
    """A malformed ticket offer must never fall back to cookie authentication."""
    scope = getattr(websocket, "scope", {})
    offers = scope.get("subprotocols", [])
    reserved = any(offer.lower().startswith("penguin.") for offer in offers)
    raw = websocket.headers.get("sec-websocket-protocol", "")
    if not reserved and "penguin." not in raw.lower():
        return None
    if (
        len(offers) != 2
        or offers[0] != PROTOCOL
        or not offers[1].startswith(_PREFIX)
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", offers[1][len(_PREFIX) :])
        or len(websocket.headers.getlist("sec-websocket-protocol")) > 1
        or "authorization" in websocket.headers
        or "x-api-key" in websocket.headers
        or "x-link-api-key" in websocket.headers
    ):
        raise AuthenticationError("Invalid WebSocket ticket protocol")
    return offers[1][len(_PREFIX) :]


async def check_ticket_handshake(
    websocket: WebSocket, config: AuthConfig
) -> dict[str, Any] | None:
    """Preserve the verified owner and method on a successful one-time upgrade."""
    if "origin" in websocket.headers or "sec-fetch-site" in websocket.headers:
        try:
            browser_origin(websocket)
        except ValueError as exc:
            raise AuthenticationError("Invalid WebSocket origin") from exc
    if "ticket" in getattr(websocket, "query_params", {}):
        raise AuthenticationError("Ticket URLs are unsupported")
    token = _offer(websocket)
    if token is None:
        return None
    grant = await asyncio.to_thread(_consume, token, websocket, config)
    websocket.state.ws_ticket_owner = grant.owner
    websocket.state.ws_quota_principal = grant.quota_principal
    websocket.state.ws_ticket_verified = True
    return {"method": grant.method, "subject": "websocket_client", "metadata": {}}
