"""Reconcile actual canonical writes without ever reapplying an edit."""

from __future__ import annotations

import hashlib
import os
from typing import TYPE_CHECKING

import pytest

from penguin.project import ProjectManager
from penguin.runtime.execution import execute_attempt
from penguin.tools.editing.service import EditService
from penguin.tools.runtime import ToolCall, execute_tool_calls_serially

if TYPE_CHECKING:
    from pathlib import Path

PATCH = """*** Begin Patch
*** Update File: a.txt
@@
-before
+after
*** Add File: b.txt
+created
*** Delete File: c.txt
*** End Patch
"""


async def _interrupt_patch(root: Path) -> tuple[str, str]:
    manager = ProjectManager(root)
    task = manager.create_task("Report", "Prepare the new version")
    (root / "a.txt").write_bytes(b"before\r\n")
    (root / "c.txt").write_bytes(b"removed")
    edit = EditService(workspace_root=str(root))

    def write(_: ToolCall) -> str:
        assert edit.apply_patch(PATCH).ok
        raise ConnectionError("Receipt lost after the last write")

    async def work() -> dict[str, str]:
        await execute_tool_calls_serially(
            [ToolCall("edit", "apply_patch", PATCH, "action_xml")], write
        )
        return {"status": "completed"}

    result = await execute_attempt(manager, task, work)
    assert result["status"] == "interrupted"
    [action] = manager.runs.actions(result["run_id"])
    assert action.state == "unknown" and action.review_required
    return result["run_id"], action.operation_id


@pytest.mark.asyncio
async def test_multifile_compare_records_exact_bytes_and_only_confirms_after(
    tmp_path: Path,
) -> None:
    run_id, op = await _interrupt_patch(tmp_path)
    manager = ProjectManager(tmp_path)
    with pytest.raises(ValueError):
        manager.runs.reconcile_files(run_id, op, root=tmp_path.parent)
    with pytest.raises(ValueError):
        manager.runs.reconcile_files("another_run", op, root=tmp_path)
    observations = manager.runs.reconcile_files(run_id, op, root=tmp_path)
    assert len(observations) == 3 and all(v.state == "after" for v in observations)
    edit, created, deleted = observations
    assert edit.before == hashlib.sha256(b"before\r\n").hexdigest()
    assert edit.after == hashlib.sha256(f"after{os.linesep}".encode()).hexdigest()
    assert created.before is None and created.after
    assert deleted.before and deleted.after is None
    [action] = manager.runs.actions(run_id)
    assert action.resolution == "applied" and not action.review_required
    assert manager.runs.get(run_id).status == "interrupted"
    with pytest.raises(ValueError):
        manager.runs.reconcile_files(run_id, op, root=tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("current", ["different", "before", "directory", "symlink"])
async def test_divergent_missing_and_retargeted_paths_stay_untouched(
    tmp_path: Path, current: str
) -> None:
    run_id, op = await _interrupt_patch(tmp_path)
    manager = ProjectManager(tmp_path)
    path = tmp_path / "a.txt"
    path.unlink()
    if current == "directory":
        path.mkdir()
    elif current == "symlink":
        other = tmp_path / "private"
        other.write_text("after\n")
        try:
            path.symlink_to(other)
        except OSError:
            pytest.skip("Creating symlinks needs permission on this system")
    elif current == "before":
        path.write_bytes(b"before\r\n")
    else:
        path.write_bytes(b"user changes")
    (tmp_path / "b.txt").unlink()
    first, second, third = manager.runs.reconcile_files(run_id, op, root=tmp_path)
    assert [second.state, third.state] == ["before", "after"]
    assert manager.runs.actions(run_id)[0].review_required
    assert not (tmp_path / "b.txt").exists()
    if current == "different":
        assert first.state == "diverged" and path.read_bytes() == b"user changes"
    elif current == "before":
        assert first.state == "before" and path.read_bytes() == b"before\r\n"
    else:
        assert first.state == "unavailable" and not first.observed
