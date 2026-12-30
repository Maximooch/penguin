"""The events WebSocket ends, and unsubscribes, when its client leaves.

Covers SM-75 (``events_ws``): the handler only slept in a loop and never read
the socket, and send errors were swallowed, so a client that left was never
noticed and its event bus subscriptions stayed until the server stopped.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.web import routes


class _Bus:
    def __init__(self) -> None:
        self.handlers: list[tuple[str, Any]] = []

    def subscribe(self, event: str, handler: Any) -> None:
        self.handlers.append((event, handler))

    def unsubscribe(self, event: str, handler: Any) -> None:
        self.handlers.remove((event, handler))


class _ServerSocket:
    """A socket as uvicorn presents it: a disconnect is seen only on receive."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.query_params: dict[str, str] = {}

    async def accept(self) -> None:
        return None

    async def send_json(self, _data: Any) -> None:
        raise RuntimeError("client is gone")

    async def receive(self) -> dict[str, Any]:
        return await self.inbox.get()


@pytest.mark.asyncio
async def test_client_disconnect_ends_the_stream_and_unsubscribes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    utils_bus, cli_bus = _Bus(), _Bus()

    async def no_auth(_websocket: Any) -> None:
        return None

    monkeypatch.setattr(routes, "require_websocket_auth", no_auth)
    monkeypatch.setattr(
        routes, "UtilsEventBus", SimpleNamespace(get_instance=lambda: utils_bus)
    )
    monkeypatch.setattr(
        routes, "CLIEventBus", SimpleNamespace(get_sync=lambda: cli_bus)
    )
    socket = _ServerSocket()
    core = SimpleNamespace(conversation_manager=None)

    handler = asyncio.create_task(routes.events_ws(socket, core))
    await asyncio.sleep(0.05)
    assert utils_bus.handlers and cli_bus.handlers

    socket.inbox.put_nowait({"type": "websocket.receive", "text": "ping"})
    socket.inbox.put_nowait({"type": "websocket.disconnect", "code": 1001})
    try:
        await asyncio.wait_for(handler, timeout=2.5)
    finally:
        handler.cancel()

    assert utils_bus.handlers == []
    assert cli_bus.handlers == []


class _Collector(_ServerSocket):
    def __init__(self) -> None:
        super().__init__()
        self.sent: asyncio.Queue[Any] = asyncio.Queue()
        self.closed: int | None = None

    async def send_json(self, data: Any) -> None:
        self.sent.put_nowait(data)

    async def close(self, code: int) -> None:
        self.closed = code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        {"type": "clarification_required"},
        {"status": {"type": "clarification_required"}},
        {"message_type": "clarification_issued"},
    ],
)
async def test_event_publisher_and_agent_filter_before_projecting_private_status(
    event: dict[str, Any],
) -> None:
    from penguin.security.approval_owner import approval_owner_scope
    from penguin.web.services.event_stream import stream_events

    socket, bus, ui = _Collector(), _Bus(), _Bus()
    socket.query_params["agent_id"] = "worker"
    handler = asyncio.create_task(stream_events(socket, None, "mine", bus, ui))
    try:
        await asyncio.sleep(0)
        notify = dict(ui.handlers)["message"]
        with approval_owner_scope("other"):
            await notify("message", {"agent_id": "worker", "content": "other"})
        with approval_owner_scope("mine"):
            await notify("message", {"agent_id": "different", "content": "wrong"})
            await notify(
                "message",
                {
                    **event,
                    "agent_id": "worker",
                    "content": "private",
                    "clarification": {"question_id": "q1", "answer": "secret"},
                },
            )
            await dict(bus.handlers)["bus.message"]({"sender": "worker"})
        assert await asyncio.wait_for(socket.sent.get(), 1) == {
            "event": "message",
            "data": {"question_id": "q1"},
        }
        assert await asyncio.wait_for(socket.sent.get(), 1) == {
            "event": "bus.message",
            "data": {"sender": "worker", "agent_id": "worker"},
        }
    finally:
        socket.inbox.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(handler, 1)
    assert not bus.handlers and not ui.handlers


@pytest.mark.asyncio
async def test_overflow_detaches_only_the_slow_subscriber() -> None:
    from penguin.web.services.event_stream import stream_events

    socket, bus, ui = _Collector(), _Bus(), _Bus()
    handler = asyncio.create_task(stream_events(socket, None, None, bus, ui))
    await asyncio.sleep(0)
    notify = dict(bus.handlers)["bus.message"]
    for _ in range(256):
        await notify({"sender": "worker"})
    await asyncio.wait_for(handler, 1)
    assert socket.closed == 1013
    assert not bus.handlers and not ui.handlers


@pytest.mark.asyncio
async def test_a_partial_subscription_is_rolled_back() -> None:
    from penguin.web.services.event_stream import stream_events

    class BrokenBus(_Bus):
        def subscribe(self, event: str, handler: Any) -> None:
            if self.handlers:
                raise RuntimeError("offline")
            super().subscribe(event, handler)

    socket, bus, ui = _Collector(), _Bus(), BrokenBus()
    with pytest.raises(RuntimeError, match="offline"):
        await stream_events(socket, None, None, bus, ui)
    assert not bus.handlers and not ui.handlers


@pytest.mark.asyncio
async def test_telemetry_disconnect_stops_an_inflight_snapshot() -> None:
    from penguin.web.services.telemetry import stream_telemetry

    socket = _Collector()
    started, stopped = asyncio.Event(), asyncio.Event()

    async def collect() -> dict[str, Any]:
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    core = SimpleNamespace(get_telemetry_summary=collect)
    handler = asyncio.create_task(stream_telemetry(socket, core))
    await asyncio.wait_for(started.wait(), 1)
    socket.inbox.put_nowait({"type": "websocket.disconnect"})
    await asyncio.wait_for(handler, 1)
    assert stopped.is_set()


def test_filter_snapshot_preserves_zero_counts_without_mutating_the_source() -> None:
    from penguin.web.services.telemetry import filter_snapshot, telemetry_interval

    snapshot = {
        "agents": {"first": {}, "second": {}},
        "tokens": {"per_agent": {"first": 0, "second": 3}, "total": 3},
    }
    assert filter_snapshot(snapshot, "first") == {
        "agents": {"first": {}},
        "tokens": {"per_agent": {"first": 0}, "total": 3},
    }
    assert filter_snapshot(snapshot, "second")["tokens"]["per_agent"] == {"second": 3}
    assert telemetry_interval("inf") == telemetry_interval("NaN") == 2.0
    assert telemetry_interval("0.001") == 0.5
    assert telemetry_interval("120") == 60.0
