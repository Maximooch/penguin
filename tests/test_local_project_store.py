"""Exercise the file-backed compatibility API without a global workspace."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from penguin.local_task import ProjectManager

if TYPE_CHECKING:
    from pathlib import Path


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


def test_completion_write_failure_rolls_back_the_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure leaves history and status unchanged on disk and in memory."""
    from penguin.local_task import manager as local

    monkeypatch.setattr(ProjectManager, "EXECUTION_RECORDING_ENABLED", False)
    manager = ProjectManager(tmp_path)
    manager.create_project("Release", "Run checks")
    manager.create_task("Draft", "Prepare", "Release")
    manager.create_task("Review", "Review", "Release")
    before = manager.data_file.read_bytes()
    tasks = list(manager.get_project("Release").tasks.values())
    assert len(tasks) == 2
    original = [manager._task_to_dict(task) for task in tasks]

    def fail(target: Path, text: str) -> None:
        raise OSError("simulated storage failure")

    with monkeypatch.context() as patch:
        patch.setattr(local, "atomic_write_text", fail)
        with pytest.raises(OSError, match="simulated"):
            manager.complete("Release")

    assert manager.data_file.read_bytes() == before
    assert [manager._task_to_dict(task) for task in tasks] == original
    manager.complete("Release")
    assert all(task.status == "completed" for task in tasks)
    assert all(len(task.transition_history) == 1 for task in tasks)
