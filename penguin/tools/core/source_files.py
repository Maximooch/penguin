"""Shared source-file types and exclusions for grep and project analysis."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from penguin.system.context_hygiene import excluded_context
from penguin.system.session_paths import is_indirect_path

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from penguin.tools.tool_manager import ToolManager

__all__ = [
    "SKIP_DIRECTORIES",
    "SOURCE_LANGUAGES",
    "WORKSPACE_STORES",
    "directory_skip_reason",
    "read_filter",
    "skip_directory",
]

WORKSPACE_STORES = frozenset(
    {"conversations", "memory_db", "checkpoints", "logs", "server-logs"}
)

SOURCE_LANGUAGES = {
    ".c": "C",
    ".cc": "C++",
    ".cpp": "C++",
    ".cs": "C#",
    ".css": "CSS",
    ".cxx": "C++",
    ".dart": "Dart",
    ".ex": "Elixir",
    ".exs": "Elixir",
    ".go": "Go",
    ".h": "C/C++ headers",
    ".hpp": "C++",
    ".html": "HTML",
    ".java": "Java",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".kt": "Kotlin",
    ".lua": "Lua",
    ".mjs": "JavaScript",
    ".php": "PHP",
    ".ps1": "PowerShell",
    ".py": "Python",
    ".pyi": "Python",
    ".rb": "Ruby",
    ".rs": "Rust",
    ".scala": "Scala",
    ".sh": "Shell",
    ".sql": "SQL",
    ".svelte": "Svelte",
    ".swift": "Swift",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".vue": "Vue",
    ".zig": "Zig",
}
SKIP_DIRECTORIES = frozenset(
    {
        ".cache",
        ".git",
        ".hg",
        ".mypy_cache",
        ".next",
        ".penguin",
        ".penguin_shadow_worktree",
        ".pytest_cache",
        ".ruff_cache",
        ".svn",
        ".tox",
        ".venv",
        ".worktrees",
        "__pycache__",
        "build",
        "coverage",
        "dist",
        "logs",
        "node_modules",
        "penguin_venv",
        "server-logs",
        "site-packages",
        "target",
        "tool-results",
        "venv",
    }
)
_EXTERNAL_DIRECTORIES = frozenset({"reference", "references", "third_party", "vendor"})


def read_filter(
    manager: ToolManager, context: dict[str, Any], tool_name: str
) -> Callable[[Path], bool] | None:
    """Apply agent restrictions and configured policies to each discovered path."""
    if not manager._permission_enabled:
        return None
    identity = context.get("agent_id") or "default"
    policy = manager.agent_policies.get(identity)
    enforcer = manager.permission_enforcer
    root = context.get("project_root") or context.get("directory")
    scope = {**context, "tool_name": tool_name}

    def allowed(path: Path) -> bool:
        if not policy or not enforcer:
            return False
        permitted, _ = policy.agent_config.is_path_allowed(str(path), root)
        return permitted and enforcer.allows_discovered_read(str(path), scope)

    return allowed


def directory_skip_reason(
    directory: Path,
    *,
    selected_root: Path | None = None,
    include_external: bool = False,
    excluded: frozenset[str] = SKIP_DIRECTORIES,
) -> str | None:
    """Explain why a descendant was pruned, keeping direct root selection explicit."""
    name = directory.name.casefold()
    if (
        name in excluded
        or name.startswith(".env")
        or excluded_context(directory, selected_root=selected_root)
    ):
        return "excluded"
    try:
        if is_indirect_path(directory):
            return "indirect"
        if not include_external and (
            name in _EXTERNAL_DIRECTORIES or (directory / ".git").exists()
        ):
            return "external"
    except OSError:
        return "unreadable"
    return None


def skip_directory(
    directory: Path,
    *,
    selected_root: Path | None = None,
    include_external: bool = False,
) -> bool:
    """Check a descendant before walking it. A directly selected root is exempt."""
    return (
        directory_skip_reason(
            directory, selected_root=selected_root, include_external=include_external
        ) is not None
    )
