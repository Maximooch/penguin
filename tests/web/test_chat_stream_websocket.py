"""Each reply on the chat WebSocket is its own stream, scoped to its session.

Covers SM-27: one queue was shared by every message on a connection, so
leftovers from one reply leaked into the next; the socket was not read while
a message was processed, so a client that left was not noticed; and tool
events from every session were forwarded to every socket.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from penguin.cli.events import EventBus
from penguin.system.execution_context import ExecutionContext
from penguin.web import routes
from tests.api.test_sse_and_status_scoping import _EventBus


class _Core:
    streaming_reasoning_content = ""

    def __init__(self, process: Any) -> None:
        self._process = process

    async def process(self, **kwargs: Any) -> dict[str, Any]:
        return await self._process(**kwargs)

    def finalize_streaming_message(self, **_kwargs: Any) -> None:
        return None


async def _none_async(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _no_runtime(*_args: Any, **_kwargs: Any) -> tuple[None, None]:
    return None, None


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "false")
    for name, value in {
        "_setup_approval_websocket_callbacks": lambda: None,
        "_setup_question_event_callbacks": lambda: None,
        "_bind_session_directory": lambda *_a, **_k: None,
        "_resolve_agent_mode": lambda *_a, **_k: None,
        "_persist_session_agent_mode": _none_async,
        "_build_execution_context": lambda _core, **kwargs: ExecutionContext(
            session_id=kwargs.get("session_id"),
            conversation_id=kwargs.get("conversation_id"),
            request_id="request",
        ),
        "_extract_paths_from_parts": lambda *_a, **_k: ([], []),
        "_extract_context_files_from_text": lambda *_a, **_k: [],
        "_normalize_context_files": lambda *_a, **_k: [],
        "_resolve_request_runtime_for_model": _no_runtime,
        "_apply_request_service_tier_override": lambda *_a, **_k: None,
        "_apply_reasoning_variant_override": lambda *_a, **_k: None,
        "_restore_reasoning_variant_override": lambda *_a, **_k: None,
        "_persist_session_model_selection": _none_async,
        "resolve_reasoning_payload": lambda *_a, **_k: None,
        "_build_reasoning_visibility_note": lambda **_k: None,
        "_build_reasoning_debug_snapshot": lambda **_k: {},
        "_persist_reasoning_debug_snapshot": lambda *_a, **_k: None,
    }.items():
        monkeypatch.setattr(routes, name, value)

    def open_socket(process: Any):
        app = FastAPI()
        app.include_router(routes.router)
        app.dependency_overrides[routes.get_core] = lambda: _Core(process)
        client = TestClient(app)
        return client.websocket_connect("/api/v1/chat/stream")

    return open_socket


def _reply(socket: Any) -> tuple[str, list[dict[str, Any]]]:
    """Read one reply; return its streamed text and the tool events in it."""
    text, tools = "", []
    while True:
        message = socket.receive_json()
        if message["event"] == "token":
            text += message["data"]["token"]
        elif message["event"] == "tool":
            tools.append(message["data"])
        elif message["event"] == "complete":
            return text, tools


def test_invalid_id_alias_rejected_before_stream_and_socket_stays_usable(
    connect,
) -> None:
    calls = []

    async def process(stream_callback: Any, input_data: dict, **_kw: Any) -> dict:
        calls.append(input_data["text"])
        await stream_callback("ok", "assistant")
        return {"assistant_response": "ok"}

    with connect(process) as socket:
        socket.send_json({"text": "bad", "session_id": "A", "conversation_id": "../x"})
        assert socket.receive_json() == {
            "event": "error",
            "data": {"code": "invalid_session_id"},
        }
        socket.send_json({"text": "valid", "session_id": "A"})
        assert _reply(socket)[0] == "ok"
    assert calls == ["valid"]


def test_a_late_chunk_from_one_reply_does_not_reach_the_next(connect) -> None:
    async def process(stream_callback: Any, input_data: dict, **_kw: Any) -> dict:
        if input_data["text"] == "first":

            async def late() -> None:
                await asyncio.sleep(0.2)
                await stream_callback("STALE", "assistant")

            process.late = asyncio.get_running_loop().create_task(late())
            await stream_callback("one", "assistant")
            return {"assistant_response": "one"}
        await asyncio.sleep(0.5)
        await stream_callback("fresh", "assistant")
        return {"assistant_response": "fresh"}

    with connect(process) as socket:
        socket.send_json({"text": "first", "session_id": "A"})
        assert _reply(socket)[0] == "one"
        socket.send_json({"text": "second", "session_id": "A"})
        second, _tools = _reply(socket)

    assert second == "fresh"


def test_provider_failure_is_terminal_and_the_next_reply_is_clean(
    connect: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed stream cannot be committed or leak errors into the next reply."""
    bus = _EventBus()
    monkeypatch.setattr(_Core, "event_bus", bus, raising=False)
    finalized = []
    monkeypatch.setattr(
        _Core,
        "finalize_streaming_message",
        lambda _self, **kwargs: finalized.append(kwargs),
    )

    async def process(stream_callback: Any, input_data: dict, **_kw: Any) -> dict:
        if input_data["text"] == "next":
            await stream_callback("fresh", "assistant")
            return {"assistant_response": "fresh"}
        for session, request in (
            ("other", "request"),
            ("A", "other"),
            ("A", "request"),
        ):
            await bus.emit(
                "opencode_event",
                {
                    "type": "provider.retry",
                    "properties": {
                        "sessionID": session,
                        "requestID": request,
                        "category": "network",
                        "attempt": 2,
                        "max_attempts": 2,
                        "retry_after_seconds": 1.25,
                        "provider_data": "private",
                    },
                },
            )
        return {
            "assistant_response": "private",
            "status": "provider_recoverable_error",
            "error": {
                "message": "private",
                "category": "network",
                "diagnostic_id": "llm_12345678",
                "provider_data": {"raw": "private"},
            },
        }

    with connect(process) as socket:
        socket.send_json({"text": "first", "session_id": "A"})
        assert socket.receive_json()["event"] == "start"
        notice = socket.receive_json()
        assert notice["event"] == "provider.retry"
        assert notice["data"]["attempt"] == 2
        assert notice["data"]["retry_after_seconds"] == 1.25
        failure = socket.receive_json()
        assert failure["event"] == "error"
        assert failure["data"]["code"] == "provider_recoverable_error"
        assert failure["data"]["error"]["diagnostic_id"] == "llm_12345678"
        assert failure["data"]["response"] == ""
        assert failure["data"]["recoverable"] is True
        assert "private" not in repr((notice, failure))
        assert not finalized
        socket.send_json({"text": "next", "session_id": "A"})
        assert socket.receive_json()["event"] == "start"
        assert _reply(socket)[0] == "fresh"
    # The engine closed its own turn before returning to this socket.
    assert not finalized
    assert not bus._handlers.get("opencode_event")


_DISCONNECT = object()


class _ServerSocket:
    """A socket as uvicorn presents it: a disconnect is seen only on receive."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.headers = Headers()
        self.scope: dict[str, Any] = {}
        self.state = SimpleNamespace()
        self.client_state = SimpleNamespace(name="CONNECTED")
        self.url = SimpleNamespace(path="/api/v1/chat/stream")

    async def accept(self) -> None:
        return None

    async def receive_json(self) -> Any:
        item = await self.inbox.get()
        if item is _DISCONNECT:
            self.client_state.name = "DISCONNECTED"
            raise WebSocketDisconnect(1001)
        return item

    async def send_json(self, data: dict[str, Any]) -> None:
        if self.client_state.name != "CONNECTED":
            raise RuntimeError("socket closed")
        self.sent.append(data)


@pytest.mark.asyncio
async def test_a_client_that_leaves_mid_reply_stops_the_work(connect) -> None:
    del connect  # applies the route stubs
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def process(**_kwargs: Any) -> dict:
        try:
            started.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {"assistant_response": "finished anyway"}

    socket = _ServerSocket()
    handler = asyncio.create_task(routes.stream_chat(socket, core=_Core(process)))
    await socket.inbox.put({"text": "long", "session_id": "A"})
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert any(message["event"] == "start" for message in socket.sent)
        await socket.inbox.put(_DISCONNECT)
        await asyncio.wait_for(cancelled.wait(), 2)
    finally:
        handler.cancel()
        await asyncio.gather(handler, return_exceptions=True)


def test_tool_events_from_other_sessions_are_not_forwarded(connect) -> None:
    async def process(stream_callback: Any, **_kwargs: Any) -> dict:
        bus = EventBus.get_sync()
        await bus.emit("tool", {"session_id": "B", "name": "theirs"})
        await bus.emit("tool", {"session_id": "A", "name": "mine"})
        await stream_callback("done", "assistant")
        return {"assistant_response": "done"}

    with connect(process) as socket:
        socket.send_json({"text": "go", "session_id": "A"})
        _text, tools = _reply(socket)

    assert [tool["name"] for tool in tools] == ["mine"]


def test_a_message_sent_mid_reply_is_answered_next(connect) -> None:
    async def process(stream_callback: Any, input_data: dict, **_kw: Any) -> dict:
        if input_data["text"] == "first":
            await asyncio.sleep(0.3)
        await stream_callback(f"re:{input_data['text']}", "assistant")
        return {"assistant_response": input_data["text"]}

    with connect(process) as socket:
        socket.send_json({"text": "first", "session_id": "A"})
        socket.send_json({"text": "second", "session_id": "A"})
        replies = [_reply(socket)[0], _reply(socket)[0]]

    assert replies == ["re:first", "re:second"]


def test_exhausted_chat_socket_cannot_dispatch_another_turn(
    connect: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from penguin.web.services import quota_store

    for key in tuple(os.environ):
        if key.startswith(
            ("PENGUIN_WEB_REDIS_", "PENGUIN_WEB_RATE_", "PENGUIN_WEB_QUOTA_")
        ):
            monkeypatch.delenv(key)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("PENGUIN_WEB_RATE_ROUTE_PER_MINUTE", "1")
    monkeypatch.setattr(quota_store, "time", SimpleNamespace(time=lambda: 125))
    calls = []

    async def process(stream_callback: Any, input_data: dict, **kwargs: Any) -> dict:
        calls.append(input_data["text"])
        await stream_callback("ok", "assistant")
        return {"assistant_response": "ok"}

    with connect(process) as socket:
        socket.send_json({"text": "first", "session_id": "A"})
        socket.send_json({"text": "excess", "session_id": "B"})
        assert _reply(socket)[0] == "ok"
        error = socket.receive_json()
        assert error["event"] == "error"
        assert error["data"]["code"] == "RATE_LIMITED"
        assert error["data"]["retry_after"] == 55
        assert socket.receive()["code"] == 1013
    assert calls == ["first"]
