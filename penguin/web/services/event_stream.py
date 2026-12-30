"""Disconnect-aware fanout from Penguin event buses to a single subscriber."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from starlette.websockets import WebSocketDisconnect

from penguin.runtime.clarification_view import shared_status
from penguin.security.approval_owner import approval_owner

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from starlette.websockets import WebSocket

__all__ = ["stream_events", "until_disconnect"]

logger = logging.getLogger(__name__)
_UI = ("message", "stream_chunk", "human_message", "tool")
_CAPACITY = 128


async def _watch(socket: WebSocket) -> None:
    while (await socket.receive()).get("type") != "websocket.disconnect":
        continue


async def until_disconnect(
    socket: WebSocket, producer: Coroutine[Any, Any, None]
) -> None:
    """End either side of a socket on producer failure or transport loss."""
    tasks = (asyncio.create_task(_watch(socket)), asyncio.create_task(producer))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            await task
    except (WebSocketDisconnect, OSError):
        logger.debug("Event client disconnected")
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def stream_events(
    socket: WebSocket,
    core: Any,
    owner: str | None,
    messages: Any,
    ui: Any,
) -> None:
    """Send filtered events without blocking publishers behind a slow socket."""
    query = socket.query_params
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(_CAPACITY)
    subscriptions: list[tuple[Any, str, Callable[..., Any]]] = []
    closed = False

    def enqueue(name: str, payload: dict[str, Any]) -> None:
        nonlocal closed
        publisher = approval_owner()
        if closed or publisher != owner:
            return
        # Operator prompts have their own owner-checked route and SSE projection.
        for key in ("event", "type", "message_type"):
            kind = payload.get(key)
            if isinstance(kind, str) and kind.startswith(("permission.", "question.")):
                return
        filters = {
            "agent_id": payload.get("agent_id") or payload.get("sender"),
            "message_type": payload.get("message_type") or payload.get("type"),
            "channel": payload.get("channel"),
        }
        if any(
            query.get(key) and query[key] != value for key, value in filters.items()
        ):
            return
        status = payload.get("status")
        if isinstance(status, dict):
            status = status.get("type")
        public = shared_status(status, payload)
        for key in ("type", "message_type"):
            public = shared_status(payload.get(key), public)
        try:
            queue.put_nowait({"event": name, "data": public})
        except asyncio.QueueFull:
            closed = True
            # Stop at the first gap. A detached socket must not stall a turn.
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)

    async def bus_message(data: Any) -> None:
        if not isinstance(data, dict):
            return
        payload = dict(data)
        if "sender" in payload:
            payload.setdefault("agent_id", payload["sender"])
        enqueue("bus.message", payload)

    async def ui_message(kind: str, data: Any) -> None:
        if kind not in _UI or not isinstance(data, dict):
            return
        payload = dict(data)
        manager = getattr(core, "conversation_manager", None)
        payload.setdefault("agent_id", getattr(manager, "current_agent_id", None))
        if kind != "tool":
            payload.setdefault("message_type", "message")
        enqueue(kind, payload)

    async def send() -> None:
        while True:
            item = await queue.get()
            if item is None:
                await socket.close(code=1013)
                return
            await socket.send_json(item)

    def subscribe(bus: Any, name: str, callback: Callable[..., Any]) -> None:
        bus.subscribe(name, callback)
        subscriptions.append((bus, name, callback))

    try:
        if query.get("include_bus", "true").lower() != "false":
            subscribe(messages, "bus.message", bus_message)
        if query.get("include_ui", "true").lower() != "false":
            for name in _UI:
                subscribe(ui, name, ui_message)
        await until_disconnect(socket, send())
    finally:
        closed = True
        for bus, name, callback in reversed(subscriptions):
            try:
                bus.unsubscribe(name, callback)
            except Exception:
                logger.warning("Could not detach event subscription %s", name)
