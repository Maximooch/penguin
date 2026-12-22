"""Unit tests for the Link mid-turn steering route and capabilities contract."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import penguin.llm.openai_socket as openai_socket
import penguin.web.routes as web_routes
from penguin.web.middleware.auth import LINK_SERVICE_HTTP_SCOPE


def test_link_service_scope_includes_steer_route() -> None:
    assert ("POST", "/api/v1/link/chat-request/steer") in LINK_SERVICE_HTTP_SCOPE


def test_persistent_variant_is_supported_on_chat_route() -> None:
    assert "persistent" in web_routes._REASONING_EFFORT_VARIANTS


@pytest.mark.asyncio
async def test_steer_route_rejects_empty_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        web_routes,
        "authenticate_link_service_request",
        lambda _req: {"method": "link_api_key"},
    )
    fake_req = SimpleNamespace()
    fake_core = SimpleNamespace(engine=SimpleNamespace())

    with pytest.raises(HTTPException) as exc_info:
        await web_routes.steer_link_chat_request(
            web_routes.LinkSteerRequest(session_id="sess-1", text="   "),
            fake_req,  # type: ignore[arg-type]
            fake_core,  # type: ignore[arg-type]
        )

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_steer_route_prefers_live_websocket_when_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        web_routes,
        "authenticate_link_service_request",
        lambda _req: {"method": "link_api_key"},
    )
    captured: list[tuple[str, str]] = []

    def fake_steer_active(key: str, text: str) -> bool:
        captured.append((key, text))
        return True

    monkeypatch.setattr(openai_socket, "steer_active", fake_steer_active)

    enqueued: list[object] = []
    fake_engine = SimpleNamespace(
        agent_mailbox=SimpleNamespace(enqueue=lambda *args: enqueued.append(args))
    )
    fake_core = SimpleNamespace(engine=fake_engine)
    fake_req = SimpleNamespace()

    result = await web_routes.steer_link_chat_request(
        web_routes.LinkSteerRequest(
            session_id="sess-ws",
            text="switch to unit tests",
            agent_id="default",
            request_id="req-1",
        ),
        fake_req,  # type: ignore[arg-type]
        fake_core,  # type: ignore[arg-type]
    )

    assert result == {
        "steered": True,
        "mode": "websocket",
        "session_id": "sess-ws",
        "agent_id": "default",
    }
    assert captured == [(f"{id(fake_engine)}:default:sess-ws", "switch to unit tests")]
    assert enqueued == []


@pytest.mark.asyncio
async def test_steer_route_falls_back_to_mailbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        web_routes,
        "authenticate_link_service_request",
        lambda _req: {"method": "link_api_key"},
    )
    monkeypatch.setattr(openai_socket, "steer_active", lambda _key, _text: False)

    enqueued: list[tuple[str, str, object]] = []
    fake_engine = SimpleNamespace(
        agent_mailbox=SimpleNamespace(
            enqueue=lambda agent_id, session_id, msg: enqueued.append(
                (agent_id, session_id, msg)
            )
        )
    )
    fake_core = SimpleNamespace(engine=fake_engine)
    fake_req = SimpleNamespace()

    result = await web_routes.steer_link_chat_request(
        web_routes.LinkSteerRequest(
            session_id="sess-mb",
            text="check edge cases",
            agent_id="planner",
            request_id="req-2",
        ),
        fake_req,  # type: ignore[arg-type]
        fake_core,  # type: ignore[arg-type]
    )

    assert result == {
        "steered": True,
        "mode": "mailbox",
        "session_id": "sess-mb",
        "agent_id": "planner",
    }
    assert len(enqueued) == 1
    agent_id, session_id, msg = enqueued[0]
    assert agent_id == "planner"
    assert session_id == "sess-mb"
    assert getattr(msg, "content", None) == "check edge cases"
    assert msg.message_id == "req-2"
    assert msg.metadata["request_id"] == "req-2"


@pytest.mark.asyncio
async def test_link_steer_reaches_the_next_step_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_engine_task_finish_contract import _PersistingLengthEngine

    monkeypatch.setattr(web_routes, "authenticate_link_service_request", lambda _: {})
    engine = _PersistingLengthEngine([
        {"assistant_response": "working", "action_results": []},
        {"assistant_response": "ready", "action_results": []},
    ])
    cm = engine.test_conversation_manager
    body = web_routes.LinkSteerRequest(
        session_id=cm.conversation.session.id,
        agent_id="default",
        request_id="test-steer",
        text="Check keyboard shortcuts too",
    )
    scripted_step = engine._llm_step

    async def step(**kwargs):
        # The scripted model replaces _llm_step, including its mailbox drain.
        engine.agent_mailbox.deliver("default", cm)
        result = await scripted_step(**kwargs)
        if engine.provider_calls == 1:
            for _ in range(2):  # same request replayed before the next step
                receipt = await web_routes.steer_link_chat_request(
                    body, SimpleNamespace(), SimpleNamespace(engine=engine)
                )
                assert receipt["mode"] == "mailbox"
        return result

    engine._llm_step = step
    await engine.run_response("Review", streaming=False)
    assert [
        [message["content"] for message in batch].count(body.text)
        for batch in engine.request_messages
    ] == [0, 1]
    assert engine.agent_mailbox.status("default")["queued_messages"] == 0


@pytest.mark.asyncio
async def test_steer_route_returns_unavailable_without_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        web_routes,
        "authenticate_link_service_request",
        lambda _req: {"method": "link_api_key"},
    )
    result = await web_routes.steer_link_chat_request(
        web_routes.LinkSteerRequest(session_id="sess-none", text="hello"),
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(engine=None),  # type: ignore[arg-type]
    )

    assert result == {
        "steered": False,
        "mode": "unavailable",
        "session_id": "sess-none",
        "agent_id": "default",
    }


@pytest.mark.asyncio
async def test_link_capabilities_advertises_steering_and_persistent_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        web_routes,
        "authenticate_link_service_request",
        lambda _req: {"method": "link_api_key"},
    )

    async def fake_resolve_caps() -> dict[str, object]:
        return {"protocol_version": 1, "agent_runtime": "penguin", "subscriptions": []}

    monkeypatch.setattr(
        web_routes, "resolve_external_subscription_capabilities", fake_resolve_caps
    )

    caps = await web_routes.api_link_capabilities(SimpleNamespace())  # type: ignore[arg-type]

    assert caps["steering"] == {
        "request_bound": True,
        "version": 1,
        "endpoint": "/api/v1/link/chat-request/steer",
    }
    assert caps["persistent_reasoning"] == {
        "version": 1,
        "supports_deadline_renewal": True,
    }
    assert caps["durable_chat_requests"]["steer"] == "/api/v1/link/chat-request/steer"


@pytest.mark.asyncio
async def test_fenced_steer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A delayed or repeated Link steer cannot enter a subsequent turn."""
    from penguin.multi.mailbox import AgentMailbox
    from penguin.system.execution_context import (
        ExecutionContext,
        execution_context_scope,
    )

    monkeypatch.setattr(web_routes, "authenticate_link_service_request", lambda _: None)
    mailbox = AgentMailbox()
    core = SimpleNamespace(engine=SimpleNamespace(agent_mailbox=mailbox))
    session = SimpleNamespace(id="thread", messages=[])
    added = []
    manager = SimpleNamespace(
        conversation=SimpleNamespace(
            session=session, add_message=lambda **kw: added.append(kw["content"])
        ),
        save=lambda: True,
    )
    body = web_routes.LinkSteerRequest(
        session_id="thread",
        client_message_id="first",
        request_id="same",
        text="only once",
    )

    async def send():
        return await web_routes.steer_link_chat_request(body, SimpleNamespace(), core)

    mailbox.begin_turn("default", "thread", "first", "context-1")
    for _ in range(2):
        assert (await send())["steered"]
    with execution_context_scope(ExecutionContext(request_id="context-2")):
        mailbox.deliver("default", manager)
        assert added == []
    with execution_context_scope(ExecutionContext(request_id="context-1")):
        mailbox.deliver("default", manager)
        assert added == ["only once"]
    body.request_id = "last-step"
    assert (await send())["steered"]
    mailbox.end_turn("default", "thread", "context-1")
    mailbox.begin_turn("default", "thread", "second", "context-2")
    assert not (await send())["steered"]
    with execution_context_scope(ExecutionContext(request_id="context-2")):
        mailbox.deliver("default", manager)
        assert not mailbox.has_pending("default", "thread")
        assert added == ["only once"]
