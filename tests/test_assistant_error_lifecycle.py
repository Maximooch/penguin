"""Provider errors terminate stream delivery without completing pending tools."""

from __future__ import annotations

from typing import Any

import pytest

from penguin.tui_adapter.part_events import PartEventAdapter


class _Bus:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.fail_message = False

    async def emit(self, name: str, data: dict[str, Any]) -> None:
        assert name == "opencode_event"
        if self.fail_message and data["type"] == "message.updated":
            raise OSError("connection closed")
        self.events.append(data)

    def properties(self, kind: str) -> list[dict[str, Any]]:
        return [item["properties"] for item in self.events if item["type"] == kind]

    @property
    def states(self) -> list[str]:
        return [entry["status"]["type"] for entry in self.properties("session.status")]


@pytest.mark.asyncio
async def test_error_completes_original_message_and_ignores_late_callbacks() -> None:
    bus = _Bus()
    adapter = PartEventAdapter(bus)
    adapter.set_session("session_retry")
    user = await adapter.on_user_message("hello")
    first = await adapter.on_stream_start()
    await adapter.on_stream_chunk(*first, "partial answer")
    error_id = await adapter.on_assistant_error("unavailable")
    assert bus.states == ["busy", "idle"]
    assert not adapter._stream_active
    assert not adapter._active_parts
    original, error = bus.properties("message.updated")[-2:]
    assert original["id"] == first[0] and original["time"]["completed"]
    assert error["id"] == error_id and error["parentID"] == user
    assert error["error"]["data"]["message"] == "unavailable"
    second = await adapter.on_stream_start()
    assert second[0] != first[0]
    before = len(bus.events)
    await adapter.on_stream_chunk(*first, "stale text")
    await adapter.on_stream_chunk(*first, "stale reasoning", "reasoning")
    await adapter.on_stream_end(*first)
    assert len(bus.events) == before
    await adapter.on_stream_chunk(*second, "new reply")
    await adapter.on_stream_end(*second)
    await adapter.on_stream_end(*second)
    assert bus.states == ["busy", "idle", "busy", "idle"]
    assert bus.properties("message.part.updated")[-1]["part"]["text"] == "new reply"


@pytest.mark.asyncio
async def test_only_last_active_tool_can_idle_a_failed_turn() -> None:
    bus = _Bus()
    adapter = PartEventAdapter(bus)
    adapter.set_session("session_tools")
    message, part = await adapter.on_stream_start()
    tool_a = await adapter.on_tool_start("read", {}, message_id=message)
    tool_b = await adapter.on_tool_start("read", {}, message_id=message)
    await adapter.on_assistant_error("network failure")
    assert not adapter._stream_active
    assert bus.states == ["busy"]
    await adapter.on_stream_end(message, part)
    await adapter.on_tool_end(tool_a, "done")
    await adapter.on_tool_end(tool_a, "duplicate")
    assert bus.states == ["busy"]
    assert adapter._active_messages[message].time_completed is None
    await adapter.on_tool_end(tool_b, "done")
    assert bus.states == ["busy", "idle"]
    assert adapter._active_messages[message].time_completed is not None
    assert await adapter.abort() is False


@pytest.mark.asyncio
async def test_failed_notification_cannot_leave_stream_busy() -> None:
    bus = _Bus()
    adapter = PartEventAdapter(bus)
    adapter.set_session("session_disconnect")
    await adapter.on_stream_start()
    bus.fail_message = True
    with pytest.raises(OSError, match="connection closed"):
        await adapter.on_assistant_error("connection lost")
    assert not adapter._stream_active
    assert bus.states == ["busy", "idle"]
    assert await adapter.abort() is False
