"""Lossless recovery and bounded, cache-stable model projections."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import TYPE_CHECKING, Any

import pytest

from penguin.config_context import ContextPolicy, ToolOutputPolicy
from penguin.system.context_epoch import ContextEpoch
from penguin.system.context_window import ContextWindowManager
from penguin.system.conversation import ConversationSystem
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.system.state import Message, MessageCategory, Session
from penguin.system.tool_result_compactor import ToolResultCompactor
from penguin.tools.output_artifacts import artifact_directory, restore_output_artifact
from penguin.tools.output_handles import ToolOutputHandleStore, read_ref
from penguin.tools.runtime import (
    ToolCall,
    ToolResult,
    tool_call_record_from_tool_call,
    tool_result_record_from_tool_result,
    tool_result_with_model_output_policy,
)

if TYPE_CHECKING:
    from pathlib import Path

_REF = re.compile(r"read_ref\(handle='([^']+)'\)")


def _reference(text: str) -> str:
    match = _REF.search(text)
    assert match, text
    return match[1]


def _conversation(**settings: Any) -> ConversationSystem:
    policy = ContextPolicy(tool_outputs=ToolOutputPolicy(**settings))
    manager = ContextWindowManager(token_counter=len, policy=policy, config_obj={})
    conversation = ConversationSystem(context_window_manager=manager)
    conversation.session = Session(id="session")
    conversation.add_message("user", "inspect code")
    return conversation


def _batch(
    conversation: ConversationSystem,
    values: list[str],
    *,
    prefix: str = "id",
    tool: str = "read_file",
) -> None:
    conversation.add_message("assistant", "", metadata={"tool_only_turn": True})
    for index, text in enumerate(values):
        conversation.add_action_result(
            tool,
            text,
            tool_call_id=f"{prefix}-{index}",
            tool_arguments=json.dumps({"path": f"dir/source-{index}.py"}),
        )


def _tools(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row["role"] == "tool"]


def test_digest_is_deterministic_recoverable_and_does_not_edit_history() -> None:
    conversation = _conversation(protect_recent_tokens=128, max_old_result_chars=460)
    important = "ERROR dir/work.py:42 in function resolve_input (deafbeef)"
    old = "BEGIN\n" + "x" * 3000 + f"\n{important}\n" + "y" * 3000 + "\nEND"
    _batch(conversation, [old], prefix="old")
    _batch(conversation, ["r" * 70], prefix="recent")
    _batch(conversation, ["s" * 58], prefix="last")
    original = deepcopy(conversation.session)
    epoch = ContextEpoch()
    with execution_context_scope(ExecutionContext(session_id="session")):
        packet = conversation.get_formatted_messages(epoch=epoch)
        assert conversation.get_formatted_messages() == packet
        rows = _tools(packet)
        assert [row["content"] for row in rows[1:]] == ["r" * 70, "s" * 58]
        preview = rows[0]["content"]
        assert len(preview) <= 460
        assert "BEGIN" in preview and "END" in preview
        assert important in preview
        assert "sha256=" in preview
        assert epoch.shortened_outputs == 1
        assert read_ref(_reference(preview), limit=10000)["content"] == old
    assert "error" in read_ref(_reference(preview))
    assert conversation.session == original
    assert json.loads(rows[0]["tool_arguments"]) == {"path": "dir/source-0.py"}
    assert [row["role"] for row in packet] == ["user"] + ["assistant", "tool"] * 3


def test_duplicate_observations_keep_protocol_and_only_one_excerpt() -> None:
    conversation = _conversation(protect_recent_tokens=0, max_old_result_chars=300)
    repeated = "same observation " * 100
    _batch(conversation, [repeated], prefix="first")
    _batch(conversation, [repeated], prefix="last")
    conversation.add_message("assistant", "[Empty response from model]")
    conversation.add_message("assistant", "", metadata={"tool_only_turn": True})
    rows = conversation.get_formatted_messages()
    assert [row["role"] for row in rows] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
    ]
    first, second = _tools(rows)
    assert "duplicate" in first["content"]
    assert "same observation" not in first["content"]
    assert "same observation" in second["content"]
    assert _reference(first["content"]) == _reference(second["content"])
    assert rows[1]["tool_calls"][0]["id"] == first["tool_call_id"]
    assert rows[3]["tool_calls"][0]["id"] == second["tool_call_id"]


def test_bounded_batch_protects_small_rows_and_keeps_partial_reads_recoverable() -> (
    None
):
    conversation = _conversation(max_turn_chars=700)
    values = ["ok", "a" * 2400, "b" * 2400]
    _batch(conversation, values)
    original = deepcopy(conversation.session)
    packet = conversation.get_formatted_messages()
    assistant = packet[1]
    replies = _tools(packet)
    assert [call["id"] for call in assistant["tool_calls"]] == [
        reply["tool_call_id"] for reply in replies
    ]
    assert sum(len(reply["content"]) for reply in replies) <= 700
    assert replies[0]["content"] == "ok"
    assert abs(len(replies[1]["content"]) - len(replies[2]["content"])) <= 1
    for reply, raw in zip(replies[1:], values[1:]):
        ref = _reference(reply["content"])
        recovered = read_ref(ref, owner=("session", "agent"), offset=150, limit=80)
        assert recovered["content"] == raw[150:230]
    assert conversation.session == original


def test_tiny_batch_budget_has_one_ordered_recovery_manifest() -> None:
    conversation = _conversation(max_turn_chars=128)
    values = [str(i) * 300 for i in range(10)]
    _batch(conversation, values)
    replies = _tools(conversation.get_formatted_messages())
    assert len(replies) == len(values)
    assert sum(len(row["content"]) for row in replies) <= 128
    ref = _reference(replies[0]["content"])
    payload = read_ref(ref, owner=("session", "agent"), limit=32000)
    entries = [json.loads(line) for line in payload["content"].splitlines()]
    assert [entry["call"] for entry in entries] == [
        row["tool_call_id"] for row in replies
    ]
    assert [entry["output"] for entry in entries] == values


def test_active_prefix_is_frozen_until_a_new_epoch() -> None:
    conversation = _conversation(
        protect_recent_tokens=1400, max_old_result_chars=200, max_turn_chars=600
    )
    epoch = ContextEpoch()
    _batch(conversation, ["A" * 1300], prefix="first")
    initial = conversation.get_formatted_messages(epoch=epoch)
    assert len(initial[-1]["content"]) == 600
    _batch(conversation, ["B" * 1000], prefix="second")
    active = conversation.get_formatted_messages(epoch=epoch)
    assert active[: len(initial)] == initial
    assert len(active[-1]["content"]) == 600
    next_turn = conversation.get_formatted_messages()
    assert len(_tools(next_turn)[0]["content"]) == 200
    assert _tools(next_turn)[-1]["content"] == active[-1]["content"]
    assert epoch.reason == "append"


@pytest.mark.parametrize("policy", ["artifact_only", "placeholder"])
def test_artifact_only_modes_never_inline_historical_content(policy: str) -> None:
    conversation = _conversation(old_result_policy=policy, protect_recent_tokens=0)
    _batch(conversation, ["small", "sensitive" * 800])
    for row in _tools(conversation.get_formatted_messages()):
        assert "small" not in row["content"]
        assert "sensitive" not in row["content"]
        assert _reference(row["content"])


def test_recent_tail_can_borrow_output_space_but_never_break_the_hard_limit() -> None:
    conversation = _conversation(protect_recent_tokens=6000)
    _batch(conversation, ["x" * 5000])
    epoch = ContextEpoch()
    packet = conversation.get_formatted_messages(epoch=epoch)
    assert _tools(packet)[0]["content"] == "x" * 5000
    manager = conversation.context_window
    manager.max_context_window_tokens = 4000
    manager._initialize_token_budgets()
    packet = conversation.get_formatted_messages(epoch=epoch)
    assert packet == [{"role": "user", "content": "inspect code"}]
    assert sum(m.tokens for m in epoch.selected_messages) <= 4000


def test_read_ref_slices_are_never_wrapped_in_nested_handles() -> None:
    conversation = _conversation(max_turn_chars=128)
    _batch(conversation, ["X" * 2000], tool="read_ref")
    [row] = _tools(conversation.get_formatted_messages())
    assert len(row["content"]) <= 128
    assert "Repeat read_ref" in row["content"]
    assert not _REF.search(row["content"])


@pytest.mark.parametrize("count", [1, 2, 3, 5, 12])
def test_allocation_boundaries_never_exceed_the_batch_limit(count: int) -> None:
    session = Session(id="s")
    store = ToolOutputHandleStore()
    raw = [
        Message(
            role="tool",
            category=MessageCategory.SYSTEM_OUTPUT,
            content="start\n" + "x" * (500 + i) + "\nerror\n" + "z" * 500,
            metadata={"tool_call_id": str(i), "action_type": "read_file"},
        )
        for i in range(count)
    ]
    for cap in (*range(128, 280), 300, 512, 768, 1024, 2048):
        rows = deepcopy(raw)
        compactor = ToolResultCompactor(
            session, ToolOutputPolicy(max_turn_chars=cap), len, store=store
        )
        compactor.apply(rows, historical=False)
        assert sum(len(row.content) for row in rows) <= cap
        assert len(rows) == count
        assert [row.id for row in rows] == [row.id for row in raw]


def test_archival_preserves_large_historical_results() -> None:
    manager = ContextWindowManager(
        config_obj={"model": {"context_window": 1_000_000}},
        policy=ContextPolicy(strategy="archival"),
        token_counter=len,
    )
    conversation = ConversationSystem(context_window_manager=manager)
    _batch(conversation, ["x" * 40_000])
    [row] = _tools(conversation.get_formatted_messages())
    assert row["content"] == "x" * 40_000


def test_canonical_artifact_survives_preview_persistence_and_store_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = artifact_directory(tmp_path, "session")
    conversation = _conversation(protect_recent_tokens=0, max_old_result_chars=220)
    conversation.context_window.artifact_dir = directory
    raw = "start\r\n" + "a" * 3000 + "\nend"
    call = ToolCall(id="call_123", name="read_file", arguments="{}", source="responses")
    full = ToolResult(call_id=call.id, name=call.name, output=raw, status="completed")
    result = tool_result_with_model_output_policy(
        full, max_chars=600, artifact_dir=directory
    )
    record = tool_result_record_from_tool_result(result, tool_call=call).to_dict()
    conversation.session.add_tool_call_record(tool_call_record_from_tool_call(call))
    conversation.session.add_tool_result_record(record)
    conversation.add_message("assistant", "")
    conversation.add_action_result(call.name, result.output, tool_call_id=call.id)
    assert conversation.session.tool_result_records == [record]
    assert conversation.session.tool_call_records[0]["source"] == "responses"
    fresh = ToolOutputHandleStore()
    monkeypatch.setattr(
        "penguin.system.tool_result_compactor.get_default_output_handle_store",
        lambda: fresh,
    )
    [reply] = _tools(conversation.get_formatted_messages())
    recovered = fresh.read_ref(_reference(reply["content"]), owner=("session", "agent"))
    assert recovered["content"] == raw
    assert "saved preview only" not in reply["content"]
    assert "error" in fresh.read_ref(
        _reference(reply["content"]), owner=("other", "agent")
    )


def test_imported_artifact_path_and_modified_bytes_are_never_trusted(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "unrelated.txt"
    outside.write_text("private", encoding="utf-8")
    directory = artifact_directory(tmp_path, "session")
    full = ToolResult(
        call_id="id", name="read_file", output="private", status="completed"
    )
    record = {"output_hash": full.output_hash, "artifact_path": str(outside)}
    options = {
        "owner": ("session", "agent"),
        "directory": directory,
        "store": ToolOutputHandleStore(),
    }
    assert restore_output_artifact(record, **options) is None
    result = tool_result_with_model_output_policy(
        full, max_chars=2, artifact_dir=directory
    )
    assert result.artifact_path
    [artifact] = list(directory.iterdir())
    artifact.write_text("changed", encoding="utf-8")
    assert restore_output_artifact(record, **options) is None


def test_legacy_windows_artifact_is_verified_before_registration(
    tmp_path: Path,
) -> None:
    legacy = tmp_path / "tool-output-call_123.txt"
    legacy.write_bytes(b"alpha\r\nbeta\r\n")
    full = ToolResult(
        call_id="call_123", name="read_file", output="alpha\nbeta\n", status="completed"
    )
    record = {
        "call_id": full.call_id,
        "output_hash": full.output_hash,
        "artifact_path": str(legacy),
    }
    store = ToolOutputHandleStore()
    owner = ("session", "agent")
    ref = restore_output_artifact(record, directory=tmp_path, owner=owner, store=store)
    assert ref and store.read_ref(ref, owner=owner)["content"] == full.output
