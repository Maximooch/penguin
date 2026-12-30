"""Expose process liveness while the application prepares its shared core."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse

from penguin.web.health import runtime_identity

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from starlette.types import ASGIApp, Receive, Scope, Send

__all__ = ["CoreStartup", "StartupMiddleware"]
logger = logging.getLogger(__name__)

# These exact handlers only use credential state or the document in the request.
# Authentication, origin checks and JSON limits still run for each request.
_CORE_INDEPENDENT = frozenset(
    {
        ("GET", "/api/v1/auth/session"),
        ("POST", "/api/v1/auth/session"),
        ("POST", "/api/v1/auth/logout"),
        ("POST", "/api/v1/specs/parse"),
    }
)


class CoreStartup:
    """One initialization per lifespan, including failure and shutdown states."""

    def __init__(self, initialize: Callable[[], Awaitable[None]]) -> None:
        self._initialize = initialize
        self.phase = "idle"
        self.task: asyncio.Task[None] | None = None

    def start(self) -> asyncio.Task[None]:
        """Begin initialization after the event loop starts, without delaying bind."""
        if self.task is None:
            self.phase = "starting"
            self.task = asyncio.create_task(self._run(), name="penguin-core-startup")
        return self.task

    async def _run(self) -> None:
        try:
            await self._initialize()
        except Exception as exc:
            # Provider and configuration errors may include credentials or paths.
            logger.error("Penguin web startup failed (%s)", type(exc).__name__)
            self.phase = "failed"
        else:
            self.phase = "ready"

    async def stop(self) -> None:
        """Join construction before closing resources created in the worker."""
        if self.task is not None:
            await asyncio.shield(self.task)
        self.phase = "stopped"
        self.task = None


class StartupMiddleware:
    """Keep partially constructed core objects out of HTTP and WebSocket routes."""

    def __init__(self, app: ASGIApp, startup: CoreStartup) -> None:
        self.app = app
        self.startup = startup

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        if (
            scope["type"] == "http"
            and (scope["method"], scope["path"]) in _CORE_INDEPENDENT
        ):
            await self.app(scope, receive, send)
            return
        if self.startup.phase == "idle":
            # An ASGI embedder may intentionally disable lifespan delivery.
            # Static/auth endpoints and schema generation need no runtime.
            path = scope["path"]
            if path in {
                "/",
                "/chat",
                "/dashboard",
                "/authorize",
                "/openapi.json",
                "/favicon.ico",
                "/api/docs",
                "/api/redoc",
            } or path.startswith("/static/"):
                await self.app(scope, receive, send)
                return
            await asyncio.shield(self.startup.start())
        phase = self.startup.phase
        if phase == "ready":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1013})
            return
        health = scope["path"] == "/api/v1/health" and scope["method"] == "GET"
        body = {"service": "penguin", "status": phase, "ready": False}
        if health:
            body.update(runtime_identity())
        else:
            body["detail"] = {"error": {"code": f"RUNTIME_{phase.upper()}"}}
        headers = {"Cache-Control": "no-store"}
        if phase == "starting":
            headers["Retry-After"] = "1"
        response = JSONResponse(
            body,
            status_code=200 if health and phase == "starting" else 503,
            headers=headers,
        )
        await response(scope, receive, send)
