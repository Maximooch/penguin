"""Browser authentication endpoints independent of Engine or provider startup."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response
from fastapi.responses import PlainTextResponse

from penguin.web.middleware.limited_json import BoundedJSONRoute
from penguin.web.middleware.ws_ticket import TicketRequest, WebSocketTicket, mint_ticket
from penguin.web.services.browser_auth import (
    BrowserSession,
    LocalAuthSessionRequest,
    LoggedOut,
    authorize_browser,
    logout_browser,
    session_instructions,
)

__all__ = ["router"]

router = APIRouter(prefix="/api/v1/auth")
_bootstrap = APIRouter(route_class=BoundedJSONRoute)


@_bootstrap.post(
    "/session",
    response_model=BrowserSession,
    responses={
        400: {"description": "Invalid JSON or browser authentication disabled"},
        401: {"description": "Invalid local credential"},
        403: {"description": "Browser origin mismatch"},
        413: {"description": "JSON request exceeds 4 KiB"},
        415: {"description": "Expected uncompressed application/json"},
        429: {"description": "Failed login limit reached. Observe Retry-After."},
        503: {"description": "Login admission temporarily unavailable"},
    },
)
async def api_auth_session(
    body: LocalAuthSessionRequest, request: Request, response: Response
) -> BrowserSession:
    """Exchange a local bootstrap token or configured API key for a browser session."""
    return authorize_browser(body, request, response)


@_bootstrap.post(
    "/ws-ticket",
    response_model=WebSocketTicket,
    responses={
        400: {"description": "Invalid JSON"},
        401: {
            "description": "Authentication required or explicitly disabled",
            "headers": {
                "X-Penguin-Auth": {
                    "description": "Only returned on an explicitly unprotected server",
                    "schema": {"type": "string", "enum": ["disabled"]},
                }
            },
        },
        403: {"description": "Credential, origin or target not allowed"},
        413: {"description": "JSON request exceeds 4 KiB"},
        415: {"description": "Expected uncompressed application/json"},
        429: {"description": "Request limit reached. Observe Retry-After."},
        503: {"description": "WebSocket admission unavailable"},
    },
)
async def api_ws_ticket(
    body: TicketRequest, request: Request, response: Response
) -> WebSocketTicket:
    """Mint one same-origin WebSocket upgrade ticket valid for at most 30 seconds."""
    return await mint_ticket(body, request, response)


router.include_router(_bootstrap)


@router.get("/session", response_class=PlainTextResponse)
async def api_auth_session_info(request: Request) -> str:
    """Explain how to exchange a local startup token for a browser session."""
    return session_instructions(request)


@router.post("/logout", response_model=LoggedOut)
async def api_auth_logout(request: Request, response: Response) -> LoggedOut:
    """Clear the local Penguin browser session cookie."""
    return logout_browser(request, response)
