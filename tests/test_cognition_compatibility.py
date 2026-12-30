"""The deprecated response helper is importable and never executes tools."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.cognition import CognitionSystem
from penguin.llm.contracts import FinishReason, LLMCallResult, LLMCallStatus

_MESSAGES = [{"role": "user", "content": "hello"}]
_FINISH = "<finish_response>done</finish_response>"


def _legacy(client: object, diagnostics: object = None) -> CognitionSystem:
    with pytest.warns(DeprecationWarning, match="penguin.PenguinClient"):
        return CognitionSystem(client, diagnostics)


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
async def test_typed_call_respects_native_mode_and_counts_text(native: bool) -> None:
    request = AsyncMock(return_value=LLMCallResult(text=_FINISH))
    client = SimpleNamespace(
        get_response_result=request, model_config=SimpleNamespace(native_tools=native)
    )
    diagnostics = Mock()
    result, stop = await _legacy(client, diagnostics).get_response(_MESSAGES, 2, 8)
    request.assert_awaited_once_with(messages=_MESSAGES, stream=False)
    assert result["metadata"] == {"iteration": 2, "max_iterations": 8}
    assert result["assistant_response"] == _FINISH
    assert bool(result["actions"]) is not native
    assert stop is not native
    diagnostics.update_tokens.assert_called_once_with("main_model", "", _FINISH)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        LLMCallResult(text=_FINISH, status=LLMCallStatus.RETRYABLE_ERROR),
        LLMCallResult(text=_FINISH, status=LLMCallStatus.CANCELLED),
        LLMCallResult(text=_FINISH, pending_tool_call=True),
        LLMCallResult(text=_FINISH, tool_call_started=True),
        LLMCallResult(text=_FINISH, tool_calls=[{"id": "c"}]),
        LLMCallResult(text=_FINISH, finish_reason=FinishReason.LENGTH),
        LLMCallResult(text=_FINISH, finish_reason=FinishReason.CONTENT_FILTER),
        {"error": "failure", "assistant_response": _FINISH},
        {"tool_calls": [{"id": "c"}], "assistant_response": _FINISH},
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=_FINISH), finish_reason="length"
                )
            ]
        ),
        "",
        None,
    ],
)
async def test_incomplete_attempts_and_native_calls_are_inert(raw: object) -> None:
    attempt = AsyncMock(return_value=raw)
    result, stop = await _legacy(
        SimpleNamespace(get_response_result=attempt)
    ).get_response(_MESSAGES)
    assert not stop and not result["actions"] and result["error"]
    assert _FINISH not in result["assistant_response"]
    attempt.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_old_create_message_with_image(asynchronous: bool) -> None:
    response = {"assistant_response": "all set"}
    request = (AsyncMock if asynchronous else Mock)(return_value=response)
    client = SimpleNamespace(create_message=request)
    messages = [{"role": "user", "content": [{"type": "image_url"}]}]
    result, stop = await _legacy(client).get_response(messages)
    assert not stop and result["assistant_response"] == "all set"
    request.assert_called_once_with(
        messages=messages, vision=True, max_output_tokens=None, temperature=None
    )
    if asynchronous:
        request.assert_awaited_once()


@pytest.mark.asyncio
async def test_exception_details_are_private_and_cancellation_propagates(
    caplog: pytest.LogCaptureFixture,
) -> None:
    request = AsyncMock(side_effect=RuntimeError("private-cause"))
    legacy = _legacy(SimpleNamespace(get_response_result=request))
    result, stop = await legacy.get_response(_MESSAGES)
    assert not stop and result["error"] and not result["actions"]
    assert "private-cause" not in str(result) + caplog.text
    request.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await legacy.get_response(_MESSAGES)


@pytest.mark.asyncio
async def test_no_resampling_failed_diagnostic(
    caplog: pytest.LogCaptureFixture,
) -> None:
    diagnostics = Mock()
    diagnostics.update_tokens.side_effect = TypeError("private-cause")
    request = Mock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok"), finish_reason="stop"
                )
            ]
        )
    )
    result, stop = await _legacy(
        SimpleNamespace(create_message=request), diagnostics
    ).get_response(_MESSAGES)
    request.assert_called_once()
    assert result["assistant_response"] == "ok" and not stop
    assert "private-cause" not in caplog.text
