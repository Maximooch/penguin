"""Default scans use live context, with an explicit path to historical evidence."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from penguin.system.context_hygiene import excluded_context
from penguin.system.context_loader import ContextFiles
from penguin.tools.core.grep_search import GrepSearch
from penguin.tools.core.support import analyze_project_structure
from penguin.tools.memory_tools import index_files
from penguin.web.services.file_search import FileSearchService


@pytest.mark.parametrize(
    "name",
    [
        "archive/history.md",
        "Archive/upstream.md",
        "docs_cache/latest.md",
        "journal/day.md",
        "backups/old.md",
        "old.backup",
        "old.bak.md",
        "session-20261229.md",
        "session_dump.json",
        "sessions/chat.md",
        "agent.log",
        "generated/snapshot.txt",
        "media/screen.png",
        "screen.JPG",
    ],
)
def test_archival_noise_only_suppressed_in_project_context(name: str) -> None:
    assert excluded_context(Path("project/context") / name)
    assert not excluded_context(Path("project/src") / name)


def test_discovery_agrees_and_explicit_lookup_keeps_history(tmp_path: Path) -> None:
    context = tmp_path / "context"
    current = [
        "architecture/runtime.md",
        "tasks/session-lifecycle.md",
        "rationale/replay.md",
        "process/deploy.md",
        "MEMORY.md",
    ]
    hidden = [
        "archive/root.md",
        "docs_cache/cache.md",
        "journal/day.md",
        "session-20260202.md",
        "stale.bak.md",
        "logs/stale.md",
    ]
    for name in current + hidden:
        file = context / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("findme", encoding="utf-8")
    (context / "context_config.yml").write_text(
        yaml.safe_dump({"core_files": [*hidden, *reversed(current)]}), encoding="utf-8"
    )
    source = ContextFiles(tmp_path, tmp_path)
    assert [path.as_posix() for path in source.configured()] == current
    assert [doc.source for doc in source.references(instructions=False)] == [
        f"context/{name}" for name in current
    ]
    assert source.attachment("archive/root.md").text == "findme"
    assert source.attachment("context/journal/day.md").text == "findme"
    assert source.attachment("docs_cache/cache.md").text == "findme"
    assert [row["name"] for row in source.available()] == ["MEMORY.md"]
    normal = GrepSearch(tmp_path).search("findme", k=40)
    assert {
        Path(item["path"]).relative_to(context).as_posix() for item in normal
    } == set(current)
    assert set(index_files(tmp_path, ["md"])) == {context / name for name in current}
    files, _ = FileSearchService.scan_directory(str(tmp_path))
    assert {name for name in files if name.endswith(".md")} == {
        f"context/{name}" for name in current
    }
    assert not FileSearchService.is_searchable_change(
        str(tmp_path), str(context / hidden[0])
    )
    assert FileSearchService.is_searchable_change(
        str(tmp_path), str(context / current[0])
    )

    archive = context / "archive"
    assert len(GrepSearch(archive).search("findme")) == 1
    assert index_files(archive, ["md"]) == [archive / "root.md"]
    assert FileSearchService.scan_directory(str(archive))[0] == ["root.md"]
    assert FileSearchService.is_searchable_change(
        str(archive), str(archive / "root.md")
    )


def test_project_analysis_distinguishes_context_from_application_archives(
    tmp_path: Path,
) -> None:
    for name in (
        "context/archive/old.py",
        "context/tasks/current.py",
        "src/archive/live.py",
        "context/session_dump.py",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def example(): pass", encoding="utf-8")
    assert "Files analyzed: 2" in analyze_project_structure(
        tmp_path, respect_gitignore=False
    )
    direct = analyze_project_structure(
        tmp_path / "context/archive", respect_gitignore=False
    )
    assert "Files analyzed: 1" in direct
