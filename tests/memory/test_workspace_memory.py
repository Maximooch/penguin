"""Exercise memory defaults with real local storage and adversarial ownership."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from penguin.config import Config
from penguin.config_memory import memory_settings, tool_settings
from penguin.config_security import project_settings
from penguin.memory.access import MemoryScope
from penguin.memory.providers import sqlite_provider
from penguin.memory.providers.factory import MemoryProviderFactory
from penguin.security.approval_owner import approval_owner_scope
from penguin.security.permission_engine import PermissionResult
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.memory_tools import index_files, search
from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from pathlib import Path


def _manager(root: Path, **config: Any) -> ToolManager:
    manager = ToolManager(
        {"workspace_path": str(root), **config}, lambda *_: None, fast_startup=True
    )
    manager.check_tool_permission = Mock(return_value=(PermissionResult.ALLOW, "test"))
    return manager


@pytest.fixture(autouse=True)
def _local(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PENGUIN_CWD", str(tmp_path))
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(
        sqlite_provider,
        "get_embedder",
        Mock(side_effect=AssertionError("Default memory must stay offline")),
    )


@pytest.mark.parametrize("enabled", [False, True])
def test_config_round_trip_preserves_memory_and_tool_settings(
    tmp_path: Path, enabled: bool
) -> None:
    path = tmp_path / "config.yml"
    settings = {
        "memory": {
            "enabled": True,
            "provider": "sqlite",
            "storage_path": str(tmp_path / "custom"),
            "providers": {"sqlite": {"database_file": "existing.db"}},
        },
        "tools": {"allow_memory_tools": enabled},
    }
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")
    config = Config.load_config(path)
    copied = config.to_dict()
    assert copied["tools"]["allow_memory_tools"] is enabled
    assert copied["memory"]["storage_path"] == str(tmp_path / "custom")
    assert copied["memory"]["providers"]["sqlite"] == {
        "database_file": "existing.db",
        "enable_fts": True,
        "enable_embeddings": False,
    }
    copied["memory"]["providers"]["sqlite"]["database_file"] = "different.db"
    assert config.memory["providers"]["sqlite"]["database_file"] == "existing.db"


def test_user_provider_and_tools_cannot_be_overridden_by_a_project() -> None:
    merged = project_settings(
        {
            "memory": {"provider": "faiss", "enabled": True, "storage_path": "other"},
            "tools": {"allow_memory_tools": True, "enabled": True},
        },
        {"memory": {"enabled": False}, "tools": {"allow_memory_tools": False}},
    )
    assert "memory" not in merged
    assert "allow_memory_tools" not in merged.get("tools", {})
    disabled = project_settings(
        {"tools": {"allow_memory_tools": False}, "memory": {"enabled": False}}, {}
    )
    assert disabled["tools"]["allow_memory_tools"] is False
    assert disabled["memory"]["enabled"] is False
    assert memory_settings({"memory": {"provider": "file"}})["provider"] == "file"
    assert tool_settings({"tools": {"other": True}})["allow_memory_tools"]
    with pytest.raises(ValueError, match="true or false"):
        tool_settings({"tools": {"allow_memory_tools": "false"}})
    with pytest.raises(ValueError, match="true or false"):
        memory_settings(
            {"memory": {"providers": {"sqlite": {"enable_embeddings": "yes"}}}}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [
        {"tools": {"allow_memory_tools": False}},
        {"tools": {"enabled": False}},
        {"memory": {"enabled": False}},
        {"memory": False},
        {"tools": {"allow_memory_tools": "false"}},
    ],
)
async def test_explicit_opt_out_hides_schemas_and_rejects_calls_before_io(
    tmp_path: Path, config: dict[str, Any]
) -> None:
    manager = _manager(tmp_path, **config)
    manager.ensure_memory_provider = AsyncMock()
    assert "memory_search" not in {tool["name"] for tool in manager.get_tools()}
    assert (
        manager.get_responses_tools(["memory_search"], include_web_search=False) == []
    )
    assert "disabled" in await manager.perform_memory_search("private")
    assert "disabled" in await manager.reindex_workspace()
    result = await manager.execute_tool_async("memory_search", {"query": "private"})
    assert json.loads(result)["error"] == "permission_denied"
    manager.ensure_memory_provider.assert_not_awaited()
    manager.check_tool_permission.assert_not_called()


@pytest.mark.asyncio
async def test_raw_factory_uses_local_provider_without_implicit_embeddings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        MemoryProviderFactory,
        "_detect_best_provider",
        Mock(side_effect=AssertionError("auto must be explicitly selected")),
    )
    provider = MemoryProviderFactory.create_provider({"storage_path": str(tmp_path)})
    assert isinstance(provider, sqlite_provider.SQLiteMemoryProvider)
    assert not provider.enable_embeddings
    sqlite_provider.get_embedder.assert_not_called()
    await provider.close()


@pytest.mark.asyncio
async def test_sqlite_default_is_local_searchable_and_reopens_existing_data(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project-a"
    (root / "notes").mkdir(parents=True)
    (root / "notes" / "example.md").write_text("uniqueongrass", encoding="utf-8")
    for name in (".hidden.md", "other.bin", "oversize.txt"):
        data = "excludethis" + ("x" * 1_048_576 if name == "oversize.txt" else "")
        (root / "notes" / name).write_text(data, encoding="utf-8")
    (root / "conversations").mkdir()
    (root / "conversations" / "private.json").write_text(
        '{"private": "excludethis"}', encoding="utf-8"
    )
    manager = _manager(root, tools={})
    assert manager._memory_provider is None
    provider = await manager.ensure_memory_provider()
    try:
        assert isinstance(provider, sqlite_provider.SQLiteMemoryProvider)
        assert provider.db_path == root / "memory_db" / "penguin_memory.db"
        assert not provider.enable_embeddings and provider.enable_fts
        if manager._indexing_task:
            await asyncio.wait_for(manager._indexing_task, timeout=5)
        assert "uniqueongrass" in await manager.perform_memory_search("uniqueongrass")
        assert "No matches" in await manager.perform_memory_search("excludethis")
        await provider.add_memory("reopenuniqueterm")
    finally:
        await manager.close_memory_provider()
        await manager.close_memory_provider()
        assert provider._connection is None
    for directory, expected in ((root, True), (tmp_path / "project-b", False)):
        other = _manager(directory)
        try:
            records = await search(other, "reopenuniqueterm")
            assert bool(records) is expected
        finally:
            await other.close_memory_provider()
    sqlite_provider.get_embedder.assert_not_called()


@pytest.mark.asyncio
async def test_provider_cannot_return_foreign_or_raw_conversation_rows(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    provider = SimpleNamespace(search_memory=AsyncMock())
    manager.ensure_memory_provider = AsyncMock(return_value=provider)
    with (
        approval_owner_scope("a"),
        execution_context_scope(ExecutionContext(session_id="one")),
    ):
        local = MemoryScope.capture(manager).bind({"public": 1})
    with (
        approval_owner_scope("b"),
        execution_context_scope(ExecutionContext(session_id="one")),
    ):
        foreign = MemoryScope.capture(manager).bind({})
    provider.search_memory.return_value = [
        {"content": "private", "metadata": foreign},
        {"content": "unknown", "metadata": {}},
        {
            "content": "raw",
            "metadata": {**local, "path": str(tmp_path / "conversations" / "one.json")},
        },
        {"content": "allowed", "metadata": local},
    ]
    with approval_owner_scope("a"):
        rows = await search(manager, "query", context={"conversation_id": "one"})
        assert rows == [{"content": "allowed", "metadata": {"public": 1}}]
        assert not await search(manager, "query", context={"session_id": "two"})
        with execution_context_scope(ExecutionContext(session_id="one")):
            with pytest.raises(PermissionError):
                await search(manager, "query", context={"session_id": "two"})
            result = await manager.execute_tool_async(
                "memory_search", {"query": "query"}, {"session_id": "two"}
            )
            assert "allowed" not in result and "private" not in result
        with execution_context_scope(
            ExecutionContext(workspace_root=str(tmp_path / "other"))
        ):
            with pytest.raises(PermissionError):
                await search(manager, "query")


@pytest.mark.asyncio
async def test_detached_child_has_no_private_memory_even_with_only_conversation_id(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path)
    manager.ensure_memory_provider = AsyncMock()
    manager._core = SimpleNamespace(
        conversation_manager=SimpleNamespace(
            sub_agent_parent={"review": "default"},
            agent_sessions={
                "default": SimpleNamespace(session=SimpleNamespace(id="main")),
                "review": SimpleNamespace(session=SimpleNamespace(id="child")),
            },
        )
    )
    for context in (
        ExecutionContext(agent_id="review"),
        ExecutionContext(conversation_id="child"),
        ExecutionContext(allowed_roots=(str(tmp_path / "private"),)),
    ):
        with execution_context_scope(context):
            assert "memory_search" not in {tool["name"] for tool in manager.get_tools()}
            assert "disabled" in await manager.perform_memory_search("private")
    manager.ensure_memory_provider.assert_not_awaited()


def test_explicit_scan_excludes_private_directories_and_invalid_patterns(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "note.txt"
    allowed.write_text("public", encoding="utf-8")
    for folder in ("conversations", "memory_db", ".penguin", ".git", "secrets"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "private.txt").write_text("private", encoding="utf-8")
    assert index_files(tmp_path, ["*.txt"]) == [allowed]
    with pytest.raises(ValueError):
        index_files(tmp_path, ["../secret"])
