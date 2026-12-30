"""Model-facing packet assembly accounts for fixed and per-exchange overhead."""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.config_context import ContextPolicy
from penguin.llm.contracts import LLMCallResult
from penguin.llm.model_config import ModelConfig
from penguin.llm.openrouter_reasoning import OpenRouterReplay
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_packet import ContextPacket, build_context_packet
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem
from penguin.system.state import MessageCategory
from penguin.utils.errors import ContextWindowExceededError


def _model() -> ModelConfig:
    return ModelConfig(
        model="test", provider="openrouter", max_context_window_tokens=100_000
    )


def _conversation(limit: int = 1000) -> ConversationSystem:
    manager = ContextWindowManager(
        model_config=_model(),
        policy=ContextPolicy(target_prompt_tokens=limit),
        token_counter=len,
    )
    return ConversationSystem(context_window_manager=manager)


def _packet(
    conversation: ConversationSystem,
    *,
    prompt: str = "",
    tools: dict[str, Any] | None = None,
    replay: OpenRouterReplay | None = None,
    epoch: ContextEpoch | None = None,
    notice: str | None = None,
) -> ContextPacket:
    return build_context_packet(
        conversation,
        api_client=SimpleNamespace(system_prompt=prompt),
        model_config=_model(),
        tool_kwargs=tools or {},
        apply_notice=lambda rows: (
            [{"role": "system", "content": notice}, *rows] if notice else rows
        ),
        replay=replay,
        epoch=epoch,
    )


def test_fixed_cost_counted_once_and_no_prompt_text_in_diagnostics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    conversation = _conversation()
    conversation.add_message("system", "private prompt", MessageCategory.SYSTEM)
    conversation.add_message("user", "private user message")
    tools = {"tools": [{"name": "private_tool", "description": "schema" * 30}]}
    packet = _packet(conversation, prompt="private prompt", tools=tools, notice="plan")
    assert packet.window
    usage = packet.window.get_token_usage()
    fixed = len(json.dumps([{"role": "system", "content": "plan"}]))
    assert usage["request_overhead"] == len(json.dumps(tools)) + fixed
    assert usage["max"] == 1000
    assert 0 < usage["total"] <= usage["max"]
    assert usage["available"] + usage["total"] == usage["max"]
    assert packet.messages[0] == {"role": "system", "content": "plan"}
    assert packet.messages[-1]["content"] == "private user message"
    assert conversation.context_window.get_token_usage()["total"] == 0
    assert "tool_schema_tokens=" in caplog.text
    assert "private" not in caplog.text


def test_input_limit_protects_latest_user_and_rejects_impossible_request() -> None:
    conversation = _conversation()
    conversation.add_message("user", "earlier" * 80)
    current = conversation.add_message("user", "x" * 690)
    before = deepcopy(conversation.session)
    packet = _packet(conversation, prompt="p" * 100, tools={"tools": ["s" * 60]})
    assert packet.messages == [{"role": "user", "content": current.content}]
    assert packet.window and packet.window.get_token_usage()["total"] <= 1000
    with pytest.raises(ContextWindowExceededError):
        _packet(conversation, prompt="p" * 300)
    with pytest.raises(ContextWindowExceededError, match="overhead"):
        _packet(conversation, tools={"tools": ["s" * 1100]})
    assert conversation.session == before


def test_replay_details_are_charged_to_their_tool_group_and_never_persisted() -> None:
    conversation = _conversation(10_000)
    conversation.add_message("user", "read")
    conversation.add_message("assistant", "")
    conversation.add_action_result(
        "read", "ok", tool_call_id="one", tool_arguments="{}"
    )
    replay = OpenRouterReplay(client=None)
    details = [{"type": "reasoning.encrypted", "data": "private" * 1700}]
    replay.record(
        LLMCallResult(
            tool_calls=[{"id": "one", "name": "read", "arguments": "{}"}],
            provider_data={"reasoning_details": details},
        )
    )
    assert len(_packet(conversation).messages) == 3
    before = deepcopy(conversation.session)
    packet = _packet(conversation, replay=replay)
    assert packet.messages == [{"role": "user", "content": "read"}]
    assert conversation.session == before
    assert "private" not in repr(conversation.session)
    assert not replay.token_overhead(
        [{"id": "one", "name": "read", "arguments": "{}"}], len
    )


def test_schema_changes_rebudget_without_polluting_the_conversation_limit() -> None:
    conversation = _conversation()
    conversation.add_message("user", "a" * 270)
    conversation.add_message("user", "b" * 160)
    epoch = ContextEpoch()
    first = _packet(conversation, epoch=epoch)
    second = _packet(conversation, tools={"tools": ["t" * 550]}, epoch=epoch)
    assert len(first.messages) == 2
    assert second.messages == first.messages[1:]
    assert epoch.reason == "limits_changed"
    assert first.window is not second.window
    assert first.window and first.window.total_budget == 1000
    assert conversation.context_window.total_budget == 1000


def test_disabled_counter_still_enforces_an_estimated_ceiling() -> None:
    manager = ContextWindowManager(
        token_counter=lambda _: 0, policy=ContextPolicy(target_prompt_tokens=100)
    )
    conversation = ConversationSystem(context_window_manager=manager)
    conversation.add_message("user", "x" * 800)
    with pytest.raises(ContextWindowExceededError):
        _packet(conversation)
