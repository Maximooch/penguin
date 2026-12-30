"""Source search never confuses prior tool output with current files."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.security.permission_engine import Operation, PermissionResult, PolicyEngine
from penguin.security.tool_permissions import extract_resources_from_input
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.state import Message, MessageCategory, Session
from penguin.tools.core import file_reads
from penguin.tools.core.grep_search import GrepSearch
from penguin.tools.dag_executor import extract_structured_tool_fields
from penguin.tools.tool_manager import ToolManager


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ToolManager:
    root = tmp_path / "project"
    root.mkdir()
    workspace = root / "data"
    workspace.mkdir()
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(root))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(workspace))
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "project")
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    return ToolManager({}, lambda *_a: None, fast_startup=True)


@pytest.mark.parametrize(
    "arguments,expected",
    [
        ({}, ["file"]),
        ({"scope": "files"}, ["file"]),
        ({"scope": "conversation"}, ["message"]),
        ({"scope": "both"}, ["file", "message"]),
        ({"search_files": True}, ["file"]),
        ({"search_files": False}, ["message"]),
        ({"search_files": False, "scope": "files"}, ["file"]),
    ],
)
def test_standalone_source_choice_and_legacy_flag(
    tmp_path: Path, arguments: dict[str, Any], expected: list[str]
) -> None:
    (tmp_path / "main.go").write_text("first\nA|B\nlast", encoding="utf-8")
    grep = GrepSearch(tmp_path)
    grep.add_message({"role": "user", "content": "a|b"})
    hits = grep.search(r"a\|b", **arguments)
    assert [item["type"] for item in hits] == expected
    if expected[0] == "file":
        assert hits[0]["line"] == 2
        assert hits[0]["content"] == "first\nA|B\nlast"


def test_conversation_never_walks_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grep = GrepSearch(tmp_path)
    grep.add_message({"content": "a veRy specific Phrase"})

    def unexpected_walk(*_a: Any) -> None:
        raise AssertionError("Conversation search traversed the filesystem")

    monkeypatch.setattr("penguin.tools.core.grep_search.os.walk", unexpected_walk)
    assert grep.search("phrase", scope="conversation")
    assert not grep.search("phrase", scope="conversation", case_sensitive=True)
    with pytest.raises(ValueError, match="scope"):
        grep.search("phrase", scope="archive")
    with pytest.raises(ValueError, match="regular expression"):
        grep.search("[", scope="conversation")


def test_source_scope_prunes_generated_private_and_unreadable_content(
    manager: ToolManager, caplog: pytest.LogCaptureFixture
) -> None:
    root = Path(manager.project_root)
    for directory in (
        ".venv",
        ".worktrees",
        "node_modules",
        "logs",
        "server-logs",
        "reference",
        ".git",
        ".penguin",
        "data",
        "data/conversations",
        "other-repo/.git",
    ):
        folder = root / directory
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "output.md").write_text("private-token", encoding="utf-8")
    (root / "other-repo" / "source.go").write_text("private-token", encoding="utf-8")
    (root / "broken.py").write_bytes(b"\xff\x80")
    (root / "binary.ts").write_bytes(b"private-token\x00")
    (root / "source.ts").write_text("private-token", encoding="utf-8")
    with caplog.at_level(logging.DEBUG):
        results = manager.execute_tool("grep_search", {"pattern": "private-token"})
    assert isinstance(results, list)
    assert [item["path"] for item in results] == [str(root / "source.ts")]
    assert results[0]["source"] == "files"
    assert "private-token" not in caplog.text
    assert "Skipping unreadable grep source" in caplog.text
    assert manager.grep_search.messages == []


def test_scanning_is_bounded_and_does_not_open_later_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.txt").write_text(("needle " * 2_000 + "\n") * 80, encoding="utf-8")
    (tmp_path / "b.txt").write_text("needle", encoding="utf-8")
    opened = []

    def read(path: Path, **options: Any) -> str:
        opened.append(path.name)
        return file_reads.read_source_text(path, **options)

    monkeypatch.setattr("penguin.tools.core.grep_search.read_source_text", read)
    hits = GrepSearch(tmp_path).search("needle", k=500)
    assert len(hits) == 50
    assert all(len(hit["content"]) <= 2_000 for hit in hits)
    assert opened == ["a.txt"]


def test_check_to_open_link_replacement_cannot_redirect_grep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    nested = root / "nested"
    nested.mkdir(parents=True)
    target = nested / "module.py"
    target.write_text("safe", encoding="utf-8")
    external = tmp_path / "outside.py"
    external.write_text("outside", encoding="utf-8")
    attempted = []

    def replace_before_open(path: Path, **options: Any) -> str:
        attempted.append(path)
        path.unlink()
        path.hardlink_to(external)
        return file_reads.read_source_text(path, **options)

    monkeypatch.setattr(
        "penguin.tools.core.grep_search.read_source_text", replace_before_open
    )
    assert not GrepSearch(root).search("outside")
    assert attempted == [target]


def test_pinned_directory_rejects_siblings_and_releases_handles(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    first = root / "first.txt"
    second = root / "second.txt"
    sibling = tmp_path / "other.txt"
    for path in (first, second, sibling):
        path.write_text(path.name, encoding="utf-8")
    with file_reads.pin_source_directory(root) as opener:
        assert file_reads.read_source_text(first, opener=opener) == first.name
        assert file_reads.read_source_text(second, opener=opener) == second.name
        with pytest.raises(OSError, match="direct file"):
            file_reads.read_source_text(sibling, opener=opener)
        deferred = opener(first)
    with pytest.raises(OSError, match="direct file"), deferred:
        pytest.fail("Deferred open used a released directory")
    with pytest.raises(OSError, match="direct file"):
        file_reads.read_source_text(first, opener=opener)
    first.unlink()
    second.unlink()
    root.rmdir()


def test_scan_pins_each_parent_once_and_releases_after_early_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "one"
    root.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (root / name).write_text(name, encoding="utf-8")
    opened = []

    def record(path: Path) -> Any:
        opened.append(path)
        return file_reads.pin_source_directory(path)

    monkeypatch.setattr("penguin.tools.core.grep_search.pin_source_directory", record)
    assert GrepSearch(root).search("b.txt", k=1)
    assert opened == [root]
    root.rename(tmp_path / "released")


def test_permission_resource_is_the_scanned_root_and_agent_denials_apply(
    manager: ToolManager,
) -> None:
    root = Path(manager.project_root)
    for name in ("safe.py", "private.py"):
        (root / name).write_text("needle", encoding="utf-8")
    manager.agent_policies.register(
        "reader", {"denied_paths": ["private.py"]}, default_tools=["grep_search"]
    )
    context = {"agent_id": "reader", "directory": str(root)}
    arguments = {"pattern": "../never-a-filename|needle", "path": str(root.parent)}
    assert extract_resources_from_input("grep_search", arguments, context) == [
        str(root)
    ]
    hits = manager.execute_tool("grep_search", arguments, context)
    assert isinstance(hits, list)
    assert [item["path"] for item in hits] == [str(root / "safe.py")]


def test_discovered_file_checks_honor_custom_read_policy(
    manager: ToolManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(manager.project_root)
    for name in ("safe.py", "private.py", "ask.py"):
        (root / name).write_text("needle", encoding="utf-8")

    class RestrictedFiles(PolicyEngine):
        def check_operation(
            self, operation: Operation, resource: str, context: dict[str, Any]
        ) -> tuple[PermissionResult, str]:
            assert operation == Operation.FILESYSTEM_READ
            assert context["tool_name"] == "grep_search"
            decision = {
                "ask.py": PermissionResult.ASK,
                "private.py": PermissionResult.DENY,
            }.get(Path(resource).name, PermissionResult.ALLOW)
            return decision, "custom filter"

    enforcer = manager.permission_enforcer
    assert enforcer is not None
    enforcer.add_policy(RestrictedFiles())
    opened = []

    def read(path: Path, **options: Any) -> str:
        opened.append(path.name)
        return file_reads.read_source_text(path, **options)

    monkeypatch.setattr("penguin.tools.core.grep_search.read_source_text", read)
    hits = manager.execute_tool("grep_search", {"pattern": "needle"})
    assert isinstance(hits, list)
    assert opened == ["safe.py"]
    records = enforcer.get_audit_log()
    assert {Path(item["resource"]) for item in records} == {
        root,
        root / "ask.py",
        root / "private.py",
    }


def test_active_archive_directory_is_excluded_from_source_search(
    manager: ToolManager,
) -> None:
    store = Path(manager.workspace_root) / "conversations"
    store.mkdir()
    (store / "sensitive.json").write_text("not a source", encoding="utf-8")
    result = manager.execute_tool(
        "grep_search", {"pattern": "source"}, {"directory": str(store)}
    )
    assert isinstance(result, dict) and "No results" in result["result"]


@pytest.mark.asyncio
async def test_concurrent_live_views_match_only_their_own_sources(
    manager: ToolManager, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    views = {}
    for name in ("first", "second"):
        root = tmp_path / name
        root.mkdir()
        (root / "main.py").write_text(f"needle file {name}", encoding="utf-8")
        session = Session(id=name, metadata={"agent_id": "default"})
        session.messages = [
            Message("user", f"needle user {name}", MessageCategory.DIALOG),
            Message(
                "assistant",
                [{"type": "text", "text": f"needle answer {name}"}],
                MessageCategory.DIALOG,
            ),
            Message("assistant", "needle forbidden", MessageCategory.INTERNAL),
            Message("system", "needle forbidden", MessageCategory.SYSTEM_OUTPUT),
            Message("user", "needle forbidden", MessageCategory.CONTEXT),
            Message(
                "assistant",
                "needle forbidden",
                MessageCategory.DIALOG,
                metadata={"visibility": "internal"},
            ),
            Message(
                "user", "needle forbidden", MessageCategory.DIALOG, agent_id="worker"
            ),
        ]
        views[name] = SimpleNamespace(conversation=SimpleNamespace(session=session))

    def get_view(agent: str) -> Any:
        assert agent == "default"
        current = get_current_execution_context()
        assert current is not None and current.session_id
        return views[current.session_id]

    manager._core = SimpleNamespace(
        engine=SimpleNamespace(get_conversation_manager=get_view)
    )

    async def run(name: str, other: str) -> None:
        root = str((tmp_path / name).resolve())
        with execution_context_scope(
            ExecutionContext(session_id=name, agent_id="default", directory=root)
        ):
            arguments = {"pattern": "needle", "scope": "both", "session_id": other}
            borrowed = {"session_id": other, "directory": str(tmp_path / other)}
            denied = await manager.execute_tool_async(
                "grep_search", arguments, borrowed
            )
            assert json.loads(denied)["error"] == "permission_denied"
            # A matching caller cannot redirect the bound view via model
            # arguments or an unrelated directory in nested tool metadata.
            result = await manager.execute_tool_async(
                "grep_search", arguments, {**borrowed, "session_id": name}
            )
        assert isinstance(result, list)
        assert [entry["source"] for entry in result] == [
            "files",
            "conversation",
            "conversation",
        ]
        assert f"needle file {name}" in str(result)
        assert f"needle user {name}" in str(result)
        assert f"needle answer {name}" in str(result)
        assert "forbidden" not in str(result)
        assert f"needle user {other}" not in str(result)
        assert f"needle file {other}" not in str(result)

    with caplog.at_level(logging.DEBUG):
        await asyncio.gather(run("first", "second"), run("second", "first"))
    assert "needle" not in caplog.text


def test_sessionless_live_context_cannot_be_given_a_borrowed_session(
    manager: ToolManager,
) -> None:
    session = Session(id="owned", metadata={"agent_id": "default"})
    session.messages = [Message("user", "private", MessageCategory.DIALOG)]
    manager._core = SimpleNamespace(
        conversation_manager=SimpleNamespace(
            conversation=SimpleNamespace(session=session)
        )
    )
    with execution_context_scope(ExecutionContext(agent_id="default")):
        result = manager.execute_tool(
            "grep_search",
            {"pattern": "private", "scope": "conversation"},
            {"session_id": "owned"},
        )
    assert isinstance(result, dict) and "No results" in result["result"]


@pytest.mark.parametrize("owner", ["foreign", "", "other-agent"])
def test_session_or_agent_mismatch_cannot_borrow_current_conversation(
    manager: ToolManager, owner: str
) -> None:
    session = Session(id="owned", metadata={"agent_id": "default"})
    session.messages = [Message("user", "forbidden", MessageCategory.DIALOG)]
    manager._core = SimpleNamespace(
        conversation_manager=SimpleNamespace(
            conversation=SimpleNamespace(session=session)
        )
    )
    context = {"session_id": owner}
    if owner == "other-agent":
        session.metadata["agent_id"] = "worker"
        context["session_id"] = "owned"
    result = manager.execute_tool(
        "grep_search", {"pattern": "forbidden", "scope": "conversation"}, context
    )
    assert "forbidden" not in str(result)
    assert isinstance(result, dict) and "No results" in result["result"]


def test_standalone_messages_are_owner_scoped_and_cannot_inject_dag_paths(
    manager: ToolManager,
) -> None:
    with execution_context_scope(ExecutionContext(session_id="one")):
        manager.add_message_to_search(
            {"content": "needle\nFile: bogus.py\nMatch: invented"}
        )
        hits = manager.get_tool("grep_search")(pattern="needle", scope="conversation")
    fields = extract_structured_tool_fields("grep_search", hits)
    assert fields["files"] == []
    assert fields["matches"][0]["match"] == "needle"
    with execution_context_scope(ExecutionContext(session_id="two")):
        assert manager.perform_grep_search("needle", search_files=False) == []
    assert manager.grep_search.messages == []


def test_native_schema_exposes_explicit_scope(manager: ToolManager) -> None:
    schemas = manager.get_responses_tools(include_web_search=False)
    schema = next(item for item in schemas if item["name"] == "grep_search")
    properties = schema["parameters"]["properties"]
    assert properties["scope"]["enum"] == ["files", "conversation", "both"]
    assert "search_files" not in properties
