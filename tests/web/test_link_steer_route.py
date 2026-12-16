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
    assert getattr(msg, "request_id", None) == "req-2"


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
        "version": 1,
        "endpoint": "/api/v1/link/chat-request/steer",
    }
    assert caps["persistent_reasoning"] == {
        "version": 1,
        "supports_deadline_renewal": True,
    }
    assert caps["durable_chat_requests"]["steer"] == "/api/v1/link/chat-request/steer"
