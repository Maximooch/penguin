"""End-to-end checks of live deltas, accepted text, errors and tool metadata."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from penguin.core_runtime.opencode_transcript import (
    TRANSCRIPT_KEY,
    apply_transcript_event,
)
from penguin.core_runtime.process_lifecycle import finalize_process_response
from penguin.core_runtime.stream_events import handle_tui_stream_chunk
from penguin.tui_adapter.part_events import PartEventAdapter

SESSION = "session-transient"
logger = logging.getLogger(__name__)


class _Runtime:
    def __init__(self) -> None:
        self.metadata: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.adapter = PartEventAdapter(self, persist_callback=self.persist)
        self.adapter.set_session(SESSION)
        self._opencode_message_adapters: dict[str, Any] = {}
        self._opencode_stream_states: dict[str, Any] = {}
        self.emit_ui_event = AsyncMock()

    def _get_tui_adapter(self, session_id: str) -> PartEventAdapter:
        assert session_id == SESSION
        return self.adapter

    def _resolve_opencode_model_state(self, **kwargs: Any) -> dict[str, Any]:
        return {}

    async def _emit_opencode_assistant_error(self, *args: Any, **kwargs: Any) -> None:
        await self.adapter.on_assistant_error(*args, **kwargs)

    async def emit(self, event_type: str, data: dict[str, Any]) -> None:
        assert event_type == "opencode_event"
        self.events.append(data)

    def persist(self, event_type: str, properties: dict[str, Any]) -> None:
        apply_transcript_event(
            metadata=self.metadata,
            event_type=event_type,
            properties=properties,
            session_id=SESSION,
            assistant_info_factory=lambda mid, sid: {"id": mid, "sessionID": sid},
        )

    @property
    def messages(self) -> dict[str, dict[str, Any]]:
        return self.metadata.get(TRANSCRIPT_KEY, {}).get("messages", {})

    async def chunk(self, stream_id: str, text: str = "", **kwargs: Any) -> None:
        await handle_tui_stream_chunk(
            self,
            "stream_chunk",
            {"session_id": SESSION, "stream_id": stream_id, "chunk": text, **kwargs},
            logger=logger,
        )


@pytest.mark.asyncio
async def test_live_text_and_reasoning_are_durable_only_after_acceptance() -> None:
    runtime = _Runtime()
    await runtime.chunk("a", "thinking", message_type="reasoning")
    await runtime.chunk("a", "answer")
    await runtime.chunk("a", "!")
    assert runtime.messages == {}
    deltas = [
        event["properties"]
        for event in runtime.events
        if event["type"] == "message.part.updated" and event["properties"].get("delta")
    ]
    assert [p["delta"] for p in deltas] == ["thinking", "answer", "!"]
    assert all(p["transient"] for p in deltas)
    await runtime.chunk("a", is_final=True, content="answer!")
    (message,) = runtime.messages.values()
    assert message["info"]["time"]["completed"]
    assert [p["text"] for p in message["parts"].values()] == ["thinking", "answer!"]
    assert not runtime._opencode_message_adapters


@pytest.mark.asyncio
async def test_aborted_stream_does_not_reenter_as_fallback_or_end_new_attempt() -> None:
    runtime = _Runtime()
    await runtime.chunk("failed", "uncommitted")
    await runtime.chunk("failed", is_final=True, aborted=True, content="uncommitted")
    assert runtime.messages == {}
    assert any(event["type"] == "message.removed" for event in runtime.events)
    await runtime.chunk("success", "visible answer")
    await runtime.chunk("failed", "stale delta")
    await runtime.chunk("failed", is_final=True, aborted=True)
    await runtime.chunk("success", is_final=True)
    (message,) = runtime.messages.values()
    assert [p["text"] for p in message["parts"].values()] == ["visible answer"]
    assert not runtime._opencode_message_adapters


@pytest.mark.asyncio
async def test_switch_before_background_abort_never_commits_failed_reasoning() -> None:
    runtime = _Runtime()
    await runtime.chunk("old", "lost", message_type="reasoning")
    await runtime.chunk("new", "recovered")
    await runtime.chunk("old", is_final=True, aborted=True, content="lost")
    await runtime.chunk("new", is_final=True)
    (message,) = runtime.messages.values()
    assert [p["text"] for p in message["parts"].values()] == ["recovered"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before", "during", "pending"])
async def test_abort_preserves_completed_and_pending_tool_parts(phase: str) -> None:
    runtime = _Runtime()
    adapter = runtime.adapter
    if phase == "before":
        part = await adapter.on_tool_start("read", {}, tool_call_id="a")
        await adapter.on_tool_end(part, "completed once")
    message_id, part_id = await adapter.on_stream_start()
    if phase != "before":
        part = await adapter.on_tool_start(
            "read", {}, tool_call_id="a", message_id=message_id
        )
        if phase == "during":
            await adapter.on_tool_end(part, "completed once")
    await adapter.on_stream_chunk(message_id, part_id, "temporary")
    await adapter.on_stream_abort(message_id, part_id)
    if phase == "pending":
        assert adapter._session_status == "busy"
        await adapter.on_tool_end(part, "completed once")
    assert adapter._session_status == "idle"
    assert set(runtime.messages) == {message_id}
    message = runtime.messages[message_id]
    assert message["info"]["time"]["completed"]
    assert set(message["parts"]) == {part}
    assert message["parts"][part]["state"]["output"] == "completed once"
    assert "temporary" not in repr(runtime.metadata)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
async def test_error_is_an_api_error_without_an_assistant_text_part(
    streaming: bool,
) -> None:
    runtime = _Runtime()
    await runtime.adapter.on_user_message("hello")
    if streaming:
        await runtime.chunk("failed", "sensitive-text")
    await finalize_process_response(
        runtime,
        SimpleNamespace(save=lambda: None),
        {
            "assistant_response": "[Error: sensitive-text]",
            "status": "provider_recoverable_error",
            "error": {
                "category": "timeout",
                "message": "sensitive-text",
                "diagnostic_id": "llm_12345678",
                "provider_data": {"body": "sensitive-text"},
            },
        },
        SESSION,
        streaming=streaming,
        agent_id="default",
        collect_token_usage=AsyncMock(return_value={}),
        message_category="dialog",
        log=logger,
    )
    if streaming:
        await runtime.chunk("failed", is_final=True, aborted=True)
    user, failure = runtime.messages.values()
    assert user["info"]["role"] == "user"
    assert failure["parts"] == {}
    error = failure["info"]["error"]
    assert error["name"] == "APIError"
    assert error["data"]["isRetryable"] is True
    assert error["data"]["metadata"]["diagnostic_id"] == "llm_12345678"
    assert "sensitive-text" not in repr(runtime.metadata)
    runtime.emit_ui_event.assert_awaited_once_with("token_update", {})
