"""Concurrent and sequential prompt changes through the real core and packet path."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from penguin.config_context import ContextPolicy
from penguin.core import PenguinCore
from penguin.core_runtime.startup import initialize_prompt_and_output_state
from penguin.llm.api_client import APIClient
from penguin.llm.model_config import ModelConfig
from penguin.prompt.builder import set_output_formatting
from penguin.prompt.request import request_system_prompt
from penguin.prompt.runtime import RuntimeEnvelope
from penguin.security.approval_owner import approval_owner_scope
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_packet import ContextPacket, build_context_packet
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem
from penguin.system.conversation_manager import ConversationManager
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.state import MessageCategory
from penguin.system_prompt import get_system_prompt
from tests import test_engine_native_tool_isolation as isolation

engine_runtime = isolation.runtime


def _core() -> PenguinCore:
    core = PenguinCore.__new__(PenguinCore)
    core.config = SimpleNamespace(output=None)
    core.api_client = SimpleNamespace(set_system_prompt=Mock())
    initialize_prompt_and_output_state(
        core,
        {},
        get_system_prompt=get_system_prompt,
        fallback_system_prompt="fallback",
    )
    core.api_client.system_prompt = core.system_prompt
    core.api_client.set_system_prompt.assert_called_once_with(core.system_prompt)
    core.api_client.model_config = ModelConfig(
        model="gpt-5.4", provider="openai", max_context_window_tokens=100_000
    )
    return core


def _conversation(core: PenguinCore, name: str) -> ConversationSystem:
    manager = ContextWindowManager(
        model_config=core.api_client.model_config,
        policy=ContextPolicy(target_prompt_tokens=48_000),
        token_counter=len,
    )
    conv = ConversationSystem(
        context_window_manager=manager, system_prompt=core.system_prompt
    )
    conv.session.id = name
    return conv


def _packet(
    core: PenguinCore,
    conv: ConversationSystem,
    epoch: ContextEpoch | None = None,
    *,
    agent_id: str = "default",
    client: Any = None,
) -> ContextPacket:
    return build_context_packet(
        conv,
        api_client=client or core.api_client,
        model_config=core.api_client.model_config,
        apply_notice=lambda rows: rows,
        tool_kwargs={},
        epoch=epoch,
        core=core,
        agent_id=agent_id,
    )


def _wire(core: PenguinCore, packet: ContextPacket) -> list[dict[str, Any]]:
    with packet.activate(core.api_client):
        return APIClient._prepare_messages_with_system_prompt(
            core.api_client, packet.messages
        )


@pytest.mark.asyncio
async def test_shared_client_never_inherits_session_changes_or_task_defaults() -> None:
    original = get_system_prompt()

    async def prepare() -> PenguinCore:
        set_output_formatting("explanatory")
        result = _core()
        assert get_system_prompt() == get_system_prompt(output_style="explanatory")
        return result

    core = await asyncio.create_task(prepare())
    assert core.system_prompt == original

    async def turn(name: str, style: str, mode: str) -> str:
        conv = _conversation(core, name)
        conv.prepare_conversation("Question")
        old = deepcopy(conv.session)
        with execution_context_scope(ExecutionContext(conversation_id=name)):
            assert core.set_output_style(style) == f"Output style set to '{style}'."
            core.set_work_mode(mode)
            snapshot = core.get_rendered_prompt()
            packet = _packet(core, conv)
            with packet.activate(core.api_client):
                await asyncio.sleep(0)
                assert request_system_prompt(core.api_client) == snapshot.text
                assert core.output_style == style
                assert core.get_work_mode() == mode
                assert core.prompt_composition.output_style == style
            assert request_system_prompt(core.api_client) == original
            assert conv.session == old
            assert _wire(core, packet)[0]["content"] == snapshot.text
            return snapshot.fingerprint

    a, b = await asyncio.gather(
        turn("alpha", "plain", "test"), turn("beta", "json_guided", "review")
    )
    assert a != b
    assert core.api_client.system_prompt == original
    core.api_client.set_system_prompt.assert_called_once()
    with pytest.raises(AttributeError):
        core.output_style = "json_guided"


def test_prompt_override_is_owned_and_deletion_retires_it() -> None:
    core = _core()
    conv = _conversation(core, "one")
    conv.prepare_conversation("question")
    core.conversation_manager = SimpleNamespace(
        conversation=conv, current_agent_id="default"
    )
    with approval_owner_scope("first"):
        core.set_system_prompt("private")
        assert _wire(core, _packet(core, conv))[0]["content"] == "private"
        with approval_owner_scope("second"):
            assert "private" != _wire(core, _packet(core, conv))[0]["content"]
        with execution_context_scope(
            ExecutionContext(session_id="one", agent_id="child")
        ):
            assert (
                "private"
                != _wire(core, _packet(core, conv, agent_id="child"))[0]["content"]
            )
        with execution_context_scope(
            ExecutionContext(session_id="one", conversation_id="other")
        ):
            with pytest.raises(ValueError):
                core.set_system_prompt("mixed")
        assert core.get_rendered_prompt().text == "private"
        core.set_system_prompt("  preserve whitespace\n")
        assert core.get_rendered_prompt().text == "  preserve whitespace\n"
        manager = ConversationManager.__new__(ConversationManager)
        manager.core = core
        manager.session_manager = SimpleNamespace(
            delete_session=Mock(return_value=True)
        )
        manager.conversation = SimpleNamespace(session=None)
        assert manager.delete_conversation("one")
        assert core.get_rendered_prompt().text == core.system_prompt


@pytest.mark.asyncio
async def test_mismatched_and_late_callbacks_cannot_read_prompt() -> None:
    core = _core()
    conv = _conversation(core, "one")
    conv.prepare_conversation("question")
    signal = asyncio.Event()

    async def late() -> str | None:
        await signal.wait()
        return request_system_prompt(core.api_client)

    with execution_context_scope(
        ExecutionContext(session_id="one", request_id="request")
    ):
        core.set_system_prompt("private")
        packet = _packet(core, conv)
        with packet.activate(core.api_client):
            assert request_system_prompt(core.api_client) == "private"
            task = asyncio.create_task(late())
            with execution_context_scope(
                ExecutionContext(session_id="one", request_id="other")
            ):
                assert request_system_prompt(core.api_client) == core.system_prompt
            with approval_owner_scope("other"):
                assert request_system_prompt(core.api_client) == core.system_prompt
            another = SimpleNamespace(system_prompt="persona")
            assert request_system_prompt(another) == "persona"
        signal.set()
        assert await task == core.system_prompt


def test_epoch_freezes_render_and_clock_preserving_system_rows_and_native_adjacency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core = _core()
    conv = _conversation(core, "one")
    core.conversation_manager = SimpleNamespace(
        conversation=conv, current_agent_id="default"
    )
    conv.prepare_conversation("The actual user text")
    conv.add_message("system", "unrelated note", MessageCategory.SYSTEM)
    core.set_system_prompt("first")
    today = datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-6)))
    times = iter([today, today + timedelta(seconds=1)])
    capture = RuntimeEnvelope.capture
    monkeypatch.setattr(
        RuntimeEnvelope, "capture", lambda config: capture(config, now=next(times))
    )
    epoch = ContextEpoch()
    before = deepcopy(conv.session)
    packet = _packet(core, conv, epoch)
    assert conv.session == before
    first = _wire(core, packet)
    assert first[:2] == [
        {"role": "system", "content": "first"},
        {"role": "system", "content": "unrelated note"},
    ]
    assert "2026-12-31T23:59:59-06:00" in first[-1]["content"]
    assert first[-1]["content"].endswith("The actual user text")
    assert packet.prompt and not packet.prompt.runtime.diagnostics().stable
    assert packet.window and packet.window.get_token_usage()["request_overhead"] == len(
        json.dumps(first[:1])
    )
    core.set_system_prompt("second")
    conv.add_message(
        "assistant",
        "",
        metadata={
            "tool_calls": [
                {
                    "id": "a",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ]
        },
    )
    conv.add_action_result("read_file", "output", tool_call_id="a")
    second = _wire(core, _packet(core, conv, epoch))
    assert second[: len(first)] == first
    assert [row["role"] for row in second[-2:]] == ["assistant", "tool"]
    assert second[-2]["tool_calls"][0]["id"] == second[-1]["tool_call_id"] == "a"
    assert epoch.generation == 1
    conv.prepare_conversation("Next day", image_paths=["screenshot.png"])
    third = _wire(core, _packet(core, conv))
    assert third[0]["content"] == "second"
    assert "2027-01-01T00:00:00-06:00" in third[-1]["content"][0]["text"]
    assert third[-1]["content"][1:] == conv.session.messages[-1].content
    assert "runtime_facts" not in repr(conv.session.messages)


def test_explicit_persona_and_invalid_preference_do_not_change_shared_client() -> None:
    core = _core()
    conv = _conversation(core, "one")
    conv.prepare_conversation("question")
    persona = SimpleNamespace(system_prompt="isolated persona")
    packet = _packet(core, conv, agent_id="child", client=persona)
    with packet.activate(persona):
        assert request_system_prompt(persona) == "isolated persona"
        assert request_system_prompt(core.api_client) == core.system_prompt
    before = core.get_rendered_prompt()
    assert core.set_output_style("bad").startswith("Failed to set output style")
    assert core.get_rendered_prompt() == before


def test_runtime_only_emits_approved_fields_and_no_implicit_limit() -> None:
    facts = RuntimeEnvelope.capture(
        SimpleNamespace(
            provider="https://private.example/",
            model="C:/Users/secret/private-model",
            base_url="https://private.example/",
            api_key="sk-example",
            workspace_root="/home/secret",
            max_output_tokens=0,
            max_context_window_tokens=-1,
        )
    )
    assert facts.local_time.tzinfo is not None
    assert facts.operating_system and facts.architecture
    assert "private" not in facts.render()
    assert "secret" not in facts.render()
    assert "sk-" not in facts.render()
    assert "tokens" not in facts.render()
    assert "model" not in facts.render()
    with pytest.raises(ValidationError):
        RuntimeEnvelope(local_time=datetime(2026, 1, 1))
    with pytest.raises(ValidationError):
        RuntimeEnvelope(local_time=facts.local_time, api_key="secret")


@pytest.mark.asyncio
async def test_real_engine_binds_session_prompt_for_provider_attempt(
    engine_runtime: SimpleNamespace,
) -> None:
    core = _core()
    fixture = engine_runtime
    manager = fixture.engine.conversation_manager
    manager.core = core
    core.conversation_manager = manager
    fixture.api.system_prompt = core.system_prompt
    fixture.api.model_config = core.api_client.model_config
    fixture.conversation.context_window = _conversation(core, "test").context_window
    core.set_system_prompt("selected")

    async def provider(
        client: Any, messages: list[dict[str, Any]], *args: Any, **kwargs: Any
    ) -> str:
        outgoing = APIClient._prepare_messages_with_system_prompt(client, messages)
        assert outgoing[0]["content"] == "selected"
        assert outgoing[-1]["content"].endswith("question")
        assert "runtime_facts" in outgoing[-1]["content"]
        return "answer"

    fixture.provider.side_effect = provider
    result = await fixture.engine.run_single_turn("question", tools_enabled=False)
    assert result["assistant_response"] == "answer"
    assert request_system_prompt(fixture.api) == core.system_prompt
