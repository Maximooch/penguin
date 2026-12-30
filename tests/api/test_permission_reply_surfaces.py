"""Permission events reach clients whichever surface raises or answers them."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from penguin.security.approval import ApprovalStatus, get_approval_manager
from penguin.web import routes


@pytest.fixture
def approvals(monkeypatch: pytest.MonkeyPatch):
    manager = get_approval_manager()
    manager.reset()
    # Listeners registered by earlier tests would deliver each event twice.
    manager._on_request_created.clear()
    manager._on_request_resolved.clear()
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        routes,
        "_schedule_opencode_event",
        lambda event_type, payload: events.append((event_type, payload)),
    )
    yield manager, events
    manager.reset()
    manager._on_request_created.clear()
    manager._on_request_resolved.clear()


def _request(manager):
    return manager.create_request(
        tool_name="write_file",
        operation="filesystem.write",
        resource="notes.txt",
        reason="test",
        session_id="s1",
    )


def test_permission_events_register_once_without_a_worker_event_loop(approvals) -> None:
    manager, events = approvals
    routes._setup_approval_websocket_callbacks()
    routes._setup_approval_websocket_callbacks()

    with ThreadPoolExecutor(max_workers=1) as worker:
        prompt = worker.submit(_request, manager).result(timeout=2)
        worker.submit(manager.deny, prompt.id).result(timeout=2)

    assert [event_type for event_type, _ in events] == [
        "permission.asked",
        "permission.replied",
    ]


@pytest.mark.asyncio
async def test_approvals_endpoints_emit_permission_replied(approvals) -> None:
    manager, events = approvals
    request = _request(manager)

    await routes.deny_request(request.id)

    assert "permission.replied" in [event_type for event_type, _ in events]


@pytest.mark.asyncio
async def test_reject_message_is_visible_to_resolution_listeners(approvals) -> None:
    manager, _events = approvals
    request = _request(manager)
    seen: list[Any] = []
    manager.on_request_resolved(lambda item: seen.append(item.context.get("message")))

    await routes.reply_permission_request(
        request.id,
        routes.PermissionReplyAction(reply="reject", message="not this file"),
    )

    assert manager.get_request(request.id).status == ApprovalStatus.DENIED
    assert seen == ["not this file"]
