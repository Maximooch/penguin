"""Bound memory searches and keep workspace scans out of private runtime stores."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.memory.access import MemoryScope, memory_tool_allowed
from penguin.memory.local_notes import LocalNotes
from penguin.security.scoped_paths import enforce_execution_path
from penguin.system.context_hygiene import excluded_context

if TYPE_CHECKING:
    from penguin.tools.tool_manager import ToolManager

__all__ = [
    "MemoryWriter",
    "index_files",
    "memory_identity",
    "note_file",
    "note_workspace",
    "scan_root",
    "search",
    "write_note",
]

_PRIVATE_DIRS = frozenset(
    {
        "__pycache__",
        "conversations",
        "memory_db",
        "node_modules",
        "server-logs",
        "logs",
        "tool_outputs",
        "tool-output",
        "credentials",
        "secrets",
    }
)
_MAX_HITS = 100
_MAX_FILE_BYTES = 1_048_576


def memory_identity(context: dict[str, Any] | None) -> dict[str, Any]:
    """Carry the checked caller's identity without substituting a tool's file root."""
    return {
        key: (context or {}).get(key)
        for key in ("session_id", "conversation_id", "agent_id")
    }


def note_workspace(
    manager: ToolManager, name: str, context: dict[str, Any] | None = None
) -> Path:
    """Require live local authority even for the direct manager API."""
    if not memory_tool_allowed(manager, name, memory_identity(context)):
        raise PermissionError("Local notes are unavailable in this scope.")
    return Path(manager.workspace_root).expanduser().absolute()


def write_note(
    manager: ToolManager,
    name: str,
    arguments: dict[str, Any],
    context: dict[str, Any],
) -> str:
    """Check the exact authorized workspace after approval, before any file access."""
    workspace = note_workspace(manager, name, context)
    if arguments.get("_note_workspace") != str(workspace):
        raise PermissionError("The authorized note workspace changed.")
    if name == "add_summary_note":
        notes = LocalNotes.for_workspace(workspace, "summary")
    elif name == "add_declarative_note":
        notes = LocalNotes.for_workspace(workspace, "declarative")
    else:
        raise ValueError("Unknown note collection")
    notes.add(arguments["category"], arguments["content"])
    return "Note saved."


async def search(
    manager: ToolManager,
    query: str,
    *,
    k: int = 5,
    memory_type: str | None = None,
    categories: list[str] | None = None,
    context: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Post-filter provider output even if its implementation ignores filters."""
    if not memory_tool_allowed(manager, "memory_search", context):
        raise PermissionError("Memory tools are disabled in this scope.")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("A memory query is required.")
    if type(k) is not int or not 1 <= k <= _MAX_HITS:
        raise ValueError(f"Memory result limit must be between 1 and {_MAX_HITS}.")
    scope = MemoryScope.capture(manager, context)
    filters = {}
    if memory_type:
        filters["memory_type"] = memory_type
    if categories:
        filters["categories"] = categories
    provider = await manager.ensure_memory_provider()
    if provider is None:
        raise RuntimeError("Memory provider unavailable")
    # Leave headroom for provider-specific ranking before applying ownership.
    rows = await provider.search_memory(query, max_results=k * 4, filters=filters)
    return [record for row in rows if (record := scope.visible(row)) is not None][:k]


def scan_root(manager: ToolManager, requested: str | None, default: str) -> Path:
    """Bind analysis and explicit indexing to active roots before traversal."""
    from penguin.system.execution_context import get_current_execution_context_dict

    ctx = get_current_execution_context_dict() or {}
    path = enforce_execution_path(Path(requested or default))
    roots = [
        ctx.get("project_root") or getattr(manager, "project_root", None),
        ctx.get("workspace_root") or getattr(manager, "workspace_root", None),
        ctx.get("directory") or getattr(manager, "_file_root", None),
    ]
    for root in roots:
        if root and path.is_relative_to(base := Path(root).expanduser().resolve()):
            if _public_path(path.relative_to(base)):
                return path
    raise PermissionError("Directory is outside authorized index roots.")


def _public_path(path: Path) -> bool:
    return all(
        not part.startswith(".") and part.casefold() not in _PRIVATE_DIRS
        for part in path.parts
    )


def note_file(path: Path, notes: Path) -> bool:
    """Limit automatic indexing to regular workspace notes, before hashing."""
    return (
        path.is_relative_to(notes)
        and not excluded_context(path, selected_root=notes)
        and _public_path(path.relative_to(notes))
        and path.suffix.casefold() in {".md", ".markdown", ".txt", ".yaml", ".yml"}
        and not path.is_symlink()
        and path.is_file()
        and path.resolve() == path
        and path.stat().st_size <= _MAX_FILE_BYTES
    )


def index_files(root: Path, extensions: list[str]) -> list[Path]:
    """Select regular, bounded files. Extensions cannot contain path patterns."""
    suffixes = set()
    for item in extensions:
        extension = item.removeprefix("*").removeprefix(".")
        if not extension or not extension.isalnum() or len(extension) > 16:
            raise ValueError("Use simple file extensions for indexing.")
        suffixes.add("." + extension.casefold())
    files = []
    for path in root.rglob("*"):
        if path.suffix.casefold() not in suffixes:
            continue
        if (
            _public_path(path.relative_to(root))
            and not excluded_context(path, selected_root=root)
            and not path.is_symlink()
            and path.is_file()
            and path.resolve() == path
            and path.stat().st_size <= _MAX_FILE_BYTES
        ):
            files.append(path)
    return sorted(files)


class MemoryWriter:
    """Stamp explicitly indexed documents with the caller's memory scope."""

    def __init__(self, provider: Any, scope: MemoryScope) -> None:
        self._provider = provider
        self._scope = scope

    async def add_memory(
        self, *, content: str, metadata: dict[str, Any], categories: list[str]
    ) -> str:
        """Preserve source metadata while binding the authorized caller."""
        return await self._provider.add_memory(
            content=content, metadata=self._scope.bind(metadata), categories=categories
        )
