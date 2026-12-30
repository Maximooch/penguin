"""Shared source-file types and exclusions for grep and project analysis."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from penguin.system.session_paths import is_indirect_path

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from penguin.tools.tool_manager import ToolManager

__all__ = ["SKIP_DIRECTORIES", "SOURCE_LANGUAGES", "read_filter", "skip_directory"]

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


def skip_directory(directory: Path, *, include_external: bool = False) -> bool:
    """Check a descendant before walking it. A directly selected root is exempt."""
    name = directory.name.casefold()
    if name in SKIP_DIRECTORIES or name.startswith(".env"):
        return True
    try:
        return is_indirect_path(directory) or (
            not include_external
            and (name in _EXTERNAL_DIRECTORIES or (directory / ".git").exists())
        )
    except OSError:
        return True
