"""Editor snapshots come from committed images, never an extra file read."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("acp")
from acp.helpers import text_block
from test_acp_sessions import PersistentCore

from penguin.integrations.acp.server import PenguinACPAgent
from penguin.system.execution_context import get_current_execution_context
from penguin.tools.editing.creation import create_text_file
from penguin.tools.editing.observation import capture_edits
from penguin.tools.editing.service import EditService
from penguin.tools.editing.transaction import EditCommitError, FileSnapshot
from penguin.tools.tool_manager import ToolManager
from penguin.utils.parser import ActionExecutor, ActionType, CodeActAction

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [True, False])
async def test_legacy_action_reports_actual_crlf_images_only_after_commit(
    tmp_path: Path, matches: bool
) -> None:
    target = tmp_path / "old.txt"
    target.write_bytes(b"before\r\n")
    core = PersistentCore(tmp_path / "sessions")
    core.tool_manager = ToolManager(
        {"workspace_path": str(tmp_path)}, lambda *_: None, fast_startup=True
    )
    agent = PenguinACPAgent(core, allowed_roots=(tmp_path,))
    connection = AsyncMock()
    agent.on_connect(connection)
    event_ids = []

    async def emit(kind: str, data: dict[str, Any]) -> None:
        if kind == "action":
            event_ids.append(data["id"])
        assert kind != "file_edit"
        context = get_current_execution_context()
        await core.event_bus.emit(kind, {**data, "session_id": context.session_id})

    async def process(*args: Any, **kwargs: Any) -> dict[str, str]:
        executor = ActionExecutor(
            tool_manager=core.tool_manager,
            task_manager=SimpleNamespace(),
            ui_event_callback=emit,
        )
        result = await executor.execute_action(
            CodeActAction(
                ActionType.EDIT_FILE,
                {
                    "path": str(target),
                    "old_string": "before" if matches else "missing",
                    "new_string": "after",
                },
            )
        )
        return {"assistant_response": str(result)}

    core.process = process
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        await agent.prompt(sid, [text_block("edit")])
        images = [
            (update.tool_call_id, content)
            for call in connection.session_update.call_args_list
            for update in [call.kwargs["update"]]
            for content in getattr(update, "content", []) or []
            if getattr(content, "type", None) == "diff"
        ]
        if matches:
            assert target.read_bytes() == b"after\r\n"
            assert images and {key for key, _ in images} == set(event_ids)
            assert images[-1][1].old_text == "before\r\n"
            assert images[-1][1].new_text == "after\r\n"
        else:
            assert target.read_bytes() == b"before\r\n"
            assert images == []
    finally:
        await agent.aclose()


@pytest.mark.asyncio
async def test_native_create_emits_only_new_image_and_refuses_overwrite(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from penguin.system.execution_context import execution_context_scope

    manager = ToolManager(
        {"workspace_path": str(tmp_path)}, lambda *_: None, fast_startup=True
    )
    core = PersistentCore(tmp_path / "sessions")
    manager._core = core
    core.tool_manager = manager
    core.emit_ui_event = core.event_bus.emit
    agent = PenguinACPAgent(core, allowed_roots=(tmp_path,))
    connection = AsyncMock()
    agent.on_connect(connection)
    target = tmp_path / "sub" / "new.txt"
    replies = []

    async def process(*args: Any, **kwargs: Any) -> dict[str, str]:
        for index in range(2):
            context = replace(
                get_current_execution_context(), tool_call_id=f"create-{index}"
            )
            with execution_context_scope(context):
                response = await manager.execute_tool_async(
                    "create_file", {"path": str(target), "content": f"initial {index}"}
                )
                replies.append(str(response))
                await core.emit_ui_event(
                    "action_result",
                    {
                        "session_id": context.session_id,
                        "id": context.tool_call_id,
                        "status": "completed" if index == 0 else "error",
                        "result": response,
                    },
                )
        return {"assistant_response": "done"}

    core.process = process
    try:
        sid = (await agent.new_session(str(tmp_path))).session_id
        await agent.prompt(sid, [text_block("create")])
        images = [
            (update.tool_call_id, content)
            for call in connection.session_update.call_args_list
            for update in [call.kwargs["update"]]
            for content in getattr(update, "content", []) or []
            if getattr(content, "type", None) == "diff"
        ]
        assert target.read_bytes() == b"initial 0"
        assert "already exists" in replies[1]
        assert images and {key for key, _ in images} == {"create-0"}
        assert images[-1][1].old_text is None and images[-1][1].new_text == "initial 0"
    finally:
        await agent.aclose()


def test_create_race_does_not_read_or_overwrite_the_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "new.txt"
    calls = 0

    def resolve() -> Path:
        nonlocal calls
        calls += 1
        if calls == 2:
            target.write_bytes(b"competitor")
        return target

    def reject(path: Path) -> None:
        pytest.fail(f"Unexpected preimage read of {path}")

    monkeypatch.setattr(FileSnapshot, "read", staticmethod(reject))
    with capture_edits() as edits, pytest.raises(EditCommitError):
        create_text_file(resolve, "mine")
    assert target.read_bytes() == b"competitor" and edits == []


def test_aggregate_limit_never_turns_a_prefix_into_a_full_file(tmp_path: Path) -> None:
    service = EditService(str(tmp_path))
    with capture_edits() as edits:
        for index in range(19):
            assert service.write_file(str(index), "x" * 100_000, backup=False).ok
    assert len(edits) == 16
    assert [len(item["new_text"]) for item in edits if "new_text" in item] == [
        100_000,
        100_000,
    ]
    assert all(item["omitted"] for item in edits[2:])
    assert edits[-1]["additional_omitted"] == 3
