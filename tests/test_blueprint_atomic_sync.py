"""Blueprint graph resolution and publication share a project snapshot."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

if TYPE_CHECKING:
    import sqlite3
    from pathlib import Path

from penguin.project.exceptions import DependencyError, StorageError, ValidationError
from penguin.project.manager import ProjectManager
from penguin.project.models import (
    Blueprint,
    BlueprintItem,
    DependencyPolicy,
    Task,
    TaskDependency,
    TaskStatus,
)


def _item(name: str, *dependencies: str) -> BlueprintItem:
    return BlueprintItem(
        id=name, title=name, description=name, depends_on=list(dependencies)
    )


def _plan(*items: BlueprintItem) -> Blueprint:
    return Blueprint(title="Example", project_key="X", items=list(items))


def _tasks(manager: ProjectManager, project_id: str) -> dict[str, Task]:
    return {task.blueprint_id: task for task in manager.list_tasks(project_id)}


def test_mixed_policies_survive_reload_and_only_override_the_named_edge(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    dependent = BlueprintItem(
        id="D",
        title="All three",
        description="Wait for all three",
        depends_on=["A", "B", "A"],
        dependency_specs=[
            TaskDependency("B", DependencyPolicy.REVIEW_READY_OK),
            TaskDependency("C", DependencyPolicy.ARTIFACT_READY, "binary"),
        ],
    )
    assert dependent.depends_on == ["A", "B", "C"]
    assert BlueprintItem.from_dict(dependent.to_dict()) == dependent
    # Author order does not constrain the graph order.
    plan = _plan(dependent, _item("A"), _item("B"), _item("C"))
    project_id = manager.sync_blueprint(plan)["project_id"]
    restarted = ProjectManager(tmp_path)
    tasks = _tasks(restarted, project_id)
    assert tasks["D"].dependencies == [tasks[key].id for key in "ABC"]
    assert tasks["D"].dependency_specs == [
        TaskDependency(tasks["A"].id),
        TaskDependency(tasks["B"].id, DependencyPolicy.REVIEW_READY_OK),
        TaskDependency(tasks["C"].id, DependencyPolicy.ARTIFACT_READY, "binary"),
    ]
    assert {t.blueprint_id for t in restarted.get_ready_tasks(project_id)} == set("ABC")
    assert restarted.claim_task(tasks["D"].id, owner="worker") is None
    prior = tasks["D"].updated_at
    replay = restarted.sync_blueprint(plan, project_id)
    assert not replay["updated"] and not replay["created"]
    assert set(replay["skipped"]) == set("ABCD")
    assert _tasks(manager, project_id)["D"].updated_at == prior


@pytest.mark.parametrize(
    ("plan", "expected"),
    [
        (_plan(_item("A", "missing")), DependencyError),
        (_plan(_item("A", "B"), _item("B", "A")), DependencyError),
        (_plan(_item("A"), _item("A")), ValidationError),
        (_plan(_item("A", "A")), DependencyError),
        (_plan(_item("A:review_ready_ok")), ValidationError),
    ],
)
def test_invalid_plan_leaves_no_project_or_directory(
    tmp_path: Path, plan: Blueprint, expected: type[Exception]
) -> None:
    manager = ProjectManager(tmp_path)
    manager._publish_event = Mock()
    with pytest.raises(expected):
        manager.sync_blueprint(plan)
    assert not manager.list_projects()
    assert not manager.list_tasks()
    assert not list((manager.artifact_root / "projects").glob("*"))
    manager._publish_event.assert_not_called()


@pytest.mark.parametrize(
    "edges",
    [
        [TaskDependency("B"), TaskDependency("B", DependencyPolicy.REVIEW_READY_OK)],
        [TaskDependency("B", DependencyPolicy.ARTIFACT_READY, "  ")],
        [TaskDependency("B", DependencyPolicy.COMPLETION_REQUIRED, "key")],
    ],
)
def test_invalid_mutation_cannot_change_an_existing_graph(
    tmp_path: Path, edges: list[TaskDependency]
) -> None:
    manager = ProjectManager(tmp_path)
    project_id = manager.sync_blueprint(_plan(_item("A"), _item("B")))["project_id"]
    before = _tasks(manager, project_id)
    changed = _item("A")
    changed.dependency_specs = edges
    with pytest.raises(ValidationError):
        manager.sync_blueprint(_plan(_item("C"), changed), project_id)
    assert _tasks(manager, project_id) == before


def test_partial_sync_options_preserve_dependencies_and_reject_missing_nodes(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    project_id = manager.sync_blueprint(_plan(_item("A"), _item("B", "A")))[
        "project_id"
    ]
    before = _tasks(manager, project_id)
    change = _item("B", "C")
    change.title = "new"
    plan = _plan(change, _item("C"))
    with pytest.raises(DependencyError, match="missing task"):
        manager.sync_blueprint(plan, project_id, create_missing=False)
    assert _tasks(manager, project_id) == before
    result = manager.sync_blueprint(plan, project_id, update_existing=False)
    assert result["skipped"] == ["B"]
    assert result["created"] == ["C"]
    assert _tasks(manager, project_id)["B"] == before["B"]
    with pytest.raises(DependencyError, match="cycle"):
        manager.sync_blueprint(_plan(_item("A", "B")), project_id)
    assert _tasks(manager, project_id)["A"] == before["A"]


def test_partial_sync_cannot_reuse_a_blueprint_id_from_another_project(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    manager.sync_blueprint(_plan(_item("A")))
    project = manager.create_project("Other", "Other")
    with pytest.raises(DependencyError, match="missing task"):
        manager.sync_blueprint(_plan(_item("B", "A")), project.id)
    assert not manager.list_tasks(project.id)


def test_failure_on_last_write_rolls_back_graph_and_events(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    project_id = manager.sync_blueprint(_plan(_item("A"), _item("B")))["project_id"]
    before = _tasks(manager, project_id)
    with manager.storage._get_connection() as db:
        db.execute(
            """CREATE TRIGGER fail_blueprint BEFORE UPDATE ON tasks
               WHEN NEW.title = 'break'
               BEGIN SELECT RAISE(ABORT, 'injected failure'); END"""
        )
        db.commit()
    manager._publish_event = Mock()
    changed = _item("B")
    changed.title = "break"
    with pytest.raises(StorageError, match="injected failure"):
        manager.sync_blueprint(_plan(_item("C"), _item("A", "C"), changed), project_id)
    manager._publish_event.assert_not_called()
    assert _tasks(ProjectManager(tmp_path), project_id) == before


def test_existing_claim_prevents_rewriting_the_plan_or_history(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    plan = _plan(_item("A"), _item("B", "A"))
    project_id = manager.sync_blueprint(plan)["project_id"]
    task = _tasks(manager, project_id)["A"]
    assert manager.claim_task(task.id, owner="worker")
    before = _tasks(manager, project_id)
    assert before["A"].status == TaskStatus.RUNNING
    assert not manager.sync_blueprint(plan, project_id)["updated"]
    with pytest.raises(ValidationError, match="owned"):
        manager.sync_blueprint(_plan(_item("C"), _item("A", "C")), project_id)
    assert _tasks(manager, project_id) == before
    assert manager.release_task_claim(task.id, "worker")
    history = manager.get_task(task.id).transition_history
    manager.sync_blueprint(_plan(_item("C"), _item("A", "C")), project_id)
    assert manager.get_task(task.id).transition_history == history


def test_concurrent_imports_cannot_duplicate_the_same_blueprint_id(
    tmp_path: Path,
) -> None:
    first, second = ProjectManager(tmp_path), ProjectManager(tmp_path)
    project_id = first.create_project("Existing", "Existing").id
    gate = Barrier(2)

    def submit(manager: ProjectManager) -> list[str]:
        gate.wait(timeout=10)
        return manager.sync_blueprint(_plan(_item("A", "B"), _item("B")), project_id)[
            "created"
        ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(submit, (first, second)))
    assert sorted(outcomes) == [[], ["A", "B"]]
    assert len(first.list_tasks(project_id)) == 2
    assert [t.blueprint_id for t in first.get_ready_tasks(project_id)] == ["B"]


def test_reader_sees_only_previous_graph_until_last_edge_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reader, writer = ProjectManager(tmp_path), ProjectManager(tmp_path)
    project_id = reader.sync_blueprint(_plan(_item("A")))["project_id"]
    before = _tasks(reader, project_id)
    inserted, resume = Event(), Event()
    original = writer.storage._insert_task

    def insert_then_pause(db: sqlite3.Connection, task: Task) -> None:
        original(db, task)
        inserted.set()
        assert resume.wait(timeout=10)

    monkeypatch.setattr(writer.storage, "_insert_task", insert_then_pause)
    plan = _plan(_item("B"), _item("A", "B"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(writer.sync_blueprint, plan, project_id)
        try:
            assert inserted.wait(timeout=10)
            assert _tasks(reader, project_id) == before
            assert [t.blueprint_id for t in reader.get_ready_tasks(project_id)] == ["A"]
        finally:
            resume.set()
        assert pending.result()["updated"] == ["A"]
    assert [t.blueprint_id for t in reader.get_ready_tasks(project_id)] == ["B"]
    # A scheduler that already read A as ready must recheck before taking ownership.
    assert reader.claim_task(before["A"].id, owner="stale") is None
