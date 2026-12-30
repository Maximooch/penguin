"""Registered output handles cannot grant another owner or file access."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.output_handles import ToolOutputHandleStore, read_ref
from penguin.tools.process_runtime import ProcessRuntime
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from pathlib import Path


def test_unknown_paths_and_artifact_metadata_never_authorize_a_read(
    tmp_path: Path,
) -> None:
    path = tmp_path / "private.log"
    path.write_text("never visible", encoding="utf-8")
    store = ToolOutputHandleStore()
    store.register("registered", "allowed", artifact_path=str(path))
    assert store.read_ref("registered")["content"] == "allowed"
    assert "error" in store.read_ref(str(path))
    assert "error" in read_ref(str(path), grep="visible")
    manager = object.__new__(ToolManager)
    assert "error" in manager._execute_read_ref({"handle": str(path)})


def test_equal_ids_are_isolated_across_sessions_agents_and_unbound_calls() -> None:
    store = ToolOutputHandleStore()
    first = ExecutionContext(session_id="first", agent_id="one")
    other = ExecutionContext(session_id="second", agent_id="one")
    sibling = ExecutionContext(session_id="first", agent_id="two")
    with execution_context_scope(first):
        store.register("same-id", "first")
    for context in (other, sibling):
        with execution_context_scope(context):
            assert "error" in store.read_ref("same-id")
            store.register("same-id", "other")
    assert "error" in store.read_ref("same-id")
    with execution_context_scope(first):
        assert store.read_ref("same-id")["content"] == "first"
    with execution_context_scope(
        ExecutionContext(conversation_id="first", agent_id="one")
    ):
        assert store.read_ref("same-id")["content"] == "first"


def test_registered_log_requires_the_original_file_and_tracks_append(
    tmp_path: Path,
) -> None:
    store = ToolOutputHandleStore()
    path = tmp_path / "owned.log"
    owner = ("s", "agent")
    with path.open("x", encoding="utf-8") as output:
        output.write("one\n")
        state = os.fstat(output.fileno())
    store.register_process_log(
        "opaque", path=str(path), owner=owner, identity=(state.st_dev, state.st_ino)
    )
    assert "error" in store.read_ref("opaque")
    assert "error" in store.read_ref(str(path), owner=owner)
    assert store.read_ref("opaque", owner=owner)["content"] == "one\n"
    with path.open("a", encoding="utf-8") as output:
        output.write("two\n")
    assert store.read_ref("opaque", owner=owner, grep="two")["content"] == "2: two"
    path.rename(tmp_path / "original.log")
    path.write_text("unrelated replacement", encoding="utf-8")
    assert "error" in store.read_ref("opaque", owner=owner)


def test_process_poll_registers_opaque_log_for_its_actual_owner(
    tmp_path: Path,
) -> None:
    runtime = ProcessRuntime(log_dir=tmp_path)
    manager = object.__new__(ToolManager)
    owner = ExecutionContext(session_id="session", agent_id="worker")
    try:
        start = runtime.start("echo owner-output", owner=("session", "worker"))
        snapshot = runtime.poll(
            start["process_id"], max_chars=1, wait_ms=5000, wait_for_exit=True
        )
        assert snapshot["truncated"]
        handle = snapshot["ref_id"]
        assert handle != snapshot["log_path"]
        args = {"handle": handle, "session_id": "session", "agent_id": "worker"}
        assert "error" in manager._execute_read_ref(args)
        with execution_context_scope(ExecutionContext(session_id="other")):
            assert "error" in manager._execute_read_ref(args, owner.as_dict())
        with execution_context_scope(owner):
            assert "owner-output" in manager._execute_read_ref(args)["content"]
            assert "error" in read_ref(snapshot["log_path"])
        assert (
            "owner-output"
            in manager._execute_read_ref(args, owner.as_dict())["content"]
        )
    finally:
        runtime.cleanup()
