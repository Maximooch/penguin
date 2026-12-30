import sys
from datetime import datetime

import pytest

from penguin.project.exceptions import DependencyError
from penguin.project.manager import ProjectManager, _find_dependency_cycles
from penguin.project.models import Blueprint, BlueprintItem, Task, TaskStatus


def _make_task(
    task_id: str,
    project_id: str,
    dependencies: list[str] | None = None,
    status: TaskStatus = TaskStatus.ACTIVE,
) -> Task:
    now = datetime.utcnow().isoformat()
    return Task(
        id=task_id,
        title=f"Task {task_id}",
        description=task_id,
        status=status,
        created_at=now,
        updated_at=now,
        project_id=project_id,
        dependencies=list(dependencies or []),
    )


def test_validate_dependencies_rejects_cycle_against_existing_project_graph(tmp_path):
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Cycle Test", "Cycle detection")

    task_a = _make_task("task-a", project.id)
    task_b = _make_task("task-b", project.id, dependencies=["task-a"])

    manager.storage.create_task(task_a)
    manager.storage.create_task(task_b)

    with pytest.raises(DependencyError, match="cycle"):
        manager._validate_dependencies(["task-b"], project.id, task_id="task-a")


def test_sync_blueprint_rejects_dependency_cycle(tmp_path):
    manager = ProjectManager(tmp_path)

    blueprint = Blueprint(
        title="Cycle Blueprint",
        project_key="CYCLE",
        items=[
            BlueprintItem(
                id="A-1",
                title="Task A",
                description="A",
                depends_on=["B-1"],
            ),
            BlueprintItem(
                id="B-1",
                title="Task B",
                description="B",
                depends_on=["A-1"],
            ),
        ],
    )

    with pytest.raises(DependencyError, match="cycle"):
        manager.sync_blueprint(blueprint)


def test_find_dependency_cycles_graph_topologies():
    # Self-loop
    assert _find_dependency_cycles(["a"], [("a", "a")]) == [["a"]]

    # 2-node cycle
    assert _find_dependency_cycles(["a", "b"], [("a", "b"), ("b", "a")]) == [["a", "b"]]

    # 3-node cycle with leading prefix excludes prefix node
    cycles = _find_dependency_cycles(
        ["x", "a", "b", "c"],
        [("x", "a"), ("a", "b"), ("b", "c"), ("c", "a")],
    )
    assert cycles == [["a", "b", "c"]]

    # Diamond DAG is acyclic
    assert (
        _find_dependency_cycles(
            ["a", "b", "c", "d"],
            [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")],
        )
        == []
    )

    # Disconnected components: acyclic component + cyclic component
    assert _find_dependency_cycles(
        ["a", "b", "c", "d"],
        [("a", "b"), ("c", "d"), ("d", "c")],
    ) == [["c", "d"]]


def test_cycle_fallback_without_networkx_rejects_self_two_and_multi_node_cycles(
    tmp_path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "networkx", None)
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Fallback Cycles", "Pure-Python DFS fallback")

    # Self-loop directly in dependency graph validation
    task_self = _make_task("self", project.id)
    manager.storage.create_task(task_self)
    with pytest.raises(DependencyError, match="Dependency cycle detected"):
        manager._validate_project_dependency_graph(
            project.id, dependency_overrides={"self": ["self"]}
        )

    # 3-node cycle with leading prefix node: prefix -> a -> b -> c -> a
    prefix = _make_task("prefix", project.id)
    task_a = _make_task("a", project.id, dependencies=["prefix"])
    task_b = _make_task("b", project.id, dependencies=["a"])
    task_c = _make_task("c", project.id, dependencies=["b"])
    for task in (prefix, task_a, task_b, task_c):
        manager.storage.create_task(task)

    with pytest.raises(DependencyError, match="Dependency cycle detected"):
        manager._validate_dependencies(["c"], project.id, task_id="a")

    # Stored cycle is also rejected by get_ready_tasks without networkx
    task_a.dependencies = ["c"]
    task_a.dependency_specs = []
    manager.storage.update_task(task_a)
    expected_msg = f"Dependency cycle detected in project {project.id}"
    with pytest.raises(DependencyError, match=expected_msg):
        manager.get_ready_tasks(project.id)


def test_cycle_fallback_without_networkx_accepts_diamond_and_disconnected(
    tmp_path, monkeypatch
):
    monkeypatch.setitem(sys.modules, "networkx", None)
    manager = ProjectManager(tmp_path)
    project = manager.create_project("Diamond DAG", "Acyclic graph checks")

    # Diamond DAG: root -> left/right -> leaf
    root = manager.create_task("Root", "root", project_id=project.id)
    left = manager.create_task(
        "Left", "left", project_id=project.id, dependencies=[root.id]
    )
    right = manager.create_task(
        "Right", "right", project_id=project.id, dependencies=[root.id]
    )
    leaf = manager.create_task(
        "Leaf", "leaf", project_id=project.id, dependencies=[left.id, right.id]
    )
    # Disconnected acyclic component
    solo = manager.create_task("Solo", "solo", project_id=project.id)

    ready_ids = {task.id for task in manager.get_ready_tasks(project.id)}
    assert ready_ids == {root.id, solo.id}
    assert leaf.id not in ready_ids

    # Disconnected cyclic component in the same project must still be caught
    cyc_x = _make_task("cyc-x", project.id, dependencies=["cyc-y"])
    cyc_y = _make_task("cyc-y", project.id, dependencies=["cyc-x"])
    manager.storage.create_task(cyc_x)
    manager.storage.create_task(cyc_y)

    expected_msg = f"Dependency cycle detected in project {project.id}"
    with pytest.raises(DependencyError, match=expected_msg):
        manager.get_ready_tasks(project.id)
