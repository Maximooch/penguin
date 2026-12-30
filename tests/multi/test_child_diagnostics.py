"""Child diagnostics expose lifecycle counters without private execution data."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.multi.aggregation import aggregate_result, child_turn
from penguin.multi.controller import agent_tree_for
from penguin.multi.diagnostics import observe_provider_attempt
from penguin.multi.progress import child_feed_scope
from penguin.multi.spawn import AgentAdmissionService
from penguin.tools.tool_manager import ToolManager
from penguin.utils.parser import ActionExecutor


@pytest.mark.parametrize("owner", [ActionExecutor, ToolManager])
def test_diagnostics_use_one_logger_and_ignore_caller_supplied_values(
    owner: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = Mock()
    monkeypatch.setattr(logging.getLogger("uvicorn.error"), "log", mirror)
    with caplog.at_level(logging.INFO):
        owner._log_subagent_event(
            "delegate.summary",
            status="failed",
            target_agent="secret account",
            parent_agent="secret parent",
            tool_call_id="secret call",
            tool_input={"content": "secret prompt"},
            error="secret exception",
        )
    messages = [
        item.getMessage()
        for item in caplog.records
        if "delegate.summary" in item.getMessage()
    ]
    assert len(messages) == 1
    assert "secret" not in messages[0]
    mirror.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_omits_private_previews_indexes_and_raw_exceptions(
    core: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = core.tool_manager
    dispatch = AsyncMock(return_value="secret child answer")
    index = Mock()
    monkeypatch.setattr(manager, "_execute_spawn_sub_agent", dispatch)
    monkeypatch.setattr(manager, "add_message_to_search", index)
    request = {
        "id": "reviewer",
        "initial_prompt": "secret task",
        "system_prompt": "secret system instruction",
    }
    with caplog.at_level(logging.DEBUG):
        assert (
            await manager.execute_tool_async("spawn_sub_agent", request)
            == "secret child answer"
        )
        assert (
            await asyncio.to_thread(manager.execute_tool, "spawn_sub_agent", request)
            == "secret child answer"
        )
        dispatch.side_effect = RuntimeError("secret provider failure")
        result = await manager.execute_tool_async("spawn_sub_agent", request)
        assert result == {"error": "Error executing tool spawn_sub_agent"}
        result = await asyncio.to_thread(
            manager.execute_tool, "spawn_sub_agent", request
        )
        assert result == {"error": "Error executing tool spawn_sub_agent"}
    assert dispatch.await_count == 4
    assert "secret" not in caplog.text
    assert "RuntimeError" in caplog.text
    index.assert_not_called()
    assert "_search_index_executor" not in vars(manager)


@pytest.mark.asyncio
async def test_provider_attempts_are_deduplicated_and_parent_snapshot_counted_once(
    core: Any, caplog: pytest.LogCaptureFixture
) -> None:
    tree = agent_tree_for(core)

    async def run(*_a: Any, **_kw: Any) -> dict[str, Any]:
        for attempt, status in [(1, "disconnected"), (2, "failed"), (2, "failed")]:
            observe_provider_attempt(
                {
                    "request_id": "secret account",
                    "provider_data": {"key": "secret token"},
                    "attempt": attempt,
                    "status": status,
                }
            )
        return {
            "status": "provider_recoverable_error",
            "error": {"diagnostic_id": "llm_1234abcd", "message": "secret error"},
            "assistant_response": "secret answer",
            "usage": {"input_tokens": 100, "output_tokens": 4, "tool_output_bytes": 42},
        }

    core.run_agent_prompt_in_session.side_effect = run
    with (
        caplog.at_level(logging.INFO),
        child_feed_scope("parent-chat", "hidden") as feed,
    ):
        async with child_turn(core):
            await AgentAdmissionService(core).spawn(
                {"id": "inspect", "initial_prompt": "secret prompt"}
            )
            assert aggregate_result({"status": "ok"})["partial"]
            assert aggregate_result({"status": "ok"})["partial"]
    assert tree.executor.get_stats()["metrics"] == {
        "settled_tasks": 1,
        "uncertain_tasks": 0,
        "provider_attempts": 2,
        "provider_retries": 1,
        "provider_disconnects": 1,
        "input_tokens": 100,
        "output_tokens": 4,
        "tool_output_bytes": 42,
        "parents": 1,
        "partial_parents": 1,
    }
    (settled,) = [
        item.getMessage()
        for item in caplog.records
        if "subagent.settled" in item.getMessage()
    ]
    assert "llm_1234abcd" in settled and "retryable=True" in settled
    assert feed.provider_execution_id in settled
    assert feed.parent_execution_id in settled
    assert "secret" not in settled and "hidden" not in settled
