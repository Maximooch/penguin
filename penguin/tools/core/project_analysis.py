"""Inventory readable project sources separately from Python AST metrics."""

from __future__ import annotations

import ast
import logging
import os
import subprocess
import threading
import warnings
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.security.scoped_paths import enforce_execution_path
from penguin.system.context_hygiene import excluded_context
from penguin.system.tool_environment import build_tool_environment, hosted_tools_enabled
from penguin.tools.core.file_reads import pin_source_directory, read_source_text
from penguin.tools.core.source_files import (
    SOURCE_LANGUAGES,
    WORKSPACE_STORES,
    directory_skip_reason,
)

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["analyze_sources", "parse_python_source"]

logger = logging.getLogger(__name__)
_PARSE_LOCK = threading.RLock()
_MAX_SOURCE_FILES = 10_000
_MAX_DETAILS = 30


def parse_python_source(
    source: str, path: Path, *, report: Callable[[str, int, str], None] | None = None
) -> ast.Module:
    """Attribute parser warnings to the file, preserving syntax exceptions."""
    # Warning filters are process-wide on older Python versions. Keep the
    # override limited to parsing, and serialize our own competing parsers.
    with _PARSE_LOCK:
        filename = str(path)
        captured: list[warnings.WarningMessage] = []
        try:
            with warnings.catch_warnings(record=True) as captured:
                warnings.simplefilter("always", SyntaxWarning)
                warnings.simplefilter("always", DeprecationWarning)
                return ast.parse(source, filename=filename)
        finally:
            for warning in captured:
                if warning.filename != filename:
                    # An unrelated thread may have emitted a warning during parsing.
                    # Forward it to its original handler, never into this report.
                    warnings.showwarning(
                        warning.message,
                        warning.category,
                        warning.filename,
                        warning.lineno,
                        warning.file,
                        warning.line,
                    )
                elif report is None:
                    logger.debug(
                        "%s:%d: %s", path, warning.lineno, warning.category.__name__
                    )
                else:
                    report(
                        warning.category.__name__, warning.lineno, str(warning.message)
                    )


def _git_selection(root: Path) -> set[Path] | None:
    """Use Git as a filter only. Never open a path supplied by its output."""
    env = {
        key: value
        for key, value in build_tool_environment().items()
        if not key.upper().startswith("GIT_")
    }
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    if hosted_tools_enabled():
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    try:
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "submodule.recurse=false",
                "-C",
                str(root),
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
                "-z",
                "--",
            ],
            env=env,
            input=b"",
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    selected = set()
    for raw in result.stdout.split(b"\0"):
        if raw:
            relative = Path(os.fsdecode(raw))
            selected.add(relative)
            selected.update(relative.parents)
    return selected


@dataclass
class _Analysis:
    """Keep exact counts even when diagnostic and path samples are truncated."""

    root: Path
    include_external: bool
    languages: dict[str, Counter[str]] = field(
        default_factory=lambda: defaultdict(Counter)
    )
    python_files: list[dict[str, Any]] = field(default_factory=list)
    imports: Counter[str] = field(default_factory=Counter)
    local_modules: set[str] = field(default_factory=set)
    skipped_files: Counter[str] = field(default_factory=Counter)
    skipped_dirs: Counter[str] = field(default_factory=Counter)
    unsupported: Counter[str] = field(default_factory=Counter)
    directories: list[dict[str, str]] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    diagnostic_count: int = 0

    def skip(self, path: Path, reason: str) -> None:
        self.skipped_dirs[reason] += 1
        if len(self.directories) < _MAX_DETAILS and reason != "permission":
            self.directories.append(
                {"path": path.relative_to(self.root).as_posix(), "reason": reason}
            )

    def diagnose(
        self, path: Path, category: str, line: int | None, message: str
    ) -> None:
        self.diagnostic_count += 1
        if len(self.diagnostics) < _MAX_DETAILS:
            self.diagnostics.append(
                {
                    "path": path.relative_to(self.root).as_posix(),
                    "category": category,
                    "line": line,
                    "message": message[:240],
                }
            )

    def analyze_python(self, path: Path, source: str, lines: int) -> None:
        def report(category: str, line: int, message: str) -> None:
            self.diagnose(path, category, line, message)

        relative = path.relative_to(self.root)
        self.local_modules.add(path.stem)
        self.local_modules.update(relative.parts[:-1])
        try:
            tree = parse_python_source(source, path, report=report)
        except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
            self.skipped_files["python_parse"] += 1
            self.diagnose(
                path,
                type(exc).__name__,
                getattr(exc, "lineno", None),
                exc.msg if isinstance(exc, SyntaxError) else str(exc),
            )
            return

        functions = classes = 0
        imports: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions += 1
            elif isinstance(node, ast.ClassDef):
                classes += 1
            elif isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imports.add("." * node.level + node.module)
                elif node.level:
                    imports.update(
                        "." * node.level + alias.name for alias in node.names
                    )
        self.imports.update(imports)
        self.python_files.append(
            {
                "path": relative.as_posix(),
                "lines": lines,
                "functions": functions,
                "classes": classes,
            }
        )

    def result(self, *, git_applied: bool, git_requested: bool) -> dict[str, Any]:
        imports = [
            {"name": name, "files": count}
            for name, count in self.imports.most_common()
            if self.include_external
            or name.startswith(".")
            or name.partition(".")[0] in self.local_modules
        ]
        language_totals = {
            language: {key: counts[key] for key in ("files", "files_read", "lines")}
            for language, counts in sorted(self.languages.items())
            if counts["files"]
        }
        return {
            "directory": str(self.root),
            "discovery": "git" if git_applied else "walk",
            "gitignore_applied": git_applied,
            "respect_gitignore": git_requested,
            "inventory": {
                **{
                    key: sum(totals[key] for totals in language_totals.values())
                    for key in ("files", "files_read", "lines")
                },
                "by_language": language_totals,
            },
            "python": {
                "files_analyzed": len(self.python_files),
                **{
                    key: sum(entry[key] for entry in self.python_files)
                    for key in ("lines", "functions", "classes")
                },
                "most_common_imports": imports[:5],
                "largest_files": sorted(
                    self.python_files, key=lambda item: -item["lines"]
                )[:10],
            },
            "skipped": {
                "directory_count": sum(self.skipped_dirs.values()),
                "directory_reasons": dict(self.skipped_dirs),
                "directories": self.directories,
                "file_reasons": dict(self.skipped_files),
                "unsupported_extensions": dict(
                    self.unsupported.most_common(_MAX_DETAILS)
                ),
            },
            "diagnostic_count": self.diagnostic_count,
            "diagnostics": self.diagnostics,
        }


def _render(result: dict[str, Any]) -> str:
    inventory = result["inventory"]
    python = result["python"]
    skipped = result["skipped"]
    lines = [
        f"Project Structure Analysis for: {result['directory']}",
        f"Discovery: {result['discovery']}",
    ]
    if result["respect_gitignore"] and not result["gitignore_applied"]:
        lines.append(
            "Git listing unavailable. Filesystem walk did not apply .gitignore."
        )
    lines += [
        "",
        "Source inventory (non-Python languages have file and line counts only)",
        f"Source files: {inventory['files']},"
        f" read: {inventory['files_read']}, lines: {inventory['lines']}",
    ]
    for name, counts in inventory["by_language"].items():
        lines.append(
            f"  {name}: {counts['files']} files, {counts['files_read']} read,"
            f" {counts['lines']} lines"
        )
    lines += [
        "",
        "Python AST metrics (successfully parsed files only)",
        f"Files analyzed: {python['files_analyzed']}",
        f"Total lines: {python['lines']}",
        f"Total functions: {python['functions']}",
        f"Total classes: {python['classes']}",
    ]
    for row in python["largest_files"]:
        lines.append(
            f"  {row['path']}: {row['lines']} lines,"
            f" {row['functions']} functions, {row['classes']} classes"
        )
    if python["most_common_imports"]:
        lines.append("Most common imports:")
        for row in python["most_common_imports"]:
            lines.append(f"  {row['name']}: {row['files']} files")
    lines.extend(
        (
            "",
            f"Skipped directories: {skipped['directory_count']}"
            f" (up to {_MAX_DETAILS} shown)",
        )
    )
    for row in skipped["directories"]:
        lines.append(f"  {row['path']} ({row['reason']})")
    for key, label in (
        ("file_reasons", "Skipped files by reason"),
        ("unsupported_extensions", "Unsupported extensions"),
    ):
        if skipped[key]:
            lines.append(
                label
                + ": "
                + ", ".join(f"{name}={count}" for name, count in skipped[key].items())
            )
    lines.append(
        f"Diagnostics: {result['diagnostic_count']} (up to {_MAX_DETAILS} shown)"
    )
    for row in result["diagnostics"]:
        position = f":{row['line']}" if row["line"] else ""
        lines.append(f"  {row['path']}{position}: {row['category']}: {row['message']}")
    return "\n".join(lines)


def analyze_sources(
    target: Path,
    *,
    include_external: bool,
    respect_gitignore: bool,
    format: str,
    max_python_files: int,
    excluded: frozenset[str],
    allowed: Callable[[Path], bool] | None = None,
    cancelled: Callable[[], bool] | None = None,
    workspace: Path | None = None,
) -> str | dict[str, Any]:
    """Scan selected regular files and report coverage alongside AST metrics."""
    if format not in ("text", "json"):
        raise ValueError("Analysis format must be text or json")
    root = enforce_execution_path(target)
    if not root.exists():
        raise ValueError(f"Directory does not exist: {root}")
    if not root.is_dir():
        raise ValueError(f"Not a directory: {root}")
    if workspace and any(
        root.is_relative_to(workspace / name) for name in WORKSPACE_STORES
    ):
        raise ValueError("Cannot analyze private workspace stores")
    analysis = _Analysis(root, include_external)
    total_files = 0

    def check_cancelled() -> None:
        if cancelled is not None and cancelled():
            raise TimeoutError("Project analysis cancelled")

    check_cancelled()
    selected = _git_selection(root) if respect_gitignore else None

    def walk_error(exc: OSError) -> None:
        analysis.skip(Path(exc.filename or root), "unreadable")

    for current, folders, filenames in os.walk(root, onerror=walk_error):
        check_cancelled()
        base = Path(current)
        retained = []
        for name in sorted(folders):
            path = base / name
            reason = directory_skip_reason(
                path,
                selected_root=root,
                include_external=include_external,
                excluded=excluded,
            )
            if path == workspace or (
                base == workspace and name.casefold() in WORKSPACE_STORES
            ):
                reason = "workspace"
            if (
                not reason
                and selected is not None
                and path.relative_to(root) not in selected
            ):
                reason = "git_ignored_or_empty"
            if not reason and allowed is not None and not allowed(path):
                reason = "permission"
            if reason:
                analysis.skip(path, reason)
            else:
                retained.append(name)
        folders[:] = retained
        if not filenames:
            continue

        try:
            with pin_source_directory(base) as opener:
                for name in sorted(filenames):
                    check_cancelled()
                    path = base / name
                    if selected is not None and path.relative_to(root) not in selected:
                        analysis.skipped_files["git_ignored"] += 1
                        continue
                    if name.casefold().startswith(".env") or excluded_context(
                        path, selected_root=root
                    ):
                        analysis.skipped_files["excluded"] += 1
                        continue
                    language = SOURCE_LANGUAGES.get(path.suffix.lower())
                    if not language:
                        analysis.skipped_files["unsupported"] += 1
                        analysis.unsupported[
                            path.suffix.lower()[:40] or "(no extension)"
                        ] += 1
                        continue
                    if allowed is not None and not allowed(path):
                        analysis.skipped_files["permission"] += 1
                        continue
                    total_files += 1
                    if total_files > _MAX_SOURCE_FILES:
                        raise ValueError(
                            f"Project analysis exceeds {_MAX_SOURCE_FILES} "
                            "source files; narrow the directory."
                        )
                    counts = analysis.languages[language]
                    counts["files"] += 1
                    if language == "Python" and counts["files"] > max_python_files:
                        raise ValueError(
                            f"Project analysis exceeds {max_python_files} "
                            "Python files; narrow the directory."
                        )
                    try:
                        source = read_source_text(path, opener=opener)
                    except (OSError, UnicodeError) as exc:
                        analysis.skipped_files["unreadable"] += 1
                        analysis.diagnose(
                            path,
                            type(exc).__name__,
                            None,
                            "Unreadable, indirect, oversized or non-text source",
                        )
                        continue
                    lines = len(source.splitlines())
                    counts["files_read"] += 1
                    counts["lines"] += lines
                    if language == "Python":
                        analysis.analyze_python(path, source, lines)
        except TimeoutError:
            raise
        except OSError:
            analysis.skip(base, "unreadable")
            folders.clear()

    result = analysis.result(
        git_applied=selected is not None, git_requested=respect_gitignore
    )
    return result if format == "json" else _render(result)
