"""Named-session admission across HTTP, durable receipts and native activation."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.encoders import jsonable_encoder

from penguin.system.session_manager import SessionManager
from penguin.system.state import Message, MessageCategory, Session
from penguin.web import routes
from penguin.web.services.chat_requests import get_chat_request_store

if TYPE_CHECKING:
    from types import SimpleNamespace

_CHAT = "/api/v1/chat/message"
_LOOKUP = "/api/v1/link/chat-request"
_BODY = {
    "text": "resume",
    "session_id": "named",
    "client_message_id": "m",
    "durable_request": True,
    "link_execution": {
        "workspace_id": "w",
        "user_id": "u",
        "run_id": "r",
        "requested_model_id": "test",
        "execution_source": "link_gateway",
        "provider_state_owner": "link_managed",
        "settlement_mode": "debit_link_credits",
    },
}
_QUERY = {"session_id": "named", "client_message_id": "m"}


@pytest.fixture
def chat(
    link_runtime: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """Record calls after admission without contacting a provider."""
    calls = []

    async def process(request: routes.MessageRequest, *_: Any) -> dict[str, Any]:
        calls.append(request.require_existing_session)
        return {"response": "ok"}

    monkeypatch.setattr(routes, "_process_chat_message", process)
    link_runtime.calls = calls
    return link_runtime


def test_missing_returns_404_without_acceptance_then_same_identity_can_resume(
    chat: Any,
) -> None:
    for durable in (True, False):
        response = chat.client.post(
            _CHAT, headers=chat.link, json={**_BODY, "durable_request": durable}
        )
        assert response.status_code == 404
        assert response.json() == {"code": "session_not_found"}
    receipt = chat.client.get(_LOOKUP, headers=chat.link, params=_QUERY)
    assert receipt.json() == {"state": "absent"}
    assert not chat.calls
    assert not chat.store.sessions and not chat.store.session_index

    assert chat.store.save_session(Session(id="named"))
    assert chat.client.post(_CHAT, headers=chat.link, json=_BODY).json() == {
        "response": "ok"
    }
    assert chat.store.delete_session("named")
    assert chat.client.post(_CHAT, headers=chat.link, json=_BODY).json() == {
        "response": "ok"
    }
    assert chat.calls == [True]


def test_creation_is_explicit_for_link_and_default_for_local(chat: Any) -> None:
    first = {**_BODY, "require_existing_session": False}
    assert chat.client.post(_CHAT, headers=chat.link, json=first).status_code == 200
    local = {"conversation_id": "other", "text": "hi"}
    assert chat.client.post(_CHAT, headers=chat.ordinary, json=local).status_code == 200
    assert chat.calls == [False, False]
    response = chat.client.post(
        _CHAT, headers=chat.ordinary, json={**local, "require_existing_session": True}
    )
    assert response.status_code == 404
    assert response.json() == {"code": "session_not_found"}
    assert (
        chat.client.post(
            _CHAT,
            headers=chat.ordinary,
            json={"text": "hi", "require_existing_session": True},
        ).status_code
        == 422
    )
    assert chat.calls == [False, False]


def test_missing_history_is_distinct_from_an_empty_session(chat: Any) -> None:
    active = chat.store.create_session()
    for path in (
        "/api/v1/conversations/named",
        "/api/v1/conversations/named/history",
        "/api/v1/session/named/message",
        "/session/named/message",
    ):
        reply = chat.client.get(path, headers=chat.ordinary)
        assert reply.status_code == 404
        assert reply.json() == {"code": "session_not_found"}
        assert chat.store.current_session is active

    session = Session(id="named")
    assert chat.store.save_session(session)
    path = "/api/v1/conversations/named/history"
    assert chat.client.get(path, headers=chat.ordinary).json() == {
        "conversation_id": "named",
        "messages": [],
    }
    session.add_message(Message("user", "hello", MessageCategory.DIALOG, agent_id="a"))
    assert chat.store.save_session(session)
    assert (
        chat.client.get(path, headers=chat.ordinary).json()["messages"][0]["content"]
        == "hello"
    )
    assert (
        chat.client.get(path + "?agent_id=b", headers=chat.ordinary).json()["messages"]
        == []
    )
    assert chat.store.current_session is active
    assert "named" not in chat.store.sessions


def test_backup_and_cache_behavior_when_disk_is_lost(chat: Any) -> None:
    path = chat.store.base_path / "named.json"
    backup = path.with_suffix(".json.bak")
    backup.write_text(Session(id="named").to_json(), encoding="utf-8")
    assert chat.client.post(_CHAT, headers=chat.link, json=_BODY).status_code == 200
    assert not path.exists()  # Admission did not activate or repair the session.
    assert chat.store.load_session("named", require_existing_session=True).id == "named"
    assert path.is_file()
    path.unlink()
    backup.unlink()
    assert chat.store.load_session("named", require_existing_session=True) is None
    assert (
        chat.client.get("/session/named/message", headers=chat.ordinary).status_code
        == 404
    )
    assert (
        chat.client.post(
            _CHAT, headers=chat.link, json={**_BODY, "client_message_id": "next"}
        ).status_code
        == 404
    )
    assert chat.calls == [True]


def test_missing_in_target_agent_store_does_not_fall_back_to_another(chat: Any) -> None:
    child = SessionManager(str(chat.store.base_path / "agent"), auto_save_interval=0)
    chat.core.conversation_manager.agent_session_managers["agent"] = child
    assert chat.store.save_session(Session(id="named"))
    body = {**_BODY, "agent_id": "agent"}
    assert chat.client.post(_CHAT, headers=chat.link, json=body).status_code == 404
    assert child.save_session(Session(id="named"))
    assert chat.client.post(_CHAT, headers=chat.link, json=body).status_code == 200
    assert chat.calls == [True]


def test_corrupt_file_never_activates_a_recovery_session(chat: Any) -> None:
    path = chat.store.base_path / "named.json"
    path.write_text("{", encoding="utf-8")
    reply = chat.client.post(_CHAT, headers=chat.link, json=_BODY)
    assert reply.status_code == 409
    assert reply.json() == {"code": "session_corrupt"}
    assert not chat.store.sessions
    assert not chat.store.session_index
    assert chat.client.get(_LOOKUP, headers=chat.link, params=_QUERY).json() == {
        "state": "absent"
    }
    assert not chat.calls


@pytest.mark.parametrize(
    "bad_id", ["../escape", "C:drive", "A\\B", "session_index", "nul", ""]
)
def test_invalid_aliases_rejected_before_chat(chat: Any, bad_id: str) -> None:
    for key in ("session_id", "conversation_id"):
        reply = chat.client.post(_CHAT, headers=chat.link, json={**_BODY, key: bad_id})
        assert reply.status_code == 422
        assert reply.json() == {"code": "invalid_session_id"}
    assert not chat.calls
    assert not (chat.workspace / "chat-requests.sqlite3").exists()


def test_runtime_change_never_authorizes_new_work_without_receipt(chat: Any) -> None:
    capabilities = chat.client.get(
        "/api/v1/link/capabilities", headers=chat.link
    ).json()
    instance = capabilities["runtime_instance_id"]
    assert (
        instance
        and capabilities["durable_chat_requests"]["supports_runtime_instance_guard"]
    )
    stale = {"runtime_instance_id": "previous-boot"}
    for reply in (
        chat.client.get(_LOOKUP, headers=chat.link, params={**_QUERY, **stale}),
        chat.client.post(_CHAT, headers=chat.link, json={**_BODY, **stale}),
    ):
        assert reply.status_code == 409
        assert reply.json() == {
            "code": "runtime_instance_changed",
            "outcome_unknown": True,
        }
    assert not chat.calls
    assert chat.store.save_session(Session(id="named"))
    start = {**_BODY, "runtime_instance_id": instance}
    assert chat.client.post(_CHAT, headers=chat.link, json=start).status_code == 200
    result = chat.client.get(_LOOKUP, headers=chat.link, params={**_QUERY, **stale})
    assert result.json()["state"] == "completed"
    assert (
        chat.client.post(_CHAT, headers=chat.link, json={**_BODY, **stale}).status_code
        == 200
    )
    assert chat.calls == [True]


def test_legacy_receipt_hash_survives_new_optional_fields(chat: Any) -> None:
    store = get_chat_request_store(chat.core)
    old = jsonable_encoder(routes.MessageRequest(**_BODY))
    del old["require_existing_session"], old["runtime_instance_id"]
    assert store.accept("named", "m", old)
    store.complete("named", "m", {"response": "already ran"})
    result = chat.client.post(_CHAT, headers=chat.link, json=_BODY)
    assert result.json() == {"response": "already ran"}
    assert not chat.calls
