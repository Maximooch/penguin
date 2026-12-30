"""Canonical edit output survives tool scheduling, replay and failure recovery."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

import pytest

from penguin.engine import LoopState
from penguin.system.state import Session
from penguin.tools.core.support import generate_diff_patch
from penguin.tools.editing.service import EditService
from penguin.tools.editing.transaction import EditCommitError, StaleEditError
from penguin.tools.runtime import (
    ToolCall,
    ToolExecutionPolicy,
    ToolResult,
    execute_tool_calls_serially,
    legacy_action_result_from_tool_result,
    tool_result_from_action_result,
    tool_result_record_from_tool_result,
    tool_results_loop_identity,
)
from penguin.tools.tool_manager import ToolManager
from tests.test_engine_task_finish_contract import _ScriptedTaskEngine

if TYPE_CHECKING:
    from pathlib import Path


def _digest(before: str, after: str, path: str) -> str:
    return hashlib.sha256(generate_diff_patch(before, after, path).encode()).hexdigest()


def test_patch_has_per_file_hashes_and_totals_without_counting_headers(
    tmp_path: Path,
) -> None:
    (tmp_path / "old.txt").write_bytes(b"--old\n")
    (tmp_path / "delete.txt").write_bytes(b"remove")
    result = EditService(str(tmp_path)).apply_patch(
        """*** Begin Patch
*** Update File: old.txt
@@
---old
+++new
*** Delete File: delete.txt
*** Add File: new.txt
+new
*** End Patch
"""
    )
    assert result.ok
    payload = json.loads(result.render_legacy_output())
    expected = {
        "old.txt": _digest("--old\n", "++new\n", "old.txt"),
        "delete.txt": _digest("remove", "", "delete.txt"),
        "new.txt": _digest("", "new\n", "new.txt"),
    }
    assert payload["changed_files"] == list(expected)
    assert payload["diff_hashes"] == expected
    assert payload["diff_summary"] == {"files": 3, "additions": 2, "deletions": 2}
    assert payload["failure_reason"] is None
    assert result.to_dict()["diff_hashes"] == expected
    replay = tool_result_from_action_result({"action": "apply_patch", **payload})
    assert replay.edit == result.edit
    assert json.loads(replay.output)["changed_files"] == list(expected)


def test_identity_write_and_empty_file_creation_are_distinct(tmp_path: Path) -> None:
    service = EditService(str(tmp_path))
    created = service.write_file("empty", "")
    assert created.ok and created.edit.changed_files == ("empty",)
    assert created.edit.diff_hashes == {"empty": hashlib.sha256(b"").hexdigest()}
    same = service.write_file("empty", "")
    assert same.ok and not same.edit.changed_files
    assert same.edit.diff_hashes == {}


@pytest.mark.asyncio
async def test_real_dispatch_preserves_metadata_before_output_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(root))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "project")
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    manager = ToolManager({}, lambda *_a: None, fast_startup=True)
    target = root / "test.txt"
    target.write_bytes(b"original\n")
    text = "private-new-line\n" * 120
    call = ToolCall(
        "change",
        "edit_file",
        {"path": "test.txt", "old_string": "original\n", "new_string": text},
        "responses",
    )
    [reply] = await execute_tool_calls_serially(
        [call],
        lambda item: manager.execute_tool_async(item.name, item.arguments),
        policy=ToolExecutionPolicy(max_output_chars=180, artifact_dir=tmp_path / "out"),
    )
    assert reply.status == "completed", reply.output
    assert reply.truncated and len(reply.output) <= 180
    assert target.read_bytes() == text.encode()
    assert reply.edit.changed_files == ("test.txt",)
    expected = {"test.txt": _digest("original\n", text, "test.txt")}
    assert reply.edit.diff_hashes == expected
    assert reply.structured_output["changed_files"] == ["test.txt"]
    assert reply.structured_output["diff_hashes"] == expected
    assert "diff" not in reply.structured_output
    replayed = tool_result_from_action_result(
        legacy_action_result_from_tool_result(reply)
    )
    assert replayed.edit == reply.edit
    record = tool_result_record_from_tool_result(reply, tool_call=call)
    session = Session()
    session.add_tool_result_record(record)
    stored = Session.from_dict(session.to_dict()).tool_result_records[0]
    assert stored["diff_hashes"] == expected
    assert stored["diff_summary"] == {"files": 1, "additions": 120, "deletions": 1}
    assert stored["changed_files"] == ["test.txt"]
    assert stored["truncated"] is True and stored["output_hash"] == reply.output_hash
    assert "private-new-line" not in json.dumps(stored)


@pytest.mark.parametrize(
    "tool,reason",
    [
        ("edit_file", "old_string_not_found"),
        ("edit_file", "ambiguous_match"),
        ("apply_patch", "missing_context"),
        ("apply_patch", "ambiguous_context"),
        ("edit_file", "markdown_validation"),
    ],
)
def test_failures_have_no_committed_files_and_can_be_corrected(
    tmp_path: Path, tool: str, reason: str
) -> None:
    path = tmp_path / "notes.md"
    path.write_bytes(b"one\ntwo\ntwo\n")
    service = EditService(str(tmp_path))
    if tool == "apply_patch":
        old = "gone" if reason == "missing_context" else "two"
        attempt = service.apply_patch(
            "*** Begin Patch\n*** Update File: notes.md\n@@\n"
            f"-{old}\n+new\n*** End Patch\n"
        )
    elif reason == "markdown_validation":
        attempt = service.edit_file("notes.md", "one", "\x60\x60\x60python")
    else:
        old = "gone" if reason == "old_string_not_found" else "two"
        attempt = service.edit_file("notes.md", old, "new")
    assert not attempt.ok and attempt.edit.failure_reason == reason
    assert path.read_bytes() == b"one\ntwo\ntwo\n"
    action = {"action": tool, "result": attempt.render_legacy_output()}
    reply = tool_result_from_action_result(action)
    assert reply.status == "error"
    assert reply.structured_output["failure_reason"] == reason
    record = tool_result_record_from_tool_result(reply).to_dict()
    assert record["failure_reason"] == reason
    assert record["changed_files"] == [] and record["diff_hashes"] == {}
    for result in (reply, legacy_action_result_from_tool_result(reply)):
        state = LoopState()
        for _ in range(6):
            assert state.check_empty_tool_only("", [result]) == (False, None)


@pytest.mark.parametrize("partial", [True, False])
def test_rollback_failure_never_receives_the_stale_file_exemption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    path = tmp_path / "one"
    path.write_bytes(b"old")

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise EditCommitError(
            StaleEditError(path), published=1, unrestored=(path,) if partial else ()
        )

    monkeypatch.setattr("penguin.tools.editing.service.commit_changes", fail)
    result = EditService(str(tmp_path)).edit_file("one", "old", "new")
    assert not result.ok
    assert result.edit.failure_reason == (
        "rollback_incomplete" if partial else "stale_file"
    )
    reply = tool_result_from_action_result(
        {"action": "edit_file", "result": result.render_legacy_output()}
    )
    state = LoopState()
    for _ in range(3):
        stop, _ = state.check_empty_tool_only("", [reply])
    assert stop is partial


@pytest.mark.parametrize(
    "action",
    [
        {"action": "edit_file", "status": "error", "result": "permission denied"},
        {
            "action": "edit_file",
            "status": "cancelled",
            "failure_reason": "missing_context",
        },
        {
            "action": "apply_patch",
            "status": "completed",
            "failure_reason": "stale_file",
        },
        {"action": "apply_patch", "status": "error", "failure_reason": "timeout"},
        {"action": "read_file", "status": "error", "failure_reason": "missing_context"},
        {
            "action": "edit_file",
            "status": "error",
            "tool_arguments": {"failure_reason": "ambiguous_match"},
        },
    ],
)
def test_other_failures_and_mixed_batches_remain_guarded(
    action: dict[str, Any],
) -> None:
    edit = {
        "action": "edit_file",
        "status": "error",
        "failure_reason": "ambiguous_match",
    }
    for batch in ([action], [action, edit]):
        state = LoopState()
        for _ in range(3):
            stop, reason = state.check_empty_tool_only("", batch)
        assert stop and reason == "repeated_empty_tool_only_iterations"


def test_reading_json_does_not_invent_edit_metadata() -> None:
    content = json.dumps({"success": False, "failure_reason": "missing_context"})
    result = ToolResult("id", "read_file", "completed", content)
    assert result.edit is None and result.status == "completed"
    assert (
        "failure_reason"
        not in tool_results_loop_identity([result]).entries[0]["fields"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["", "I will retry the edit."])
async def test_correctable_failure_remains_a_tool_result_through_engine(
    tmp_path: Path, response: str
) -> None:
    (tmp_path / "a.txt").write_bytes(b"original")
    service = EditService(str(tmp_path))
    failure = service.edit_file("a.txt", "stale", "replacement")
    action = {
        "action": "edit_file",
        "result": failure.render_legacy_output(),
        "status": "error",
    }
    engine = _ScriptedTaskEngine(
        [{"assistant_response": response, "action_results": [action]} for _ in range(5)]
        + [{"assistant_response": "I need fresh file contents.", "action_results": []}]
    )
    result = await engine.run_response("Work", streaming=False, max_iterations=9)
    assert result["status"] == "completed"
    assert engine.provider_calls == 6
    assert not any(
        item.metadata.get("type") == "tool_loop_recovery"
        for item in engine.test_conversation_manager.get_current_session().messages
    )
