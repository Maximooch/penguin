"""Validated, authenticated JSON-RPC requests and per-client event subscriptions."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any, Literal

from anyio import create_task_group
from fastapi import (
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from penguin.gateway.channels import (
    AgentId,
    GatewayError,
    InboundContext,
    SessionId,
    WebhookAdapter,
)
from penguin.gateway.jobs import ScheduledJob
from penguin.web.middleware.auth import require_websocket_auth
from penguin.web.services.gateway_activity import transcript

if TYPE_CHECKING:
    from penguin.web.services.gateway import Gateway

__all__ = ["gateway_socket", "receive_webhook"]

logger = logging.getLogger(__name__)
_LIMIT = 256 * 1024


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    jsonrpc: Literal["2.0"]
    id: int | str
    method: str
    params: dict[str, Any] = Field(default_factory=dict)


class _JobId(BaseModel):
    id: AgentId


class _RunId(BaseModel):
    run_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class _Session(BaseModel):
    id: SessionId


class _Edit(BaseModel):
    text: str = Field(max_length=128 * 1024)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")


async def _invoke(gateway: Gateway, call: _Request) -> Any:
    """Dispatch only known operations and keep application errors structured."""
    params = call.params
    scheduler = gateway.scheduler
    match call.method:
        case "status":
            return await gateway.snapshot()
        case "chat":
            request = InboundContext.model_validate(params)
            return (await gateway.dispatcher.request("cli", request)).model_dump()
        case "sessions.get":
            session = _Session.model_validate(params)
            return await asyncio.to_thread(transcript, gateway.core, session.id)
        case "jobs.list":
            return await asyncio.to_thread(scheduler.store.entries)
        case "jobs.add":
            return {"id": await scheduler.add_job(ScheduledJob.model_validate(params))}
        case "jobs.remove":
            job = _JobId.model_validate(params)
            await scheduler.remove_job(job.id)
            return {"id": job.id}
        case "jobs.runs":
            job = _JobId.model_validate(params)
            return await asyncio.to_thread(scheduler.store.history, job.id)
        case "jobs.cancel":
            attempt = _RunId.model_validate(params)
            run = await asyncio.to_thread(scheduler.store.cancel, attempt.run_id)
            return run.to_dict()
        case "config.read":
            return gateway.config.read()
        case "config.save":
            edit = _Edit.model_validate(params)
            return gateway.config.save(edit.text, edit.revision)
        case _:
            raise GatewayError("Method not found", code="METHOD_NOT_FOUND")


def _error(code: int, message: str, detail: str | None = None) -> dict[str, Any]:
    """Construct a JSON-RPC error without echoing request fields."""
    return {"error": {"code": code, "message": message, "data": detail}}


async def _handle(gateway: Gateway, raw: str) -> tuple[dict[str, Any], str | None]:
    """Parse one frame. Bad input must not strand this or other clients."""
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": None}
    try:
        if len(raw.encode("utf-8")) > _LIMIT:
            return response | _error(-32600, "Request too large"), None
        call = _Request.model_validate(json.loads(raw))
        response["id"] = call.id
        if call.method in {"events.subscribe", "deliveries.subscribe"}:
            kind = "delivery" if call.method == "deliveries.subscribe" else "event"
            return response | {"result": {"subscribed": True}}, kind
        response["result"] = await _invoke(gateway, call)
    except (json.JSONDecodeError, RecursionError):
        response.update(_error(-32700, "Parse error"))
    except ValidationError as exc:
        if response["id"] is None:
            response.update(_error(-32600, "Invalid request"))
        else:
            first = exc.errors(include_input=False, include_context=False)[0]
            field = ".".join(map(str, first["loc"]))
            response.update(_error(-32602, f"{field or 'Parameters'}: {first['msg']}"))
    except GatewayError as exc:
        code = -32601 if exc.code == "METHOD_NOT_FOUND" else -32000
        response.update(_error(code, str(exc), exc.code))
    except Exception:
        logger.exception("Gateway RPC failed")
        response.update(_error(-32603, "Gateway operation failed"))
    return response, None


async def _stream(
    socket: WebSocket, gateway: Gateway, response: dict[str, Any], kind: str
) -> None:
    """Keep private CLI deliveries separate from the metadata-only activity feed."""
    source = gateway.dispatcher.cli if kind == "delivery" else gateway.activity
    with source.subscribe() as queue:
        await socket.send_json(response)

        # Keep both halves in the ASGI cancellation scope. Either a failed
        # send or a disconnect must release the subscription and its queue.
        frame = None
        async with create_task_group() as group:

            async def send() -> None:
                try:
                    while True:
                        item = await queue.get()
                        await socket.send_json(
                            {"jsonrpc": "2.0", "method": kind, "params": item}
                        )
                except WebSocketDisconnect:
                    group.cancel_scope.cancel()

            group.start_soon(send)
            frame = await socket.receive()
            group.cancel_scope.cancel()
        if frame and frame["type"] != "websocket.disconnect":
            await socket.close(code=1008, reason="Use a separate request socket")


async def gateway_socket(socket: WebSocket) -> None:
    """Authenticate before accepting the handshake, including same-origin cookies."""
    origin = socket.headers.get("origin")
    if origin and origin != f"http://{socket.headers.get('host')}":
        raise WebSocketException(code=1008, reason="Cross-origin connection refused")
    auth = await require_websocket_auth(socket, socket.app.state.auth_config)
    if auth["method"] == "anonymous":
        raise WebSocketException(code=1008, reason="Authentication required")
    gateway = socket.app.state.gateway
    await socket.accept()
    try:
        while True:
            frame = await socket.receive()
            if frame["type"] == "websocket.disconnect":
                return
            if frame.get("text") is None:
                await socket.close(code=1003, reason="Expected JSON text")
                return
            response, subscribe = await _handle(gateway, frame["text"])
            if subscribe:
                await _stream(socket, gateway, response, subscribe)
                return
            await socket.send_json(response)
    except WebSocketDisconnect:
        return


async def receive_webhook(request: Request) -> dict[str, Any]:
    """Bound raw bytes before parsing and forward a normalized, read-only prompt."""
    if not getattr(request.state, "authenticated", False):
        raise HTTPException(401, "Authentication required")
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "application/json"
    ):
        raise HTTPException(415, "Expected application/json")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _LIMIT:
            raise HTTPException(413, "Webhook body too large")
        raw.extend(chunk)
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise HTTPException(422, "Expected a JSON object")
        inbound = WebhookAdapter.normalize(payload)
        reply = await request.app.state.gateway.dispatcher.request("webhook", inbound)
        return reply.model_dump()
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "Invalid webhook message") from exc
    except GatewayError as exc:
        status = (
            422
            if exc.code in {"UNKNOWN_AGENT", "INVALID_SESSION", "INVALID_WEBHOOK"}
            else 502
        )
        if exc.code == "PERMISSIONS_DISABLED":
            status = 503
        raise HTTPException(status, str(exc)) from exc
