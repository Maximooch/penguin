"""Exercise the file-backed compatibility API without a global workspace."""

from __future__ import annotations

from typing import TYPE_CHECKING

from penguin.local_task import ProjectManager

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_reload_project_and_independent_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tasks retain their owner and status after a manager restart."""
    monkeypatch.setattr(ProjectManager, "EXECUTION_RECORDING_ENABLED", False)
    manager = ProjectManager(tmp_path)
    assert manager.create_project("Release", "Local smoke")["status"] == "completed"
    assert manager.create_task("Write", "Draft", "Release")["status"] == "completed"
    assert manager.create_task("Pack", "Bundle")["status"] == "completed"

    reopened = ProjectManager(tmp_path)
    assert "Project: Release" in reopened.get_task_status("Write")["result"]
    assert "Project:" not in reopened.get_task_status("Pack")["result"]
    assert reopened.complete_task("Pack")["status"] == "completed"

    final = ProjectManager(tmp_path)
    assert "Status: completed" in final.get_task_status("Pack")["result"]
    assert "Status: active" in final.get_task_status("Write")["result"]
    assert final.get_project_status("No such release")["status"] == "error"
    assert final.get_task_status("No such task")["status"] == "error"
