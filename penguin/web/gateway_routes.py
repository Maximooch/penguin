"""Daemon-only gateway endpoints."""

from typing import Any

from fastapi import APIRouter, Request, WebSocket

from penguin.web.services.gateway_rpc import gateway_socket, receive_webhook

__all__ = ["router"]

router = APIRouter(prefix="/api/v1/gateway", tags=["gateway"])


@router.websocket("/rpc")
async def rpc(socket: WebSocket) -> None:
    """Serve one authenticated CLI or dashboard connection."""
    await gateway_socket(socket)


@router.post("/webhook")
async def webhook(request: Request) -> dict[str, Any]:
    """Accept an authenticated event from a webhook relay."""
    return await receive_webhook(request)
