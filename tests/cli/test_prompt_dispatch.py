"""Headless CLI contracts with an offline provider and real Typer parsing."""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
import typer
from typer.testing import CliRunner

from penguin.cli import cli
from penguin.cli.prompt_output import direct_prompt
from penguin.cli.run_dispatch import Invocation, resume_conversation

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.chdir(tmp_path)
    module = importlib.import_module("penguin.config")
    monkeypatch.setattr(module, "WORKSPACE_PATH", tmp_path)
    monkeypatch.setattr(cli, "WORKSPACE_PATH", tmp_path)
    for key in ("CWD", "WORKSPACE", "WRITE_ROOT", "PROJECT_ROOT"):
        monkeypatch.setenv(f"PENGUIN_{key}", str(tmp_path))
    monkeypatch.setattr(cli, "_model_config", None)
    monkeypatch.setattr(cli, "_tool_manager", None)

    async def initialize(**options: Any) -> None:
        sys.stdout.write("noisy dependency\n")

    startup = AsyncMock(side_effect=initialize)
    monkeypatch.setattr(cli, "_initialize_core_components_globally", startup)
    monkeypatch.setattr(cli, "check_first_run", Mock(side_effect=AssertionError))
    conversation = SimpleNamespace(session=SimpleNamespace(id="new"))

    def load(key: str, *, require_existing_session: bool) -> bool:
        assert require_existing_session
        if key == "missing":
            return False
        conversation.session.id = key
        return True

    conversation.load = Mock(side_effect=load)
    core = SimpleNamespace(
        process=AsyncMock(),
        startup=startup,
        conversation_manager=SimpleNamespace(conversation=conversation),
        list_conversations=Mock(
            return_value=[
                {"id": "empty", "message_count": 0},
                {"id": "child", "parent_agent_id": "default"},
                {"id": "last", "message_count": 2},
            ]
        ),
    )
    monkeypatch.setattr(cli, "_core", core)
    return core


def invoke(*args: str, stdin: str | None = None) -> Any:
    return CliRunner().invoke(cli.app, list(args), input=stdin)


def test_stream_json_flushes_deltas_before_completion(runtime: SimpleNamespace) -> None:
    async def provider(request, *, streaming, stream_callback):
        assert streaming and request == {"text": "explain"}
        await stream_callback("unpublished", "reasoning")
        await stream_callback("hello\n")
        await stream_callback("🐧")
        sys.stdout.write("provider diagnostic\n")
        return {"assistant_response": "hello\n🐧", "action_results": []}

    runtime.process.side_effect = provider
    result = invoke("--prompt", "explain", "--output-format", "stream-json")
    assert result.exit_code == 0, result.exception
    assert [json.loads(row) for row in result.stdout.splitlines()] == [
        {"type": "assistant_chunk", "text": "hello\n"},
        {"type": "assistant_chunk", "text": "🐧"},
        {"type": "result", "assistant_response": "hello\n🐧", "action_results": []},
    ]
    assert "noisy dependency" in result.stderr
    assert "provider diagnostic" in result.stderr
    assert "unpublished" not in result.stdout + result.stderr


async def test_delta_is_delivered_while_provider_is_blocked(monkeypatch) -> None:
    output = io.StringIO()
    monkeypatch.setattr(sys, "stdout", output)
    gate = asyncio.Event()
    received = asyncio.Event()

    async def wait(request, *, streaming, stream_callback):
        await stream_callback("partial")
        received.set()
        await gate.wait()
        return {"assistant_response": "done"}

    task = asyncio.create_task(
        direct_prompt(SimpleNamespace(process=wait), "q", "stream-json", console=None)
    )
    await asyncio.wait_for(received.wait(), 2)
    assert not task.done()
    assert json.loads(output.getvalue())["text"] == "partial"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [json.loads(line)["type"] for line in output.getvalue().splitlines()] == [
        "assistant_chunk",
        "error",
    ]


@pytest.mark.parametrize("mode", ["json", "stream-json", "JSON"])
def test_no_streaming_honors_stdin_and_frames_one_result(
    runtime: SimpleNamespace, mode: str
) -> None:
    runtime.process.return_value = {"assistant_response": "total"}
    result = invoke(
        "-p", "-", "--no-streaming", "--output-format", mode, stdin="  hello\n"
    )
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout) == {
        "assistant_response": "total",
        **({"type": "result"} if mode == "stream-json" else {}),
    }
    runtime.process.assert_awaited_once_with({"text": "hello"}, streaming=False)


@pytest.mark.parametrize("fault", ["raised", "returned", "provider", "cancel"])
def test_stream_failure_is_terminal_and_redacted(
    runtime: SimpleNamespace, fault: str
) -> None:
    async def fail(request, *, streaming, stream_callback):
        await stream_callback("visible")
        if fault == "raised":
            raise RuntimeError("secret")
        if fault == "cancel":
            return {"status": "cancelled"}
        if fault == "provider":
            return {
                "status": "provider_recoverable_error",
                "error": {"category": "rate_limit", "raw": "secret"},
            }
        return {"error": "secret"}

    runtime.process.side_effect = fail
    result = invoke("-p", "ask", "--output-format=stream-json")
    assert result.exit_code == 1
    assert "secret" not in result.stdout + result.stderr
    assert [json.loads(line)["type"] for line in result.stdout.splitlines()] == [
        "assistant_chunk",
        "error",
    ]


@pytest.mark.parametrize("mode", ["json", "stream-json"])
def test_startup_fault_is_one_json_error(runtime: SimpleNamespace, mode: str) -> None:
    runtime.startup.side_effect = OSError("secret")
    result = invoke("-p", "ask", "--output-format", mode)
    assert result.exit_code == 1 and json.loads(result.stdout)["error"]
    assert "secret" not in result.stdout + result.stderr
    runtime.process.assert_not_awaited()


@pytest.mark.parametrize(
    "args",
    [
        ["-p", "ask", "--run", "task"],
        ["--resume", "saved", "-c"],
        ["--output-format", "json"],
        ["--run", "task", "--continue"],
        ["-p", "ask", "--output-format", "bad"],
        ["--247", "-p", "ask"],
        ["--description", "text"],
        ["--time-limit", "2"],
        ["-p", "ask", "config", "check"],
    ],
)
def test_invalid_modes_fail_before_startup(
    runtime: SimpleNamespace, args: list[str]
) -> None:
    result = invoke(*args)
    assert result.exit_code == 2, (result.output, result.exception)
    runtime.startup.assert_not_called()
    runtime.process.assert_not_called()


@pytest.mark.parametrize(
    ("args", "expected"), [(["--resume", "chosen"], "chosen"), (["--continue"], "last")]
)
def test_prompt_after_session_selection(
    runtime: SimpleNamespace, args, expected
) -> None:
    runtime.process.return_value = {"assistant_response": "ok"}
    result = invoke("-p", "hello", "--output-format", "json", *args)
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout) == {"assistant_response": "ok"}
    runtime.conversation_manager.conversation.load.assert_called_once_with(
        expected, require_existing_session=True
    )
    runtime.process.assert_awaited_once()


def test_missing_session_never_creates_another(runtime: SimpleNamespace) -> None:
    result = invoke("-p", "hello", "--output-format", "json", "--resume", "missing")
    assert result.exit_code != 0 and json.loads(result.stdout)["error"]
    runtime.process.assert_not_called()
    assert runtime.conversation_manager.conversation.session.id == "new"


def test_wrong_session_identity_is_rejected(runtime: SimpleNamespace) -> None:
    runtime.conversation_manager.conversation.load = Mock(return_value=True)
    with pytest.raises(typer.BadParameter):
        resume_conversation(runtime, "missing")


@pytest.mark.parametrize("flags", [[], ["--version"], ["--help"]])
def test_metadata_and_empty_prompt_never_start_interactive_shell(
    runtime: SimpleNamespace, flags: list[str]
) -> None:
    if flags:
        assert invoke(*flags).exit_code == 0
        runtime.startup.assert_not_called()
    else:
        result = invoke("-p", "-", "--output-format", "stream-json", stdin="")
        assert result.exit_code == 1
        assert json.loads(result.stdout)["type"] == "error"
    runtime.process.assert_not_called()


@pytest.mark.parametrize(
    ("kwargs", "target"),
    [
        ({}, "chat"),
        ({"continuous": True}, "run"),
        ({"run_task": "t", "continuous": True}, "run"),
        ({"prompt": "hello"}, "direct"),
        ({"continue_last": True, "prompt": "hello"}, "session"),
        ({"subcommand": "project"}, None),
    ],
)
async def test_dispatch_calls_exactly_one_handler(kwargs, target) -> None:
    actions = {name: AsyncMock() for name in ("direct", "chat", "run", "session")}
    plan = Invocation(**kwargs)
    plan.validate()
    await plan.dispatch(**actions)
    assert [key for key, mock in actions.items() if mock.await_count] == (
        [target] if target else []
    )
