"""Exchange local credentials and clear browser sessions without persisting keys."""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, SecretStr

from penguin.web.middleware.auth import (
    AuthConfig,
    AuthenticationError,
    authenticate_local_session_token,
    build_session_cookie_settings,
    create_session_token,
)
from penguin.web.middleware.origin import browser_origin

__all__ = [
    "BrowserSession",
    "LocalAuthSessionRequest",
    "LoggedOut",
    "authorize_browser",
    "logout_browser",
    "session_instructions",
]


class LocalAuthSessionRequest(BaseModel):
    """One credential in a bounded request. Never send it in a URL."""

    model_config = ConfigDict(extra="forbid", strict=True)
    token: SecretStr


class BrowserSession(BaseModel):
    """Public metadata for the newly issued HttpOnly cookie."""

    authenticated: Literal[True] = True
    method: Literal["api_key", "startup_token"]
    subject: str


class LoggedOut(BaseModel):
    """A browser client should discard the current local session."""

    authenticated: Literal[False] = False


def _config(request: Request) -> AuthConfig:
    return getattr(request.app.state, "auth_config", None) or AuthConfig()


def _same_origin(request: Request) -> None:
    try:
        browser_origin(request)
    except ValueError as exc:
        raise HTTPException(403, "Expected a same-origin browser request") from exc


def authorize_browser(
    body: LocalAuthSessionRequest, request: Request, response: Response
) -> BrowserSession:
    """Only verified, local-capability credentials can establish a browser session."""
    _same_origin(request)
    config = _config(request)
    if not config.auth_enabled:
        raise HTTPException(
            400, "Penguin local session auth is not enabled for this server."
        )
    token = body.token.get_secret_value()
    if not token.isascii():
        raise HTTPException(401, "Invalid local authorization token")
    try:
        auth = authenticate_local_session_token(token, config, request)
        settings = build_session_cookie_settings(request, config)
        cookie = create_session_token(
            auth["subject"],
            auth_method=auth["method"],
            config=config,
            metadata=auth.get("metadata", {}),
        )
    except AuthenticationError as exc:
        raise HTTPException(401, str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(key=config.session_cookie_name, value=cookie, **settings)
    return BrowserSession(method=auth["method"], subject=auth["subject"])


def logout_browser(request: Request, response: Response) -> LoggedOut:
    """Clear the browser cookie using the same configured name and path."""
    _same_origin(request)
    config = _config(request)
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(
        key=config.session_cookie_name,
        path=config.session_cookie_path,
        httponly=True,
        secure=request.url.scheme == "https",
    )
    return LoggedOut()


def session_instructions(request: Request) -> str:
    """Explain the bootstrap flow without revealing the local token or keys."""
    if not _config(request).auth_enabled:
        return (
            "Penguin local session auth is not enabled for this server.\n"
            "Run uv run penguin-web with defaults to enable protected startup.\n"
        )
    return (
        "Penguin local session bootstrap endpoint.\n"
        'Use POST /api/v1/auth/session with JSON body {"token": "<startup token>"}.\n'
        "Use the startup token printed by penguin-web or a configured API key.\n"
        "TUI and CLI clients authenticate automatically.\n"
        "Headless clients can use PENGUIN_API_KEYS and the X-API-Key header.\n"
    )
