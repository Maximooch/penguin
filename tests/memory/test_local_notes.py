"""User-editable local notes obey approval, scope and durable edit boundaries."""

from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from penguin.memory import local_store
from penguin.memory.declarative_memory import DeclarativeMemory
from penguin.memory.local_notes import LocalNotes, workspace_notes
from penguin.memory.summary_notes import SummaryNotes
from penguin.security.approval_owner import approval_owner_scope
from penguin.security.permission_engine import PermissionResult
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.dispatch_authorization import prepare_tool_call
from penguin.tools.memory_tools import write_note
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

_NAMES = ("add_declarative_note", "add_summary_note")
_TEXT = "private note body"


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ToolManager:
    for key in ("PENGUIN_WORKSPACE", "PENGUIN_PROJECT_ROOT", "PENGUIN_CWD"):
        monkeypatch.setenv(key, str(tmp_path))
    instance = ToolManager(
        {"workspace_path": str(tmp_path)}, lambda *_: None, fast_startup=True
    )
    instance.check_tool_permission = Mock(return_value=(PermissionResult.ALLOW, "test"))
    return instance


def test_read_does_not_create_data_and_id_tracks_exact_visible_content(
    tmp_path: Path,
) -> None:
    assert workspace_notes(tmp_path) == ()
    assert not (tmp_path / "notes").exists()
    first = LocalNotes.for_workspace(tmp_path, "declarative")
    assert first.add("kind", "remember this")
    assert not first.add("kind", "remember this")
    (one,) = workspace_notes(tmp_path)
    assert len(one.id) == 64
    first.path.write_text(
        "# my edits\n- category: kind\n  content: remember this\n", encoding="utf-8"
    )
    assert workspace_notes(tmp_path) == (one,)
    assert first.add("kind", "δ one")
    assert first.path.read_text(encoding="utf-8").startswith("# my edits\n")
    second = LocalNotes.for_workspace(tmp_path, "summary")
    assert second.add("kind", "remember this")
    entries = workspace_notes(tmp_path)
    assert len({row.id for row in entries}) == 3
    assert entries[0].id == one.id
    assert entries[-1].id != one.id
    assert "remember" not in repr(entries)
    first.path.write_text("- category: kind\n  content: changed\n", encoding="utf-8")
    assert one.id not in {entry.id for entry in workspace_notes(tmp_path)}


@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.asyncio
async def test_write_uses_current_workspace_and_never_logs_contents(
    manager: ToolManager, tmp_path: Path, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    args = {"category": "private-category", "content": _TEXT}
    with caplog.at_level(logging.DEBUG):
        result = manager.execute_tool(name, args)
        assert result == "Note saved."
        manager.on_runtime_config_change("workspace_root", str(other))
        assert (
            await manager.execute_tool_async(name, {**args, "content": _TEXT + " two"})
            == "Note saved."
        )
    assert _TEXT not in caplog.text
    assert "private-category" not in caplog.text
    assert [row.content for row in workspace_notes(tmp_path)] == [_TEXT]
    assert [row.content for row in workspace_notes(other)] == [_TEXT + " two"]


@pytest.mark.parametrize("name", _NAMES)
def test_approved_write_cannot_be_redirected(
    manager: ToolManager, tmp_path: Path, name: str
) -> None:
    request = prepare_tool_call(
        manager,
        name,
        {"category": "x", "content": _TEXT, "_note_workspace": "untrusted"},
        {},
    )
    assert not isinstance(request, str)
    assert request.arguments["_note_workspace"] == str(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    manager.workspace_root = str(other)
    with pytest.raises(PermissionError):
        write_note(manager, name, request.arguments, request.context)
    assert not (other / "notes").exists()
    assert not (tmp_path / "notes").exists()


@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.parametrize("restriction", ["tenant", "worker", "disabled", "directory"])
def test_only_default_local_user_can_edit_shared_yaml(
    manager: ToolManager, tmp_path: Path, name: str, restriction: str
) -> None:
    context = ExecutionContext(
        agent_id="worker" if restriction == "worker" else "default",
        allowed_roots=() if restriction == "directory" else None,
    )
    if restriction == "disabled":
        manager.config["memory"] = {"enabled": False}
    with (
        execution_context_scope(context),
        approval_owner_scope("authenticated" if restriction == "tenant" else None),
    ):
        assert name not in {row["name"] for row in manager.get_local_tools()}
        assert "permission_denied" in str(
            manager.execute_tool(name, {"category": "x", "content": _TEXT})
        )
        with pytest.raises(PermissionError):
            getattr(manager, name)("x", _TEXT)
    assert not (tmp_path / "notes").exists()


@pytest.mark.parametrize(
    "invalid",
    [
        "- category: x\n  content: private note body\n  content: second\n",
        "- category: x\n  content: [private note body]\n",
        "- category: x\n  content: &s private note body\n- *s\n",
        "- category: x\n  content: !object secret\n",
        "- category: x\n  content: [private note body\n",
        "- category: x\n  content: " + "x" * 8193,
    ],
)
def test_malformed_yaml_is_never_overwritten_or_quoted(
    tmp_path: Path, invalid: str
) -> None:
    notes = LocalNotes.for_workspace(tmp_path, "summary")
    notes.path.parent.mkdir()
    notes.path.write_text(invalid, encoding="utf-8")
    with pytest.raises(ValueError) as caught:
        notes.add("kind", "new note")
    assert _TEXT not in str(caught.value)
    assert notes.path.read_text(encoding="utf-8") == invalid


def test_hard_links_and_replaced_note_directories_are_rejected(
    tmp_path: Path,
) -> None:
    private = tmp_path / "private"
    private.mkdir()
    source = private / "declarative_notes.yml"
    source.write_text("- category: x\n  content: secret\n", encoding="utf-8")
    notes = LocalNotes.for_workspace(tmp_path, "declarative")
    notes.path.parent.mkdir()
    os.link(source, notes.path)
    with pytest.raises(OSError):
        notes.read()
    with pytest.raises(OSError):
        notes.add("kind", "new note")
    notes.path.unlink()
    assert len(LocalNotes("declarative", source).read()) == 1
    notes.path.parent.rename(tmp_path / "original")
    try:
        notes.path.parent.symlink_to(private, target_is_directory=True)
    except OSError:
        pytest.skip("Host does not support directory links")
    with pytest.raises(OSError):
        notes.read()
    with pytest.raises(OSError):
        notes.add("kind", "new note")
    assert not list(private.glob("*.lock"))


def test_locked_appends_and_bulk_replacements_preserve_other_edits(
    tmp_path: Path,
) -> None:
    notes = LocalNotes.for_workspace(tmp_path, "declarative")
    stale = DeclarativeMemory(str(notes.path))
    with ThreadPoolExecutor(max_workers=5) as pool:
        assert all(pool.map(lambda i: notes.add("x", str(i)), range(12)))
    assert {row["content"] for row in notes.read()} == {str(i) for i in range(12)}
    with pytest.raises(ValueError, match="Reload"):
        stale.clear_notes()
    assert len(stale.get_notes()) == 12
    stale.clear_notes()
    assert not notes.read()
    summary = SummaryNotes(str(tmp_path / "notes" / "summary_notes.yml"))
    summary.add_summary("x", "saved")
    summary.add_summary("x", "saved")
    assert len(summary.get_summaries()) == 1
    assert "timestamp" in summary.get_summaries()[0]


def test_failing_replacement_preserves_old_file_and_cleans_staging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = LocalNotes.for_workspace(tmp_path, "declarative")
    notes.add("kind", "first")

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk failure")

    if os.name == "nt":
        monkeypatch.setattr(local_store, "replace_file", fail)
    else:
        monkeypatch.setattr(local_store.os, "replace", fail)
    with pytest.raises(OSError, match="disk failure"):
        notes.add("kind", "second")
    assert len(notes.read()) == 1
    assert not list(notes.path.parent.glob("*.tmp"))
