"""Read-only Link child events require exact accepted execution authority."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from penguin.multi.executor import AgentTask
from penguin.multi.outcomes import AgentState
from penguin.multi.records import AgentRuntimeSpec, AgentTaskRecord
from penguin.multi.store import store_for
from penguin.system.state import Session
from penguin.web import routes
from penguin.web.services import child_events, session_admission
from penguin.web.services.chat_requests import get_chat_request_store

_CHAT = "/api/v1/chat/message"
_FEED = "/api/v1/link/child-events"
_BODY = {
    "text": "private assignment",
    "session_id": "main",
    "client_message_id": "m1",
    "durable_request": True,
    "link_execution": {
        "workspace_id": "private-workspace",
        "user_id": "private-user",
        "workos_organization_id": "private-org",
        "run_id": "private-run",
        "requested_model_id": "test",
        "execution_source": "link_gateway",
        "provider_state_owner": "link_managed",
        "settlement_mode": "debit_link_credits",
    },
}


@pytest.fixture
def runtime(link_runtime: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Let the real admission context and task transitions bind event identity."""
    core = link_runtime.core
    assert link_runtime.store.save_session(Session(id="main"))
    assert link_runtime.store.save_session(Session(id="second"))
    monkeypatch.setattr(
        routes, "resolve_link_inference_runtime", lambda *_: (None, None)
    )

    async def process(**_: Any) -> dict[str, Any]:
        store = store_for(core)
        agent = "worker_" + uuid4().hex
        spec = AgentRuntimeSpec(
            runtime_id=uuid4().hex,
            root_session_id="main",
            agent_id=agent,
            display_name="private display name",
            parent_agent_id="default",
            parent_execution_id="default:main",
            session_id="private-child-session",
            request_id=None,
            request_digest="private digest",
            depth=1,
            created_at=time.time(),
            options={},
            model={},
            tool_policy=None,
        )
        task = AgentTask(agent, "private assignment")
        store.add(spec)
        store.start_task(AgentTaskRecord.snapshot(task, spec), task.prompt)
        task.state = AgentState.RUNNING
        store.advance_task(AgentTaskRecord.snapshot(task, spec))
        if hasattr(core, "entered"):
            core.entered.set()
            await core.release.wait()
        task.raw_result = {
            "assistant_response": "private answer",
            "usage": {"total_tokens": 12, "account": "private account"},
            "error": {"message": "private error", "body": "private token"},
        }
        task.state = AgentState.FAILED
        store.advance_task(AgentTaskRecord.snapshot(task, spec), task.raw_result)
        return {"assistant_response": "ok"}

    core.process = AsyncMock(side_effect=process)
    return link_runtime


def _events(response: Any) -> list[dict[str, Any]]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    assert "private" not in response.text
    lines = response.text.splitlines()
    events = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
    assert [line[4:] for line in lines if line.startswith("id: ")] == [
        event["id"] for event in events
    ]
    return events


def test_exact_receipt_reconnects_after_cursor_without_running_or_replaying_tools(
    runtime: Any,
) -> None:
    post = runtime.client.post
    assert post(_CHAT, json=_BODY, headers=runtime.link).status_code == 200
    events = _events(post(_FEED, json=_BODY, headers=runtime.link))
    assert [event["type"] for event in events] == [
        "task.child.announced",
        "task.child.queued",
        "task.child.running",
        "task.child.terminal",
    ]
    assert events[-1]["outcome"]["usage"] == {"total_tokens": 12}
    assert events[-1]["outcome"]["error"]["code"] == "failed"
    for index in (0, 2, 3):
        headers = {**runtime.link, "Last-Event-ID": events[index]["id"]}
        assert _events(post(_FEED, json=_BODY, headers=headers)) == events[index + 1 :]
    assert runtime.core.process.await_count == 1
    caps = runtime.client.get("/api/v1/link/capabilities", headers=runtime.link).json()
    assert caps["child_events"]["endpoint"] == _FEED


def test_forged_identifiers_and_foreign_cursors_cannot_create_or_observe(
    runtime: Any,
) -> None:
    post = runtime.client.post
    assert post(_FEED, json=_BODY, headers=runtime.ordinary).status_code == 403
    assert post(_FEED, json=_BODY, headers=runtime.link).status_code == 404
    receipts = get_chat_request_store(runtime.core)
    assert receipts.lookup("main", "m1")["state"] == "absent"
    runtime.core.process.assert_not_called()
    assert post(_CHAT, json=_BODY, headers=runtime.link).status_code == 200
    descriptor = _BODY["link_execution"]
    for key in ("workspace_id", "user_id", "workos_organization_id", "run_id"):
        other = {**_BODY, "link_execution": {**descriptor, key: "forged"}}
        assert post(_FEED, json=other, headers=runtime.link).status_code == 404
    for key, value in (
        ("session_id", "second"),
        ("client_message_id", "m2"),
        ("text", "different assignment"),
        ("durable_request", False),
    ):
        other = {**_BODY, key: value}
        assert post(_FEED, json=other, headers=runtime.link).status_code == 404
    assert receipts.lookup("main", "m2")["state"] == "absent"
    assert receipts.lookup("second", "m1")["state"] == "absent"
    first = _events(post(_FEED, json=_BODY, headers=runtime.link))
    second = {
        **_BODY,
        "client_message_id": "m2",
        "link_execution": {**descriptor, "run_id": "private-second-run"},
    }
    assert post(_CHAT, json=second, headers=runtime.link).status_code == 200
    fresh = _events(post(_FEED, json=second, headers=runtime.link))
    assert first[0]["provider_execution_id"] != fresh[0]["provider_execution_id"]
    for cursor in ("forged", first[0]["id"]):
        headers = {**runtime.link, "Last-Event-ID": cursor}
        assert post(_FEED, json=second, headers=headers).status_code == 404
    assert runtime.core.process.await_count == 2


@pytest.mark.asyncio
async def test_live_observer_can_leave_and_resume_without_stopping_the_owner(
    runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = runtime.core
    core.entered, core.release = asyncio.Event(), asyncio.Event()
    request = routes.MessageRequest(**_BODY)
    monkeypatch.setattr(child_events, "_POLL_SECONDS", 0.01)

    async def execute(_request: routes.MessageRequest) -> dict[str, Any]:
        return await core.process()

    owner = asyncio.create_task(
        session_admission.admit_chat(
            core, request, link_authenticated=True, execute=execute
        )
    )
    try:
        await asyncio.wait_for(core.entered.wait(), 3)
        response = await child_events.stream_child_events(
            core, request, None, follow=True
        )
        cursor = None
        for phase in ("announced", "queued", "running"):
            row = await asyncio.wait_for(anext(response.body_iterator), 3)
            assert "event: task.child." + phase in row
            cursor = row.splitlines()[0][4:]
        await response.body_iterator.aclose()
        assert not owner.done()
        resumed = await child_events.stream_child_events(
            core, request, cursor, follow=True
        )
        next_event = asyncio.create_task(anext(resumed.body_iterator))
        await asyncio.sleep(0)
        assert not next_event.done()
        core.release.set()
        terminal = await asyncio.wait_for(next_event, 3)
        assert "event: task.child.terminal" in terminal and "private" not in terminal
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(resumed.body_iterator), 3)
    finally:
        core.release.set()
        await asyncio.wait_for(owner, 3)
    core.process.assert_awaited_once()
