"""Only model-facing edits and enforced limits may rewrite the active prefix."""

from __future__ import annotations

from copy import deepcopy

from penguin.llm.model_config import ModelConfig
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem
from penguin.system.state import MessageCategory


def _conversation() -> ConversationSystem:
    manager = ContextWindowManager(
        token_counter=lambda content: len(str(content)),
        config_obj={},
        max_context_images=2,
    )
    return ConversationSystem(context_window_manager=manager)


def test_note_is_a_tail_only_within_its_current_turn() -> None:
    conversation = _conversation()
    conversation.add_message("system", "base", MessageCategory.SYSTEM)
    conversation.add_message("user", "first turn")
    conversation.add_context("project", source="AGENTS.md")
    epoch = ContextEpoch()
    first = conversation.get_formatted_messages(epoch=epoch)
    assert [m["role"] for m in first] == ["system", "system", "user"]
    conversation.add_context("later", source='a & "b"')
    second = conversation.get_formatted_messages(epoch=epoch)
    assert second[:-1] == first
    assert second[-1] == {
        "role": "system",
        "content": '<context source="a &amp; &quot;b&quot;">\nlater\n</context>',
    }
    assert epoch.generation == 1
    assert epoch.reason == "append"

    conversation.add_message("system", "revoked", MessageCategory.SYSTEM)
    rebased = conversation.get_formatted_messages(epoch=epoch)
    assert [m["content"] for m in rebased[:2]] == ["base", "revoked"]
    assert rebased[-1]["role"] == "user"
    assert epoch.generation == 2
    assert epoch.reason == "prefix_changed"
    assert conversation.get_formatted_messages() == rebased


def test_non_provider_metadata_does_not_rebase_but_source_labels_do() -> None:
    conversation = _conversation()
    context = conversation.add_context("instructions", source="initial")
    epoch = ContextEpoch()
    first = conversation.get_formatted_messages(epoch=epoch)
    context.metadata["diagnostic_id"] = "new"
    context.timestamp = "updated"
    context.tokens = 12
    conversation.session.llm_request_lifecycles.append({"request_id": "next"})
    assert conversation.get_formatted_messages(epoch=epoch) == first
    assert epoch.reason == "append"
    context.metadata["source"] = "updated"
    assert conversation.get_formatted_messages(epoch=epoch) != first
    assert epoch.reason == "source_changed"


def test_tool_repair_data_is_part_of_the_fingerprint_only_when_used() -> None:
    conversation = _conversation()
    tool = conversation.add_message(
        "tool",
        "text",
        MessageCategory.SYSTEM_OUTPUT,
        {"tool_call_id": "id"},
    )
    call = {"call_id": "id", "name": "read", "arguments": {"path": "a"}}
    conversation.session.tool_call_records.append(call)
    epoch = ContextEpoch()
    first = conversation.get_formatted_messages(epoch=epoch)
    assert first[-1]["tool_arguments"] == '{"path": "a"}'
    call["arguments"] = {"path": "b"}
    second = conversation.get_formatted_messages(epoch=epoch)
    assert second[-1]["tool_arguments"] == '{"path": "b"}'
    assert epoch.reason == "source_changed"
    tool.metadata["tool_arguments"] = '{"path": "b"}'
    call["arguments"] = {"path": "c"}
    assert conversation.get_formatted_messages(epoch=epoch) == second
    assert epoch.reason == "append"


def test_image_rebase_keeps_newest_parts_and_never_exports_removed_data() -> None:
    conversation = _conversation()

    def image(raw: str) -> dict[str, object]:
        return {"type": "image_url", "image_url": {"url": raw}}

    first = conversation.add_message(
        "user",
        [image("data:image/png;base64,private"), image("second")],
    )
    epoch = ContextEpoch()
    conversation.get_formatted_messages(epoch=epoch)
    first.timestamp = "z"
    conversation.add_message("user", [image("third")])
    original = deepcopy(conversation.session)
    packet = conversation.get_formatted_messages(epoch=epoch)
    assert epoch.reason == "image_limit"
    assert epoch.generation == 2
    assert "private" not in str(packet)
    assert "second" in str(packet)
    assert "third" in str(packet)
    assert conversation.session == original
    assert conversation.get_formatted_messages(epoch=epoch) == packet
    assert epoch.reason == "append"


def test_late_tool_result_cannot_attach_to_a_previous_user_turn() -> None:
    conversation = _conversation()
    conversation.add_message("user", "earlier")
    old = conversation.add_message("assistant", "answer")
    conversation.add_message("user", "current")
    epoch = ContextEpoch()
    first = conversation.get_formatted_messages(epoch=epoch)
    conversation.add_action_result("read", "result", tool_call_id="new")
    packet = conversation.get_formatted_messages(epoch=epoch)
    assert old.metadata == {}
    assert packet[: len(first)] == first
    assert [row["role"] for row in packet[-2:]] == ["assistant", "tool"]
    assert packet[-2]["tool_calls"][0]["id"] == packet[-1]["tool_call_id"] == "new"
    assert epoch.reason == "append"


def test_partial_native_exchange_can_be_restored_when_last_result_arrives() -> None:
    conversation = _conversation()
    conversation.add_message("user", "do both")
    conversation.add_message(
        "assistant",
        "",
        metadata={"tool_calls": [{"id": "a"}, {"id": "b"}]},
    )
    epoch = ContextEpoch()
    conversation.add_action_result("read", "first", tool_call_id="a")
    assert conversation.get_formatted_messages(epoch=epoch) == [
        {"role": "user", "content": "do both"}
    ]
    conversation.add_action_result("read", "second", tool_call_id="b")
    complete = conversation.get_formatted_messages(epoch=epoch)
    assert [row["role"] for row in complete] == ["user", "assistant", "tool", "tool"]
    assert [row["tool_call_id"] for row in complete[-2:]] == ["a", "b"]
    assert epoch.reason == "tool_group_completed"


def test_argument_cost_is_counted_and_same_size_model_switch_recounts() -> None:
    conversation = _conversation()
    conversation.add_message("user", "do it")
    conversation.add_message("assistant", "")
    conversation.add_action_result(
        "search",
        "ok",
        tool_call_id="a",
        tool_arguments='{"pattern":"' + "x" * 2000 + '"}',
    )
    manager = conversation.context_window
    manager.max_context_window_tokens = 1_000
    epoch = ContextEpoch()
    packet = conversation.get_formatted_messages(epoch=epoch)
    assert packet == [{"role": "user", "content": "do it"}]
    manager.model_config = ModelConfig(model="different", provider="test")
    conversation.get_formatted_messages(epoch=epoch)
    assert epoch.reason == "limits_changed"
