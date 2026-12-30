"""Shared request dependencies for the composed HTTP and WebSocket router."""

from fastapi import APIRouter, HTTPException, WebSocketException
from starlette.requests import HTTPConnection

from penguin.core import PenguinCore

__all__ = ["get_core", "router"]

router = APIRouter()


async def get_core(connection: HTTPConnection) -> PenguinCore:
    """Prefer the application's own runtime, including its unready state.

    Older embedders include the router directly and attach their runtime to
    it before startup. A managed app must never borrow that fallback.
    """
    core = getattr(connection.app.state, "core", getattr(router, "core", None))
    if core is None:
        if connection.scope["type"] == "websocket":
            raise WebSocketException(1013, reason="Runtime unavailable")
        raise HTTPException(503, detail="Runtime unavailable")
    return core
