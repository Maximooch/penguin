"""Keep read-only agent routes scoped to the agent they inspect."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.web import agent_routes
from penguin.web.services import agents


def _client(core: SimpleNamespace) -> TestClient:
    app = FastAPI()
    app.state.core = core
    app.include_router(agent_routes.router)
    return TestClient(app)


def test_history_and_sessions_use_existing_agent_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = SimpleNamespace(id="worker-transcript")
    entries = {
        "worker": SimpleNamespace(session=selected),
        "pending": SimpleNamespace(session=SimpleNamespace(id="new")),
    }

    def lookup(agent_id: str, *, create_if_missing: bool) -> SimpleNamespace:
        assert create_if_missing is False
        return entries[agent_id]

    store = SimpleNamespace(list_sessions=Mock(return_value=[{"id": selected.id}]))
    manager = SimpleNamespace(
        agent_sessions=entries,
        get_agent_conversation=Mock(side_effect=lookup),
        history_for_session=Mock(return_value=[{"content": "worker"}]),
        agent_session_managers={"worker": store},
    )
    core = SimpleNamespace(
        conversation_manager=manager,
        get_conversation_history=Mock(side_effect=AssertionError("shared transcript")),
    )
    monkeypatch.setattr(agents, "pending_agents", lambda _: {"pending"})

    with _client(core) as client:
        base = "/api/v1/agents"
        assert client.get(f"{base}?simple=true").json() == {
            "agents": [{"agent_id": "worker", "conversation_id": selected.id}]
        }
        for path in ("history", "sessions"):
            assert client.get(f"{base}/pending/{path}").status_code == 404
            assert client.get(f"{base}/bad.agent/{path}").status_code == 400
        manager.get_agent_conversation.assert_not_called()
        assert client.get(f"{base}/unknown/history").status_code == 404
        assert client.get(f"{base}/unknown/sessions").status_code == 404
        history = client.get(f"{base}/worker/history?include_system=false&limit=1")
        assert history.json() == [{"content": "worker"}]
        assert client.get(f"{base}/worker/sessions").json() == [{"id": selected.id}]
    manager.history_for_session.assert_called_once_with(
        selected, include_system=False, limit=1
    )
    store.list_sessions.assert_called_once_with(limit=1000, offset=0)
    core.get_conversation_history.assert_not_called()


def test_messages_preserve_explicit_channel_and_human_aliases() -> None:
    human, agent = AsyncMock(return_value=True), AsyncMock(return_value=False)
    core = SimpleNamespace(send_to_human=human, send_to_agent=agent)
    options = {"message_type": "status", "channel": "private", "metadata": {"key": 7}}
    with _client(core) as client:
        for target in ("human", "User", "worker", "bad.agent", " "):
            result = client.post(
                "/api/v1/messages",
                json={"recipient": target, "content": "ready", **options},
            )
            if target in {"bad.agent", " "}:
                assert result.status_code == 400
            else:
                assert result.json() == {"sent": target != "worker"}
    assert human.await_count == 2
    human.assert_awaited_with("ready", **options)
    agent.assert_awaited_once_with("worker", "ready", **options)
