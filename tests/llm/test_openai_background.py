from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from penguin.llm import openai_background
from penguin.llm.openai_background import main, run_background


class FakeResponse:
    def __init__(self, response_id: str, status: str, output=None):
        self.id = response_id
        self.status = status
        self.output = [] if output is None else output

    def model_dump_json(self, *, indent: int) -> str:
        return json.dumps(
            {"id": self.id, "status": self.status, "output": self.output},
            indent=indent,
        )


@pytest.mark.asyncio
async def test_run_background_opts_in_reports_id_and_polls(monkeypatch):
    queued = FakeResponse("resp_123", "queued")
    running = FakeResponse("resp_123", "in_progress")
    completed = FakeResponse("resp_123", "completed", [{"type": "message"}])
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(return_value=queued),
            retrieve=AsyncMock(side_effect=[running, completed]),
        )
    )
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(openai_background.asyncio, "sleep", fake_sleep)
    ids: list[str] = []
    body = {"model": "gpt-test", "input": "hello", "stream": True}

    result = await run_background(client, body, ids.append)

    assert result is completed
    assert ids == ["resp_123"]
    client.responses.create.assert_awaited_once_with(
        model="gpt-test", input="hello", stream=False, background=True
    )
    assert body == {"model": "gpt-test", "input": "hello", "stream": True}
    assert client.responses.retrieve.await_args_list == [
        call("resp_123"),
        call("resp_123"),
    ]
    assert sleeps == [2.0, 2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed", "incomplete", "cancelled"])
async def test_run_background_returns_terminal_sdk_response_without_polling(status):
    terminal = FakeResponse("resp_terminal", status)
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(return_value=terminal),
            retrieve=AsyncMock(),
        )
    )
    ids: list[str] = []

    result = await run_background(client, {"model": "gpt-test"}, ids.append)

    assert result is terminal
    assert ids == ["resp_terminal"]
    client.responses.retrieve.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_background_calls_on_id_before_first_poll(monkeypatch):
    queued = FakeResponse("resp_restart", "queued")
    completed = FakeResponse("resp_restart", "completed")
    events: list[str] = []

    async def retrieve(response_id: str):
        assert response_id == "resp_restart"
        assert events == ["saved:resp_restart", "sleep"]
        return completed

    async def fake_sleep(_delay: float) -> None:
        events.append("sleep")

    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(return_value=queued),
            retrieve=AsyncMock(side_effect=retrieve),
        )
    )
    monkeypatch.setattr(openai_background.asyncio, "sleep", fake_sleep)

    await run_background(
        client,
        {"model": "gpt-test"},
        lambda response_id: events.append(f"saved:{response_id}"),
    )

    assert events == ["saved:resp_restart", "sleep"]


@pytest.mark.asyncio
async def test_polling_does_not_execute_or_resubmit_tool_calls(monkeypatch):
    tool_call = {
        "type": "function_call",
        "call_id": "call_1",
        "name": "dangerous_tool",
        "arguments": "{}",
    }
    queued = FakeResponse("resp_tools", "queued", [tool_call])
    running = FakeResponse("resp_tools", "in_progress", [tool_call])
    completed = FakeResponse("resp_tools", "completed", [tool_call])
    responses = SimpleNamespace(
        create=AsyncMock(return_value=queued),
        retrieve=AsyncMock(side_effect=[running, completed]),
    )
    client = SimpleNamespace(responses=responses)

    async def no_wait(_delay: float) -> None:
        return None

    monkeypatch.setattr(openai_background.asyncio, "sleep", no_wait)

    result = await run_background(client, {"model": "gpt-test"}, lambda _id: None)

    assert result is completed
    responses.create.assert_awaited_once()
    assert responses.retrieve.await_count == 2
    assert not hasattr(responses, "submit_tool_outputs")


@pytest.mark.asyncio
async def test_run_background_rejects_submission_without_id():
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(return_value=SimpleNamespace(status="queued")),
            retrieve=AsyncMock(),
        )
    )
    called = False

    def on_id(_response_id: str) -> None:
        nonlocal called
        called = True

    with pytest.raises(ValueError, match="no response ID"):
        await run_background(client, {"model": "gpt-test"}, on_id)

    assert called is False
    client.responses.retrieve.assert_not_awaited()


@pytest.mark.parametrize(
    ("command", "method"), [("inspect", "retrieve"), ("cancel", "cancel")]
)
def test_cli_retrieves_or_cancels_by_saved_id(monkeypatch, capsys, command, method):
    response = FakeResponse(
        "resp_saved", "cancelled" if command == "cancel" else "completed"
    )
    responses = SimpleNamespace(
        retrieve=Mock(return_value=response),
        cancel=Mock(return_value=response),
    )
    client = SimpleNamespace(responses=responses)
    openai_module = SimpleNamespace(OpenAI=Mock(return_value=client))
    monkeypatch.setitem(sys.modules, "openai", openai_module)

    assert main([command, "resp_saved"]) == 0

    getattr(responses, method).assert_called_once_with("resp_saved")
    other = "cancel" if method == "retrieve" else "retrieve"
    getattr(responses, other).assert_not_called()
    assert json.loads(capsys.readouterr().out) == {
        "id": "resp_saved",
        "status": response.status,
        "output": [],
    }
