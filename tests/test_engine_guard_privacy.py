"""Recovery notes and unclassified failures must not copy private provider data."""

from __future__ import annotations

import logging
import re
from unittest.mock import AsyncMock, Mock

import pytest

from tests.test_engine_task_finish_contract import _ScriptedTaskEngine

_SECRET = "private-token-782"


@pytest.mark.parametrize("preview", ["0", "1"])
@pytest.mark.asyncio
async def test_malformed_tool_reply_does_not_persist_a_preview(
    preview: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("PENGUIN_LOG_CONTEXT_PREVIEWS", preview)
    content = f"{_SECRET}</read_file>"
    engine = _ScriptedTaskEngine(
        [
            {"assistant_response": content, "action_results": []},
            {"assistant_response": "done", "action_results": []},
        ]
    )
    with caplog.at_level(logging.DEBUG):
        result = await engine.run_response("hello", streaming=False)
    assert result["assistant_response"] == "done"
    transcript = engine.test_conversation_manager.conversation.session.messages
    note = next(
        m for m in transcript if m.metadata.get("type") == "malformed_action_output"
    )
    assert note.metadata["response_chars"] == len(content)
    assert "preview" not in note.metadata
    assert _SECRET not in repr(note)
    assert _SECRET not in caplog.text


@pytest.mark.asyncio
async def test_guard_logs_do_not_copy_short_replies_or_unparsed_completion_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    content = f"{_SECRET} finish_response"
    engine = _ScriptedTaskEngine(
        [{"assistant_response": content, "action_results": []}]
    )
    with caplog.at_level(logging.DEBUG):
        engine._check_wallet_guard_termination("<b>key</b>", [])
        result = await engine.run_response("hello", streaming=False)
    assert result["assistant_response"] == content
    assert _SECRET not in caplog.text
    assert "<b>key</b>" not in caplog.text
    assert "without a parsed action" in caplog.text
    assert "Trivial" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["task", "response"])
async def test_unknown_error_has_one_local_diagnostic_for_every_consumer(
    mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    engine = _ScriptedTaskEngine([])
    engine._llm_step = AsyncMock(side_effect=RuntimeError(_SECRET))
    engine._publish_task_event = AsyncMock()
    callback = AsyncMock()
    with caplog.at_level(logging.DEBUG):
        if mode == "task":
            result = await engine.run_task("hello", message_callback=callback)
        else:
            result = await engine.run_response("hello")
    assert result["status"] == "error"
    assert result["recoverable"] is False
    failure = result["error"]
    assert failure["category"] == "internal"
    assert failure["retryable"] is False
    diagnostic_id = failure["diagnostic_id"]
    assert re.fullmatch(r"engine_[0-9a-f]{12}", diagnostic_id)
    assert diagnostic_id in failure["message"]
    assert diagnostic_id in caplog.text
    assert _SECRET not in repr(result) + caplog.text
    assert _SECRET not in repr(engine._publish_task_event.await_args_list)
    if mode == "task":
        callback.assert_awaited_once_with(failure["message"], "error")
        kind, _, data = engine._publish_task_event.await_args.args
        assert kind == "FAILED"
        assert data["diagnostic_id"] == diagnostic_id
        assert data["error"] == failure["message"]
        assert data["recoverable"] is False
    else:
        assert result["assistant_response"] == failure["message"]


@pytest.mark.asyncio
async def test_save_and_repair_failures_do_not_expose_exception_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine = _ScriptedTaskEngine([])
    cm = engine.test_conversation_manager
    cm.save = Mock(side_effect=RuntimeError(_SECRET))
    cm.conversation.add_message = Mock(side_effect=RuntimeError(_SECRET))
    with caplog.at_level(logging.DEBUG):
        engine._queue_malformed_action_repair_note(cm, _SECRET, mode="task")
        await engine._save_conversation(cm, async_save=True)
    cm.save.assert_called_once()
    assert "Failed to save conversation state" in caplog.text
    assert "Failed to record malformed action repair note" in caplog.text
    assert _SECRET not in caplog.text
