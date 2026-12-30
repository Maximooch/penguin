"""Root switches and failed memory scans must leave the next request usable."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from penguin.memory.indexing.incremental import IncrementalIndexer
from penguin.tools import tool_manager
from penguin.tools.tool_manager import ToolManager
from penguin.utils.file_map import FileMap

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ToolManager:
    monkeypatch.setenv("PENGUIN_CWD", str(tmp_path))
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "project")
    return ToolManager(
        {"workspace": {"path": str(tmp_path)}}, lambda *_args: None, fast_startup=True
    )


def test_root_switch_does_not_scan_or_wait_for_an_old_map(
    manager: ToolManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    next_root = tmp_path / "next"
    next_root.mkdir()
    old_started = threading.Event()
    release_old = threading.Event()
    scans = []

    def build_map(root: str) -> SimpleNamespace:
        scans.append(root)
        if root == str(tmp_path):
            old_started.set()
            assert release_old.wait(timeout=5)
        return SimpleNamespace(root_path=root)

    monkeypatch.setattr(tool_manager, "FileMap", build_map)
    manager.set_project_root(tmp_path)
    manager.set_execution_root("project")
    assert not scans
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(lambda: manager.file_map)
        try:
            assert old_started.wait(timeout=3)
            pool.submit(manager.set_project_root, next_root).result(timeout=2)
            assert scans == [str(tmp_path)]
            fresh = manager.file_map
            assert fresh.root_path == str(next_root)
        finally:
            release_old.set()
        assert pending.result().root_path == str(tmp_path)
    manager.on_runtime_config_change("project_root", str(next_root))
    assert manager.file_map is fresh
    assert scans == [str(tmp_path), str(next_root)]


def test_first_scan_prunes_generated_directories_before_descent(tmp_path: Path) -> None:
    for name in (".git", ".venv", "node_modules", "__pycache__"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "skip_me").touch()
    (tmp_path / "source.py").touch()
    assert set(FileMap(str(tmp_path)).root.children) == {"source.py"}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "cancel", "cancel_before_start"])
async def test_retry_on_demand_after_failure(
    manager: ToolManager, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    provider = SimpleNamespace(initialize=AsyncMock())
    manager._memory_provider = provider
    attempts = 0

    async def scan() -> None:
        nonlocal attempts
        attempts += 1
        started.set()
        await release.wait()
        if failure == "exception" and attempts == 1:
            raise OSError("unavailable")

    monkeypatch.setattr(manager, "_ensure_memory_provider_and_index", scan)
    assert await manager.ensure_memory_provider() is provider
    first = manager._indexing_task
    assert first is not None
    if failure != "cancel_before_start":
        await asyncio.wait_for(started.wait(), 2)
    if failure == "exception":
        release.set()
        with pytest.raises(OSError, match="unavailable"):
            await first
    else:
        await manager.stop_memory_indexing()
        assert first.cancelled()
    assert not manager._indexing_completed
    assert manager._indexing_task is None
    assert await manager.ensure_memory_provider() is provider
    second = manager._indexing_task
    assert second is not None and second is not first
    assert await manager.ensure_memory_provider() is provider
    assert manager._indexing_task is second
    release.set()
    await second
    assert manager._indexing_completed
    assert await manager.ensure_memory_provider() is provider
    assert manager._indexing_task is None
    assert attempts == (1 if failure == "cancel_before_start" else 2)
    provider.initialize.assert_awaited_once()


@pytest.mark.asyncio
async def test_one_initialization_with_cancelled_waiter(
    manager: ToolManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def initialize() -> None:
        started.set()
        await release.wait()

    provider = SimpleNamespace(initialize=AsyncMock(side_effect=initialize))
    manager._memory_provider = provider
    scan = AsyncMock()
    monkeypatch.setattr(manager, "_ensure_memory_provider_and_index", scan)
    owner = asyncio.create_task(manager.ensure_memory_provider())
    await asyncio.wait_for(started.wait(), 2)
    waiter = asyncio.create_task(manager.ensure_memory_provider())
    other = asyncio.create_task(manager.ensure_memory_provider())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    release.set()
    assert await asyncio.gather(owner, other) == [provider, provider]
    await asyncio.sleep(0)
    provider.initialize.assert_awaited_once()
    scan.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_file_is_retryable_and_releases_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = SimpleNamespace(embedding_model="test")
    indexer = IncrementalIndexer(provider, {"workspace_path": str(tmp_path)})
    process = AsyncMock(side_effect=OSError("file changed"))
    monkeypatch.setattr(indexer, "_process_file", process)
    await indexer.start_workers(2)
    workers = list(indexer._workers)
    indexer.add_to_queue("retry.txt")
    with pytest.raises(RuntimeError, match="failed for 1 files"):
        await asyncio.wait_for(indexer.stop_workers(), 2)
    assert all(task.done() for task in workers)
    assert not indexer._workers
    process.side_effect = None
    await indexer.start_workers(1)
    indexer.add_to_queue("retry.txt")
    await asyncio.wait_for(indexer.stop_workers(), 2)
    assert process.await_count == 2


@pytest.mark.asyncio
async def test_cancelled_drain_releases_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    indexer = IncrementalIndexer(SimpleNamespace(), {"workspace_path": str(tmp_path)})
    started = asyncio.Event()

    async def block(_file: str) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(indexer, "_process_file", block)
    await indexer.start_workers(1)
    workers = list(indexer._workers)
    indexer.add_to_queue("queued")
    await asyncio.wait_for(started.wait(), 2)
    draining = asyncio.create_task(indexer.stop_workers())
    await asyncio.sleep(0)
    draining.cancel()
    with pytest.raises(asyncio.CancelledError):
        await draining
    assert all(task.done() for task in workers)
    assert not indexer._workers
