"""Operator questions are private to the principal who owns the pending turn."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.core_runtime.isolation import RuntimeServices
from penguin.security.approval_owner import approval_owner_scope
from penguin.security.question import QuestionStatus, get_question_manager
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.utils.parser import ActionExecutor
from penguin.web import routes
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware
from penguin.web.services.event_stream import stream_events
from penguin.web.sse_events import events_sse
from tests.api.test_sse_and_status_scoping import _parse_sse
from tests.api.test_sse_lag_recovery import _core
from tests.web.test_events_ws_disconnect import _Bus, _Collector

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from penguin.security.question import QuestionRequest


@pytest.fixture(autouse=True)
def runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Keep callback registrations and waiting requests local to the test."""
    events: list[str] = []
    monkeypatch.setattr(
        routes, "_schedule_opencode_event", lambda kind, _: events.append(kind)
    )
    with RuntimeServices().activate():
        routes._setup_question_event_callbacks()
        routes._setup_question_event_callbacks()
        yield events


def _ask() -> QuestionRequest:
    return get_question_manager().create_request(
        session_id="shared", questions=[{"question": "private prompt"}]
    )


@pytest.mark.parametrize("prefix", ["", "/api/v1"])
def test_sessions_alone_never_authorize_question_lookup_or_reply(
    monkeypatch: pytest.MonkeyPatch, runtime: list[str], prefix: str
) -> None:
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", "same-prefix-A,same-prefix-B")
    monkeypatch.setenv("PENGUIN_JWT_SECRET", "z" * 48)
    first = {"X-API-Key": "same-prefix-A"}
    other = {"X-API-Key": "same-prefix-B"}
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, config=AuthConfig())
    app.include_router(routes.router)

    @app.post("/ask")
    async def ask() -> str:
        return (await asyncio.to_thread(_ask)).id

    with TestClient(app, base_url="https://testserver") as client:
        question = client.post("/ask", headers=first).json()
        path = prefix + "/question"
        pending = client.get(path, headers=first).json()
        assert pending == [
            {
                "id": question,
                "sessionID": "shared",
                "questions": [{"question": "private prompt"}],
            }
        ]
        assert client.get(f"{path}?sessionID=shared", headers=other).json() == []
        reply = f"{path}/{question}/reply"
        reject = f"{path}/{question}/reject"
        answers = {"answers": [["choice"]]}
        assert client.post(reply, headers=other, json=answers).status_code == 404
        assert client.post(reject, headers=other).status_code == 404
        assert client.post(reply, headers=first, json=answers).json() is True
        assert client.post(reject, headers=other).status_code == 404
        assert client.post(reply, headers=first, json=answers).json() is True
        assert client.get(path, headers=first).json() == []
    assert runtime == ["question.asked", "question.replied"]


@pytest.mark.asyncio
async def test_pending_waiters_and_resolved_answers_require_the_same_owner() -> None:
    manager = get_question_manager()
    with approval_owner_scope("owner"):
        request = _ask()
        waiter = asyncio.create_task(manager.wait_for_resolution(request.id))
    await asyncio.sleep(0)
    for foreign in ("different", None):
        with approval_owner_scope(foreign):
            assert manager.get_request(request.id) is None
            assert not manager.list_pending()
            assert manager.reply(request.id, [["forged"]]) is None
            assert manager.reject(request.id) is None
            assert (
                await asyncio.wait_for(manager.wait_for_resolution(request.id), 1)
                is None
            )
    assert not waiter.done()
    with approval_owner_scope("owner"):
        assert manager.reply(request.id, [["private answer"]]) is request
        assert await asyncio.wait_for(waiter, 1) is request
        assert await manager.wait_for_resolution(request.id) is request
        assert request.answers == [["private answer"]]
    assert manager.get_request(request.id) is None
    assert await manager.wait_for_resolution(request.id) is None


@pytest.mark.asyncio
async def test_cancelling_a_question_rejects_only_the_waiting_turn() -> None:
    manager = get_question_manager()
    other = _ask()
    executor = ActionExecutor(
        tool_manager=SimpleNamespace(), task_manager=SimpleNamespace()
    )
    with (
        approval_owner_scope("operator"),
        execution_context_scope(ExecutionContext(session_id="shared")),
    ):
        request = {
            "question": "What next?",
            "header": "Step",
            "options": [{"label": "Start", "description": "Start now"}],
        }
        task = asyncio.create_task(executor._question(json.dumps(request)))
        await asyncio.sleep(0)
        (pending,) = manager.list_pending("shared")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pending.status is QuestionStatus.REJECTED
        assert manager.reply(pending.id, [["late"]]) is None
        assert manager.list_pending("shared") == []
    assert manager.list_pending("shared") == [other]


@pytest.mark.asyncio
async def test_sse_live_and_replayed_questions_require_a_matching_audience(
    tmp_path: Path,
) -> None:
    core = _core(tmp_path)

    async def stream(cursor: str | None = None) -> Any:
        with approval_owner_scope("reader"):
            response = await events_sse(
                session_id="shared",
                conversation_id=None,
                agent_id=None,
                directory=None,
                last_event_id=cursor,
            )
        iterator = response.body_iterator
        assert (await read(iterator))["type"] == "server.connected"
        return iterator

    async def read(iterator: Any) -> dict[str, Any]:
        return _parse_sse(await asyncio.wait_for(anext(iterator), 2))

    async def emit(event: str, **fields: Any) -> None:
        await core.event_bus.emit(
            "opencode_event",
            {"type": event, "properties": {"sessionID": "shared", **fields}},
        )

    live = await stream()
    await emit("session.idle")
    cursor = (await read(live))["id"]
    for owner in ("other", None, "reader"):
        with approval_owner_scope(owner):
            request = _ask()
            await emit("question.asked", **request.to_dict())
            get_question_manager().reply(request.id, [["secret"]])
            await emit("question.replied", requestID=request.id, answers=[["secret"]])
            rejected = _ask()
            get_question_manager().reject(rejected.id)
            await emit("question.rejected", requestID=rejected.id)
    await emit("session.idle")
    try:
        assert (await read(live))["properties"]["id"] == request.id
        assert (await read(live))["properties"]["requestID"] == request.id
        assert (await read(live))["properties"]["requestID"] == rejected.id
        assert (await read(live))["type"] == "session.idle"
    finally:
        await live.aclose()

    replay = await stream(cursor)
    try:
        # The owner can re-fetch their own redacted question after reconnect.
        assert (await read(replay))["type"] == "server.replay_gap"
        assert (await read(replay))["properties"]["requestID"] == rejected.id
        assert (await read(replay))["type"] == "session.idle"
    finally:
        await replay.aclose()
    stored = str(core._runtime_event_ledger_v1.newest(limit=20))
    assert "private prompt" not in stored and "secret" not in stored
    get_question_manager().reset()
    after_loss = await stream(cursor)
    try:
        assert (await read(after_loss))["type"] == "session.idle"
    finally:
        await after_loss.aclose()


@pytest.mark.asyncio
async def test_socket_cannot_bypass_operator_prompt_filters() -> None:
    socket, messages, ui = _Collector(), _Bus(), _Bus()
    handler = asyncio.create_task(stream_events(socket, None, "first", messages, ui))
    await asyncio.sleep(0)
    send = dict(ui.handlers)["message"]
    try:
        await send("message", {"content": "unscoped local event"})
        with approval_owner_scope("first"):
            await send("message", {"type": "question.replied", "answers": [["x"]]})
            await send("message", {"message_type": "permission.asked", "id": "y"})
            await send("message", {"content": "visible"})
        assert (await asyncio.wait_for(socket.sent.get(), 1))["data"][
            "content"
        ] == "visible"
    finally:
        socket.inbox.put_nowait({"type": "websocket.disconnect"})
        await asyncio.wait_for(handler, 1)
