"""Check scoped REST and SSE provider errors using real network route helpers."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from penguin.llm.provider_events import emit_provider_event
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.web import routes, sse_events

from .test_sse_and_status_scoping import _EventBus, _install_test_ledger, _parse_sse

if TYPE_CHECKING:
    from pathlib import Path


def _core(tmp_path: Path) -> Any:
    bus = _EventBus()
    return SimpleNamespace(
        event_bus=bus,
        emit_ui_event=bus.emit,
        runtime_config=SimpleNamespace(
            workspace_root=str(tmp_path),
            project_root=str(tmp_path),
            active_root=str(tmp_path),
        ),
        _opencode_session_directories={},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "recoverable"),
    [
        ("provider_recoverable_error", True),
        ("provider_error", False),
        ("llm_empty_response_error", False),
    ],
)
async def test_rest_chat_exposes_safe_errors_without_reasoning_or_answer(
    tmp_path: Path, status: str, recoverable: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = _core(tmp_path)

    async def process(**kwargs: Any) -> dict[str, Any]:
        await kwargs["stream_callback"]("private reasoning", "reasoning")
        return {
            "assistant_response": "private error text",
            "status": status,
            "error": {
                "message": "private message",
                "category": "network",
                "diagnostic_id": "sk-private",
                "provider_data": {"body": "private"},
                "status_code": 503,
                "retry_after_seconds": 3,
                "partial_output": True,
            },
            "usage": {"input_tokens": 12, "provider_data": "private"},
        }

    core.process = process
    monkeypatch.setattr(
        routes,
        "_queue_session_title_refresh",
        lambda *_a, **_k: pytest.fail("Unexpected extra title-generation request"),
    )
    result = await routes.handle_chat_message(
        routes.MessageRequest(
            session_id="s1",
            text="hello",
            directory=str(tmp_path),
            include_reasoning=True,
        ),
        core=core,
    )
    assert result["response"] == ""
    assert result["status"] == status
    assert result["session_id"] == "s1"
    assert result["recoverable"] is recoverable
    assert result["usage"] == {"input_tokens": 12}
    assert result["error"]["retryable"] is recoverable
    assert result["error"]["retry_after_seconds"] == 3
    assert result["error"]["partial_output"] is True
    assert result["error"]["diagnostic_id"].startswith("llm_")
    assert "private" not in repr(result)
    assert "reasoning" not in result
    assert not core.event_bus._handlers.get("opencode_event")


@pytest.mark.asyncio
async def test_rest_discards_only_reasoning_from_this_requests_retried_attempt(
    tmp_path: Path,
) -> None:
    core = _core(tmp_path)

    async def process(**kwargs: Any) -> dict[str, Any]:
        cb = kwargs["stream_callback"]
        await cb("discard", "reasoning")
        context = get_current_execution_context()
        assert context is not None
        await emit_provider_event(
            core,
            "provider.retry",
            {"category": "timeout"},
            session_id="s1",
            agent_id="default",
        )
        await cb("keep", "reasoning")
        with execution_context_scope(
            ExecutionContext(session_id="s1", request_id="other")
        ):
            await emit_provider_event(
                core,
                "provider.retry",
                {"category": "timeout"},
                session_id="s1",
                agent_id="default",
            )
        return {"assistant_response": "ok", "status": "completed"}

    core.process = process
    result = await routes.handle_chat_message(
        routes.MessageRequest(
            session_id="s1",
            text="hello",
            directory=str(tmp_path),
            include_reasoning=True,
        ),
        core=core,
    )
    assert result["reasoning"] == "keep"
    assert result["response"] == "ok"
    assert not core.event_bus._handlers.get("opencode_event")


@pytest.mark.asyncio
async def test_sse_isolates_retry_and_recoverable_failure_from_other_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = _core(tmp_path)
    _install_test_ledger(core, tmp_path)
    monkeypatch.setattr(sse_events, "get_core_instance", lambda: core)
    response = await sse_events.events_sse(
        session_id="s1", conversation_id=None, agent_id=None, directory=str(tmp_path)
    )
    stream = cast("Any", response.body_iterator)
    try:
        assert _parse_sse(await anext(stream))["type"] == "server.connected"
        for sid, kind in [
            ("other", "provider.error"),
            ("s1", "provider.retry"),
            ("s1", "provider.error"),
        ]:
            with execution_context_scope(
                ExecutionContext(
                    session_id=sid, request_id="request-" + sid, directory=str(tmp_path)
                )
            ):
                await emit_provider_event(
                    core,
                    kind,
                    {
                        "category": "network",
                        "recoverable": True,
                        "diagnostic_id": "llm_12345678",
                        "attempt": 2,
                        "max_attempts": 2,
                        "attempt_group_id": "a" * 32,
                        "retry_after_seconds": 3.5,
                        "message": "private",
                        "provider_data": {"body": "private"},
                    },
                    session_id=sid,
                    agent_id="default",
                )
        for kind in ("provider.retry", "provider.error"):
            event = _parse_sse(await asyncio.wait_for(anext(stream), timeout=1))
            assert event["type"] == kind
            details = event["properties"]
            assert details["category"] == "network"
            assert details["requestID"] == "request-s1"
            assert details["sessionID"] == "s1"
            assert details["diagnostic_id"] == "llm_12345678"
            assert details["attempt"] == details["max_attempts"] == 2
            assert details["recoverable"] is True
            assert "private" not in repr(event)
    finally:
        await stream.aclose()
