"""System text is explicitly local. Real provider attempts retain redacted counters."""

from __future__ import annotations

import asyncio
import json
import pickle
from dataclasses import asdict
from typing import Any

import pytest

from penguin.llm.contracts import LLMCallStatus
from penguin.prompt.builder import render_prompt
from penguin.prompt.inspection import inspect_prompt_calls
from penguin.prompt.schema import PromptComposition
from penguin.security.approval_owner import approval_owner_scope
from tests.llm.test_provider_request_state import _client, _completion

_MESSAGES = [
    {"role": "system", "content": "private-workspace-note"},
    {"role": "user", "content": "private-user-message"},
]
_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "private-tool-instructions",
            "parameters": {"type": "object", "properties": {}},
        },
    }
]


@pytest.mark.asyncio
@pytest.mark.parametrize("include", [False, True])
async def test_observation_matches_real_adapter_handoff_without_content_export(
    include: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(monkeypatch)
    rendered = render_prompt(
        PromptComposition(work_mode="plan", personality_overlay="private-overlay")
    )
    client.set_system_prompt(rendered.text)
    wire = []

    async def response(**kwargs: Any) -> Any:
        wire.append(kwargs)
        return _completion("private-provider-answer", 13)

    monkeypatch.setattr(
        client.client_handler.client.chat.completions, "create", response
    )
    with inspect_prompt_calls(client, include_system_text=include) as inspection:
        result = await client.get_response_result(_MESSAGES, tools=_TOOLS, stream=False)
        (observed,) = inspection.observations
        assert len(wire) == 1
        assert wire[0]["messages"][0]["content"] == rendered.text
        assert result.text == "private-provider-answer"
        assert observed.system_fingerprint == rendered.fingerprint
        assert observed.system_characters == len(rendered.text)
        assert observed.tool_schemas == 1 and observed.tool_estimated_tokens
        assert observed.packet_messages == 2 and observed.packet_estimated_tokens
        assert observed.outcome == result.status.value
        assert (observed.input_tokens, observed.output_tokens) == (13, 5)
        assert inspection.latest_system_text == (rendered.text if include else None)
        with pytest.raises(TypeError, match="cannot be serialized"):
            pickle.dumps(inspection)
        assert "private-" not in repr(inspection)
        assert "private-" not in json.dumps(asdict(observed))
        assert "private-" not in caplog.text
    assert inspection.latest_system_text is None
    assert inspection.observations == (observed,)


@pytest.mark.asyncio
async def test_absent_customer_system_prompt_does_not_capture_workspace_or_tool_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    client.set_system_prompt("")
    with inspect_prompt_calls(client, include_system_text=True) as inspector:
        await client.get_response_result(_MESSAGES, stream=False)
        (observed,) = inspector.observations
        assert observed.system_fingerprint is None
        assert observed.packet_messages == len(_MESSAGES)
        assert inspector.latest_system_text is None
        assert observed.system_characters == observed.system_estimated_tokens == 0


@pytest.mark.asyncio
async def test_inspector_does_not_follow_another_task_client_or_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    client.set_system_prompt("private-caller")
    other = _client(monkeypatch)
    other.set_system_prompt("another caller")
    proceed = asyncio.Event()

    async def child(*, late: bool = False) -> None:
        if late:
            await proceed.wait()
        assert capture.latest_system_text is None
        await client.get_response_result(_MESSAGES, stream=False)
        assert capture.latest_system_text is None

    with (
        approval_owner_scope("caller"),
        inspect_prompt_calls(client, include_system_text=True) as capture,
    ):
        await client.get_response_result(_MESSAGES, stream=False)
        assert capture.latest_system_text == "private-caller"
        assert await asyncio.to_thread(lambda: capture.latest_system_text) is None
        with approval_owner_scope("other"):
            assert capture.latest_system_text is None
            await client.get_response_result(_MESSAGES, stream=False)
        await other.get_response_result(_MESSAGES, stream=False)
        await asyncio.create_task(child())
        task = asyncio.create_task(child(late=True))
        assert len(capture.observations) == 1
    proceed.set()
    await task
    assert len(capture.observations) == 1
    assert capture.latest_system_text is None


@pytest.mark.asyncio
async def test_cancelled_provider_call_propagates_with_text_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    client.set_system_prompt("private-caller")

    async def cancel(**_: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(client.client_handler, "get_response", cancel)
    with (
        pytest.raises(asyncio.CancelledError),
        inspect_prompt_calls(client, include_system_text=True) as inspection,
    ):
        await client.get_response_result(_MESSAGES, stream=True)
    assert inspection.latest_system_text is None
    (observed,) = inspection.observations
    assert observed.outcome == LLMCallStatus.CANCELLED.value and observed.streaming
