"""Run-scoped reasoning details must follow only complete matching tool turns."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from penguin.llm.contracts import LLMCallResult, LLMCallStatus
from penguin.llm.openrouter_reasoning import OpenRouterReplay, ReasoningDetails


def test_interleaved_details_are_detached_and_ordered() -> None:
    details = ReasoningDetails()
    details.add([{"index": 1, "type": "reasoning.encrypted", "data": "part"}])
    details.add([{"index": 0, "type": "reasoning.text", "text": "abc"}])
    details.add([{"index": 1, "data": "two", "signature": "signed"}])
    details.add([{"index": 0, "text": "def"}])
    details.add([None, {"index": -1}, {"index": "bad"}])
    ordered = details.ordered()
    assert ordered == [
        {"index": 0, "type": "reasoning.text", "text": "abcdef"},
        {
            "index": 1,
            "type": "reasoning.encrypted",
            "data": "parttwo",
            "signature": "signed",
        },
    ]
    ordered[0].clear()
    assert details.ordered()[0]["text"] == "abcdef"


def make_turn() -> tuple[LLMCallResult, list[dict[str, Any]]]:
    """Build parallel calls with results arriving out of order."""
    details = [{"index": 0, "type": "reasoning.encrypted", "data": "opaque"}]
    calls = [
        {"call_id": "a", "name": "read", "arguments": '{"path":"a"}'},
        {"call_id": "b", "name": "list", "arguments": "{}"},
    ]
    result = LLMCallResult(
        provider_data={"reasoning_details": details}, tool_calls=calls
    )
    history = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": call["call_id"],
                    "function": {"name": call["name"], "arguments": call["arguments"]},
                }
                for call in calls
            ],
            "content": "",
        },
        {"role": "tool", "tool_call_id": "b", "content": "ok"},
        {"role": "tool", "tool_call_id": "a", "content": "ok"},
    ]
    return result, history


def test_retains_exact_turn_until_trimmed_without_mutating_history() -> None:
    replay = OpenRouterReplay(object())
    result, history = make_turn()
    original = deepcopy(history)
    replay.record(result)
    details = replay.prepare(history)[0]["reasoning_details"]
    assert details == result.provider_data["reasoning_details"]
    details[0].clear()
    result.provider_data.clear()
    assert replay.prepare(history)[0]["reasoning_details"][0]["data"] == "opaque"
    assert history == original
    replay.prepare([{"role": "user", "content": "trimmed"}])
    assert replay.prepare(history) == original


@pytest.mark.parametrize(
    "failure", ["error", "partial", "edited", "duplicate", "separated"]
)
def test_never_exposes_details_on_incomplete_or_edited_turn(failure: str) -> None:
    replay = OpenRouterReplay(object())
    result, history = make_turn()
    if failure == "error":
        result.status = LLMCallStatus.FATAL_ERROR
    if failure == "partial":
        history.pop()
    if failure == "edited":
        history[0]["tool_calls"][0]["function"]["arguments"] = "{}"
    if failure == "duplicate":
        history[0]["tool_calls"][1]["id"] = "a"
    if failure == "separated":
        history.insert(1, {"role": "user", "content": "intervening message"})
    replay.record(result)
    assert "reasoning_details" not in replay.prepare(history)[0]
