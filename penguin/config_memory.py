"""Memory defaults shared by config loading, tool dispatch and provider startup."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

__all__ = ["memory_settings", "tool_settings"]

_MISSING = object()


def _section(source: Any, name: str) -> dict[str, Any]:
    raw = (
        source.get(name, _MISSING)
        if isinstance(source, Mapping)
        else getattr(source, name, _MISSING)
    )
    if raw is _MISSING:
        return {}
    if raw is False or raw is None:
        return {"enabled": False}
    if not isinstance(raw, Mapping):
        raise ValueError(f"{name} must be a mapping")
    return deepcopy(dict(raw))


def _boolean(data: dict[str, Any], key: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be true or false")
    return value


def tool_settings(source: Any = None) -> dict[str, Any]:
    """Keep explicit opt-outs, including a disabled tools section."""
    tools = _section(source, "tools")
    tools["allow_memory_tools"] = _boolean(tools, "allow_memory_tools", True)
    if not _boolean(tools, "enabled", True):
        tools["allow_memory_tools"] = False
    return tools


def memory_settings(
    source: Any = None, *, workspace: Path | None = None
) -> dict[str, Any]:
    """Choose a local FTS database unless the user selected another provider.

    Resolve storage against the active manager only at provider startup so
    explicit per-client workspace overrides take precedence over module defaults.
    """
    memory = _section(source, "memory")
    memory["enabled"] = _boolean(memory, "enabled", True)
    if not memory["enabled"]:
        return memory
    provider = memory.setdefault("provider", "sqlite")
    if provider == "lance":
        memory["provider"] = "lancedb"
    elif provider not in {"sqlite", "file", "lancedb", "faiss", "auto"}:
        raise ValueError("Unsupported memory provider")
    providers = memory.setdefault("providers", {})
    if not isinstance(providers, dict):
        raise ValueError("memory.providers must be a mapping")
    if provider == "sqlite":
        sqlite = providers.setdefault("sqlite", {})
        if not isinstance(sqlite, dict):
            raise ValueError("memory.providers.sqlite must be a mapping")
        sqlite["enable_fts"] = _boolean(sqlite, "enable_fts", True)
        sqlite["enable_embeddings"] = _boolean(sqlite, "enable_embeddings", False)
    if workspace is not None:
        storage = memory.get("storage_path")
        if storage in (None, "", "${paths.memory_db}"):
            root = workspace.expanduser().resolve()
            store = (root / "memory_db").resolve()
            if not store.is_relative_to(root):
                raise ValueError("Workspace memory storage cannot escape the workspace")
        else:
            store = Path(storage).expanduser().resolve()
        memory["storage_path"] = str(store)
    return memory
