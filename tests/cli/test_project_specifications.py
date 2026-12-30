"""Atomic specification imports and read-only project discovery through real SQLite."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import TYPE_CHECKING

import pytest

from penguin.cli.entrypoint import main_cli
from penguin.project.exceptions import ValidationError
from penguin.project.manager import ProjectManager
from penguin.project.markdown import MAX_MARKDOWN_BYTES, parse_markdown
from penguin.project.spec_parser import (
    parse_project_specification_from_markdown as create,
)
from penguin.project.storage import ProjectStorage

if TYPE_CHECKING:
    from pathlib import Path

_SPEC = "# Client export\n\n## Tasks\n\n- Generate client\n* Add version check\n"


def test_specification_source_is_bounded_and_never_executes_code() -> None:
    plan = parse_markdown("\ufeff~~~\n# Ignore\n## Tasks\n- hidden\n~~~\n" + _SPEC)
    assert plan["project"]["name"] == "Client export"
    assert [item["title"] for item in plan["tasks"]] == [
        "Generate client",
        "Add version check",
    ]
    assert all(not item["acceptance_criteria"] for item in plan["tasks"])


@pytest.mark.parametrize(
    "content",
    [
        "",
        "## Tasks\n- Missing title",
        "# Empty\n## Tasks",
        "# One\n# Two\n## Tasks\n- Bad",
        "# One\n## Tasks\n- A\n- A",
        "# Big\n## Tasks\n-" + "x" * MAX_MARKDOWN_BYTES,
        "# One\n## Tasks\n- A\n  - Nested",
        "# One\n## Tasks\n- A\ninvalid",
        "# One\n## Tasks\n- A\n## Tasks\n- B",
        "# List\n## Tasks\n- [x] Already done",
        "# List\n## Tasks\n- A\n~~~\n- B\n~~~",
        "# List\n## Tasks\n- malformed\x00",
    ],
)
def test_invalid_or_partial_document_rejected(content: str) -> None:
    with pytest.raises(ValidationError):
        parse_markdown(content)


@pytest.mark.asyncio
async def test_concurrent_imports_commit_one_whole_project(tmp_path: Path) -> None:
    first = ProjectManager(tmp_path)
    second = ProjectManager(tmp_path)
    results = await asyncio.gather(create(_SPEC, first), create(_SPEC, second))
    assert sorted(row["status"] for row in results) == ["error", "success"]
    [project] = first.list_projects()
    assert project.context_path.is_dir()
    assert len(list((tmp_path / "projects").iterdir())) == 1
    tasks = first.get_ready_tasks(project.id)
    assert [item.title for item in tasks] == ["Generate client", "Add version check"]
    [success] = [result for result in results if result["status"] == "success"]
    assert [item["id"] for item in success["creation_result"]["task_details"]] == [
        task.id for task in tasks
    ]


@pytest.mark.asyncio
async def test_second_task_fault_rolls_back_data_and_empty_folders(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    with manager.storage._get_connection() as db:
        db.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON tasks WHEN NEW.priority=1 "
            "BEGIN SELECT RAISE(ABORT,'internal diagnostic'); END"
        )
        db.commit()
    result = await create(_SPEC, manager)
    assert result["status"] == "error"
    assert "internal diagnostic" not in str(result)
    assert not manager.list_projects()
    assert not manager.list_tasks()
    assert not list((tmp_path / "projects").iterdir())


def test_project_list_reads_one_query_and_shows_full_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path))
    manager = ProjectManager(tmp_path)
    empty = manager.create_project("[red]Literal[/red]", "Empty")
    full = manager.create_project(
        "Tasks", "Ready", initial_task_titles=["First", "Second"]
    )
    executed = []
    original = sqlite3.connect

    def connect(*args, **kwargs):
        assert kwargs["uri"] and args[0].endswith("?mode=ro")
        connection = original(*args, **kwargs)
        connection.set_trace_callback(executed.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", connect)
    capsys.readouterr()
    assert main_cli(["project", "list", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert {row["id"]: row["task_count"] for row in rows} == {empty.id: 0, full.id: 2}
    assert len(executed) == 1 and "LEFT JOIN" in executed[0]
    assert main_cli(["project", "list"]) == 0
    output = capsys.readouterr().out
    assert full.id in output and "[red]Literal[/red]" in output


def test_project_list_never_initializes_an_empty_workspace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "absent"
    assert main_cli(["project", "list", "--workspace", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert not path.exists()


def test_duplicate_names_in_a_legacy_database_require_the_id(tmp_path: Path) -> None:
    manager = ProjectManager(tmp_path)
    manager.create_project("A", "One")
    other = manager.create_project("B", "Two")
    with manager.storage._get_connection() as db:
        db.execute("UPDATE projects SET name='A' WHERE id=?", (other.id,))
        db.commit()
    assert manager.get_project_by_name("A") is None
    assert manager.get_project(other.id).description == "Two"
    assert len(ProjectStorage.projects_with_counts(tmp_path / "projects.db")) == 2
