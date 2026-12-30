"""Offline memory provider contract, including persistence and recovery."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from penguin.memory.providers import file_provider, sqlite_provider
from penguin.memory.providers.factory import MemoryProviderFactory

if TYPE_CHECKING:
    from pathlib import Path

    from penguin.memory.providers.base import MemoryProvider


def _local(name: str, root: Path) -> MemoryProvider:
    return MemoryProviderFactory.create_provider(
        {
            "provider": name,
            "storage_path": str(root),
            "providers": {name: {"enable_embeddings": False}},
        }
    )


@pytest.fixture(autouse=True)
def no_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent downloads even when optional native providers are installed."""

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("An offline provider requested an embedding model")

    monkeypatch.setattr(file_provider, "get_embedder", unexpected)
    monkeypatch.setattr(sqlite_provider, "get_embedder", unexpected)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["sqlite", "file"])
async def test_provider_round_trip(name: str, tmp_path: Path) -> None:
    assert name in MemoryProviderFactory.get_available_providers()
    info = MemoryProviderFactory.get_provider_info(name)
    assert info["name"] == name and info["available"]
    provider = _local(name, tmp_path)
    await provider.initialize()
    try:
        first = await provider.add_memory(
            "penguins nesting", metadata={"revision": 1}, categories=["birds"]
        )
        second = await provider.add_memory("turtles swimming")
        assert first != second
        assert (await provider.get_memory_stats())["total_memories"] == 2
        assert [r["id"] for r in await provider.search_memory("NESTING")] == [first]
        assert (await provider.get_memory(first))["metadata"] == {"revision": 1}
        assert await provider.update_memory(
            first, content="penguins resting", metadata={"revision": 2}
        )
        assert await provider.delete_memory(second)
        assert not await provider.delete_memory(second)
        assert (await provider.health_check())["status"] in {"ok", "healthy"}
    finally:
        await provider.close()

    reopened = _local(name, tmp_path)
    await reopened.initialize()
    try:
        assert (await reopened.get_memory(first))["metadata"] == {"revision": 2}
        assert await reopened.get_memory(second) is None
        assert (await reopened.get_memory_stats())["total_memories"] == 1
        assert [r["id"] for r in await reopened.search_memory("resting")] == [first]
        assert not await reopened.search_memory(
            "nesting", filters={"search_mode": "fts"}
        )
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_backup_round_trip(tmp_path: Path) -> None:
    original = _local("file", tmp_path / "original")
    restored = _local("file", tmp_path / "other")
    archive = str(tmp_path / "provider.zip")
    await original.initialize()
    await restored.initialize()
    try:
        key = await original.add_memory("local backup")
        assert await original.backup_memories(archive)
        assert await restored.restore_memories(archive)
        assert (await restored.get_memory(key))["content"] == "local backup"
    finally:
        await original.close()
        await restored.close()


@pytest.mark.asyncio
async def test_failed_rewrite_never_changes_the_live_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _local("file", tmp_path)
    await provider.initialize()
    try:
        key = await provider.add_memory("unchanged", metadata={"owner": "one"})

        def reject(target: Path, text: str) -> None:
            raise PermissionError("locked")

        monkeypatch.setattr(file_provider, "atomic_write_text", reject)
        with pytest.raises(PermissionError):
            await provider.update_memory(key, content="not committed")
        with pytest.raises(PermissionError):
            await provider.delete_memory(key)
        view = await provider.get_memory(key)
        view["metadata"]["owner"] = "two"
        assert (await provider.get_memory(key))["metadata"] == {"owner": "one"}
        assert (await provider.get_memory(key))["content"] == "unchanged"
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_invalid_backup_is_rejected_before_replacing_the_store(
    tmp_path: Path,
) -> None:
    import zipfile

    provider = _local("file", tmp_path)
    await provider.initialize()
    try:
        key = await provider.add_memory("retained")
        target = tmp_path / "file_memory" / "memories.jsonl"
        before = target.read_bytes()
        archive = tmp_path / "backup.zip"
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr(target.name, before + b"not json")
        assert not await provider.restore_memories(str(archive))
        assert target.read_bytes() == before
        assert (await provider.get_memory(key))["content"] == "retained"
    finally:
        await provider.close()
