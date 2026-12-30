"""Older imports, private diagnostics and synthetic diagnostic probes."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

import httpx
import pytest

from misc import debug_claude_sonnet as probe
from penguin.llm import adapters, debug_utils, diagnostics
from penguin.llm.litellm_gateway import LiteLLMGateway
from penguin.llm.openrouter_gateway import OpenRouterGateway

from .openrouter_wire.sse import answer, chunk, events

if TYPE_CHECKING:
    from pathlib import Path


def test_compatibility_paths_and_package_exports_resolve() -> None:
    assert LiteLLMGateway is adapters.LiteLLMGateway
    assert OpenRouterGateway is adapters.OpenRouterGateway
    assert debug_utils.__all__ == diagnostics.__all__
    for name in debug_utils.__all__:
        assert getattr(debug_utils, name) is getattr(diagnostics, name)
    for name in adapters.__all__:
        assert callable(getattr(adapters, name))
    with pytest.raises(AttributeError):
        getattr(adapters, "MissingAdapter")


def test_legacy_diagnostics_never_create_files_or_record_contents(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.DEBUG, logger="penguin.llm.diagnostics")
    marker = "private-value"
    secret = {"api_key": marker, "content": marker}
    observer = debug_utils.LLMDebugger(tmp_path / "debug_logs")
    reference = debug_utils.debug_request([secret], secret, marker)
    assert reference
    debug_utils.debug_stream_start(marker, secret)
    debug_utils.debug_stream_chunk(marker, secret, marker)
    debug_utils.debug_stream_chunk(marker, secret, "reasoning")
    debug_utils.debug_stream_complete(marker, marker)
    debug_utils.debug_error(ValueError(marker), secret)
    debug_utils.debug_tool(marker, secret, marker, 0.25)
    report = observer.analyze_conversation_flow(
        [
            {"role": marker, "content": marker},
            {"role": "assistant", "tool_calls": [{"id": marker}]},
            {"role": "tool", "tool_call_id": "unmatched", "content": marker},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": marker},
        ]
    )
    assert report["roles"]["unknown"] == 1
    assert report["gaps"] == ["Empty assistant message at index 3"]
    assert len(report["issues"]) == 2
    assert "started" in caplog.text
    assert marker not in caplog.text + repr(report) + repr(vars(observer))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_config_check_is_local_and_cannot_assert_remote_validity(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def denied(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Local configuration checks must never send HTTP requests")

    monkeypatch.setattr(httpx.AsyncClient, "send", denied)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sensitive-config")
    assert await probe.main(["--validate-config", "--model", "synthetic/model"]) == 0
    out = capsys.readouterr().out
    assert "sensitive-config" not in out
    report = json.loads(out)
    assert report["api_key_present"]
    assert report["model_configured"]
    assert report["api_key_valid"] is None
    assert report["model_available"] is None
    with pytest.raises(SystemExit) as denied_probe:
        await probe.main(["--test-streaming", "--model", "synthetic/model"])
    assert denied_probe.value.code == 2
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert await probe.main(["--model", "synthetic/model"]) == 1


@pytest.mark.asyncio
async def test_probe_uses_bounded_synthetic_messages_and_never_prints_content(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = []
    monkeypatch.setenv("OPENROUTER_API_KEY", "sensitive-key")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://different.invalid/v1")

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
        body = json.loads(request.content)
        assert body["max_tokens"] == 64
        assert not body.get("tools")
        seen.append(body)
        if body["stream"]:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=events(chunk(content="private-response"), chunk(finish="stop")),
            )
        return answer("private-response")

    result = await probe.main(
        ["--model", "synthetic/model", "--live", "--run-full-test", "--verbose"],
        transport=httpx.MockTransport(respond),
    )
    assert result == 0
    assert len(seen) == 4
    assert seen[2]["messages"][-1]["tool_call_id"] == "call_synthetic"
    captured = capsys.readouterr()
    assert "private-response" not in captured.out + captured.err
    assert "sensitive-key" not in captured.out + captured.err
    assert json.loads(captured.out)["streaming"]["chunks"] == 1
