from __future__ import annotations

import base64
import difflib
import json
import logging
import subprocess
import io
import os
import traceback
from pathlib import Path

from penguin.system.tool_environment import build_tool_environment
from penguin.utils.path_utils import enforce_allowed_path, get_default_write_root
import fnmatch
import time
from collections import defaultdict
from typing import Optional

from PIL import Image  # type: ignore


_ANALYZE_PROJECT_MAX_FILES = 2_000
_ANALYZE_PROJECT_SKIP_DIRS = {
    ".git",
    ".venv",
    ".worktrees",
    "__pycache__",
    "node_modules",
    "venv",
}


def create_folder(path: str, workspace_path: Optional[str] = None) -> str:
    try:
        root_env = os.environ.get("PENGUIN_WRITE_ROOT", "").lower()
        root_pref = (
            root_env
            if root_env in ("project", "workspace")
            else get_default_write_root()
        )
        safe_path = enforce_allowed_path(
            Path(path),
            root_pref=root_pref,
            cwd_override=workspace_path,
        )
        os.makedirs(safe_path, exist_ok=True)
        return f"Folder created: {os.path.abspath(safe_path)}"
    except Exception as e:
        return f"Error creating folder: {str(e)}"


def create_file(
    path: str,
    content: str = "",
    workspace_path: Optional[str] = None,
) -> str:
    try:
        logging.getLogger(__name__).debug(
            f"Attempting to create file at: {os.path.abspath(path)}"
        )
        logging.getLogger(__name__).debug(f"Current working directory: {os.getcwd()}")

        root_env = os.environ.get("PENGUIN_WRITE_ROOT", "").lower()
        root_pref = (
            root_env
            if root_env in ("project", "workspace")
            else get_default_write_root()
        )
        safe_path = enforce_allowed_path(
            Path(path),
            root_pref=root_pref,
            cwd_override=workspace_path,
        )
        safe_path.parent.mkdir(parents=True, exist_ok=True)
        with open(safe_path, "w") as f:
            f.write(content)
        return f"File created successfully at {os.path.abspath(safe_path)}"
    except Exception as e:
        return f"Error creating file: {str(e)}\nStack trace: {traceback.format_exc()}"


def generate_and_apply_diff(
    original_content,
    new_content,
    full_path,
    encoding,
    workspace_path=None,
):
    logging.getLogger(__name__).debug(
        f"Applying diff to {full_path} with encoding {encoding}"
    )
    display_path = _diff_display_path(
        str(full_path),
        Path(full_path).resolve(),
        workspace_path,
    )
    diff = list(
        difflib.unified_diff(
            original_content.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=f"a/{display_path}",
            tofile=f"b/{display_path}",
            n=3,
        )
    )

    if not diff:
        return "No changes detected."

    try:
        root_env = os.environ.get("PENGUIN_WRITE_ROOT", "").lower()
        root_pref = (
            root_env
            if root_env in ("project", "workspace")
            else get_default_write_root()
        )
        safe_full = enforce_allowed_path(
            Path(full_path), root_pref=root_pref, cwd_override=workspace_path
        )
        with open(safe_full, "w", encoding=encoding) as f:
            f.write(new_content)
        return f"Changes applied to {safe_full}:\n" + "".join(diff)
    except Exception as e:
        return f"Error applying changes: {str(e)}"


def write_to_file(path, content):
    full_path = path
    encodings = ["utf-8", "latin-1", "utf-16"]

    for encoding in encodings:
        try:
            if os.path.exists(full_path):
                root_env = os.environ.get("PENGUIN_WRITE_ROOT", "").lower()
                root_pref = (
                    root_env
                    if root_env in ("project", "workspace")
                    else get_default_write_root()
                )
                safe_full = enforce_allowed_path(Path(full_path), root_pref=root_pref)
                with open(safe_full, encoding=encoding) as f:
                    original_content = f.read()
                result = generate_and_apply_diff(
                    original_content, content, str(safe_full), encoding
                )
            else:
                root_env = os.environ.get("PENGUIN_WRITE_ROOT", "").lower()
                root_pref = (
                    root_env
                    if root_env in ("project", "workspace")
                    else get_default_write_root()
                )
                safe_full = enforce_allowed_path(Path(full_path), root_pref=root_pref)
                with open(safe_full, "w", encoding=encoding) as f:
                    f.write(content)
                result = f"New file created and content written to: {safe_full}"
            # Return after successful write
            return result
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        except Exception as e:
            logging.getLogger(__name__).debug(
                f"Error with encoding '{encoding}': {str(e)}"
            )
            continue
    return f"Error writing to file: Unable to encode with encodings: {', '.join(encodings)}"


def read_file(path):
    full_path = path
    encodings = ["utf-8", "latin-1", "utf-16"]
    for encoding in encodings:
        try:
            safe_full = enforce_allowed_path(Path(full_path), root_pref="auto")
            with open(safe_full, encoding=encoding) as f:
                content = f.read()
            return content
        except UnicodeDecodeError:
            continue
        except Exception as e:
            return f"Error reading file: {str(e)}"
    return (
        f"Error reading file: Unable to decode with encodings: {', '.join(encodings)}"
    )


def list_files(path="."):
    try:
        full_path = os.path.normpath(path)

        if not os.path.exists(full_path):
            return f"Error: Directory does not exist: {path}"

        if not os.path.isdir(full_path):
            return f"Error: Not a directory: {path}"

        files = os.listdir(full_path)
        return "\n".join(
            [
                f"{f} ({'directory' if os.path.isdir(os.path.join(full_path, f)) else 'file'})"
                for f in files
            ]
        )
    except Exception as e:
        return f"Error listing files: {str(e)}"


def find_file(filename: str, search_path: str = ".") -> list[str]:
    full_search_path = Path(search_path)
    matches = list(full_search_path.rglob(filename))
    return [str(path.relative_to(full_search_path)) for path in matches]


def encode_image_to_base64(image_path):
    try:
        with Image.open(image_path) as img:
            max_size = (1024, 1024)
            img.thumbnail(max_size, Image.DEFAULT_STRATEGY)
            if img.mode != "RGB":
                img = img.convert("RGB")
            img_byte_arr = io.BytesIO()
            img.save(img_byte_arr, format="JPEG")
            return base64.b64encode(img_byte_arr.getvalue()).decode("utf-8")
    except Exception as e:
        return f"Error encoding image: {str(e)}"


# =============================================================================
# ENHANCED TOOLS - WITH CLEAR PATH FEEDBACK
# =============================================================================


def list_files_filtered(
    path=".",
    ignore_patterns=None,
    group_by_type=False,
    show_hidden=False,
    workspace_path=None,
):
    """
    Enhanced file listing with filtering and optional grouping.
    Always prints the actual path being listed to prevent path confusion.
    """
    try:
        # Handle workspace-relative paths
        if workspace_path and not os.path.isabs(path):
            target_path = Path(workspace_path) / path
        else:
            target_path = Path(path)

        target_path = target_path.resolve()

        # Log for debugging (not shown to user)
        logging.getLogger(__name__).debug(f"Listing files in: {target_path}")
        try:
            logging.getLogger(__name__).info(
                "list_files_filtered root=%s path=%s", workspace_path, target_path
            )
        except Exception:
            pass

        if not target_path.exists():
            return f"Error: Directory does not exist: {target_path}"

        if not target_path.is_dir():
            return f"Error: Not a directory: {target_path}"

        # Default ignore patterns to avoid clutter
        default_ignores = [
            ".git",
            "__pycache__",
            "*.pyc",
            ".DS_Store",
            "node_modules",
            ".pytest_cache",
            "*.egg-info",
            ".env",
            ".venv",
            "venv",
            ".mypy_cache",
            ".tox",
            "dist",
            "build",
            ".idea",
            ".vscode",
        ]

        all_ignores = default_ignores + (ignore_patterns or [])

        # Collect files with metadata
        files_data = []
        for item in target_path.iterdir():
            # Skip hidden files unless requested
            if not show_hidden and item.name.startswith("."):
                continue

            # Check ignore patterns
            if any(fnmatch.fnmatch(item.name, pattern) for pattern in all_ignores):
                continue

            try:
                stat_info = item.stat()
                file_info = {
                    "name": item.name,
                    "type": "directory" if item.is_dir() else "file",
                    "size": stat_info.st_size if item.is_file() else 0,
                    "modified": time.ctime(stat_info.st_mtime),
                    "path": str(item),
                }
                files_data.append(file_info)
            except (OSError, PermissionError):
                # Skip files we can't access
                continue

        if not files_data:
            return f"No files found in: {target_path}"

        # Sort by type (directories first), then by name
        files_data.sort(key=lambda x: (x["type"] == "file", x["name"].lower()))

        if group_by_type:
            # Group by file extension
            grouped = defaultdict(list)
            for file_info in files_data:
                if file_info["type"] == "directory":
                    grouped["directories"].append(file_info)
                else:
                    ext = Path(file_info["name"]).suffix.lower() or "no_extension"
                    grouped[ext].append(file_info)

            result = [f"Files in: {target_path}\n"]
            for group, items in grouped.items():
                result.append(f"\n{group.upper()}:")
                for item in items:
                    if item["type"] == "file":
                        result.append(f"  {item['name']} ({item['size']} bytes)")
                    else:
                        result.append(f"  {item['name']}/")
            return "\n".join(result)
        else:
            # Simple list format
            result = [f"Files in: {target_path}\n"]
            for item in files_data:
                if item["type"] == "file":
                    result.append(f"{item['name']} ({item['size']} bytes)")
                else:
                    result.append(f"{item['name']}/")
            return "\n".join(result)

    except Exception as e:
        return f"Error listing files in {path}: {str(e)}"


def enhanced_diff(file1, file2, context_lines=3, semantic=True):
    """
    Enhanced diff with semantic analysis and clear path feedback.
    """
    try:
        # Convert to pathlib for robust path handling
        path1 = Path(file1).resolve()
        path2 = Path(file2).resolve()

        # Log for debugging (not shown to user)
        logging.getLogger(__name__).debug(f"Comparing files: {path1} vs {path2}")

        # Check if files exist
        if not path1.exists():
            return f"Error: File does not exist: {path1}"
        if not path2.exists():
            return f"Error: File does not exist: {path2}"

        # Read file contents
        try:
            content1 = path1.read_text(encoding="utf-8")
            content2 = path2.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            # Try other encodings
            for encoding in ["latin-1", "utf-16"]:
                try:
                    content1 = path1.read_text(encoding=encoding)
                    content2 = path2.read_text(encoding=encoding)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                return "Error: Unable to decode files with common encodings"

        # Generate unified diff
        diff = list(
            difflib.unified_diff(
                content1.splitlines(keepends=True),
                content2.splitlines(keepends=True),
                fromfile=str(path1),
                tofile=str(path2),
                n=context_lines,
            )
        )

        if not diff:
            return f"No differences found between:\n  {path1}\n  {path2}"

        # For Python files, add semantic analysis
        if semantic and path1.suffix == ".py" and path2.suffix == ".py":
            try:
                import ast

                tree1 = ast.parse(content1)
                tree2 = ast.parse(content2)

                # Extract function and class definitions
                def extract_definitions(tree):
                    functions = []
                    classes = []
                    for node in ast.walk(tree):
                        if isinstance(node, ast.FunctionDef):
                            functions.append(node.name)
                        elif isinstance(node, ast.ClassDef):
                            classes.append(node.name)
                    return functions, classes

                funcs1, classes1 = extract_definitions(tree1)
                funcs2, classes2 = extract_definitions(tree2)

                # Analyze semantic changes
                semantic_info = []

                added_funcs = set(funcs2) - set(funcs1)
                removed_funcs = set(funcs1) - set(funcs2)
                added_classes = set(classes2) - set(classes1)
                removed_classes = set(classes1) - set(classes2)

                if added_funcs:
                    semantic_info.append(f"Added functions: {', '.join(added_funcs)}")
                if removed_funcs:
                    semantic_info.append(
                        f"Removed functions: {', '.join(removed_funcs)}"
                    )
                if added_classes:
                    semantic_info.append(f"Added classes: {', '.join(added_classes)}")
                if removed_classes:
                    semantic_info.append(
                        f"Removed classes: {', '.join(removed_classes)}"
                    )

                if semantic_info:
                    semantic_summary = "\n".join(semantic_info)
                    return f"Semantic changes:\n{semantic_summary}\n\nDetailed diff:\n{''.join(diff)}"
            except SyntaxError:
                # Fall back to regular diff if syntax error
                pass

        return f"Diff between {path1} and {path2}:\n{''.join(diff)}"

    except Exception as e:
        return f"Error comparing files: {str(e)}"


def find_files_enhanced(
    pattern, search_path=".", include_hidden=False, file_type=None, workspace_path=None
):
    """
    Enhanced file finding with pattern matching and filtering.
    Always prints the search path to prevent confusion.
    """
    try:
        # Handle workspace-relative paths
        if workspace_path and not os.path.isabs(search_path):
            target_path = Path(workspace_path) / search_path
        else:
            target_path = Path(search_path)

        target_path = target_path.resolve()

        # Log for debugging (not shown to user)
        logging.getLogger(__name__).debug(
            f"Searching for '{pattern}' in: {target_path}"
        )

        if not target_path.exists():
            return f"Error: Search path does not exist: {target_path}"

        if not target_path.is_dir():
            return f"Error: Search path is not a directory: {target_path}"

        # Use glob for pattern matching
        matches = []

        # Search recursively
        for item in target_path.rglob(pattern):
            # Skip hidden files unless requested
            if not include_hidden and any(part.startswith(".") for part in item.parts):
                continue

            # Filter by type if specified
            if file_type:
                if file_type == "file" and not item.is_file():
                    continue
                elif file_type == "directory" and not item.is_dir():
                    continue

            # Get relative path for cleaner output
            try:
                relative_path = item.relative_to(target_path)
                matches.append(
                    {
                        "path": str(relative_path),
                        "full_path": str(item),
                        "type": "directory" if item.is_dir() else "file",
                        "size": item.stat().st_size if item.is_file() else 0,
                    }
                )
            except ValueError:
                # Item is not relative to target_path
                matches.append(
                    {
                        "path": str(item),
                        "full_path": str(item),
                        "type": "directory" if item.is_dir() else "file",
                        "size": item.stat().st_size if item.is_file() else 0,
                    }
                )

        if not matches:
            return f"No files matching '{pattern}' found in: {target_path}"

        # Sort by path
        matches.sort(key=lambda x: x["path"])

        # Format results
        result = [f"Found {len(matches)} matches for '{pattern}' in: {target_path}\n"]
        for match in matches:
            if match["type"] == "file":
                result.append(f"  {match['path']} ({match['size']} bytes)")
            else:
                result.append(f"  {match['path']}/")

        return "\n".join(result)

    except Exception as e:
        return f"Error searching for files: {str(e)}"


def analyze_project_structure(
    directory=".",
    include_external=False,
    workspace_path=None,
    respect_gitignore=True,
):
    """
    Analyze project structure and dependencies.
    Always prints the directory being analyzed.
    """
    try:
        # Handle workspace-relative paths
        if workspace_path and not os.path.isabs(directory):
            target_path = Path(workspace_path) / directory
        else:
            target_path = Path(directory)

        target_path = target_path.resolve()

        # Log for debugging (not shown to user)
        logging.getLogger(__name__).debug(
            f"Analyzing project structure in: {target_path}"
        )

        if not target_path.exists():
            return f"Error: Directory does not exist: {target_path}"

        if not target_path.is_dir():
            return f"Error: Not a directory: {target_path}"

        python_files = None
        if respect_gitignore:
            try:
                git_files = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(target_path),
                        "ls-files",
                        "--cached",
                        "--others",
                        "--exclude-standard",
                        "--",
                        "*.py",
                    ],
                    env=build_tool_environment(),
                    capture_output=True,
                    text=True,
                )
            except OSError:
                git_files = None
            if git_files is not None and git_files.returncode == 0:
                python_files = [
                    target_path / path
                    for path in git_files.stdout.splitlines()
                    if path
                ]

        if python_files is None:
            python_files = []
            for root, dirs, files in os.walk(target_path):
                dirs[:] = [
                    name for name in dirs if name not in _ANALYZE_PROJECT_SKIP_DIRS
                ]
                python_files.extend(
                    Path(root) / name for name in files if name.endswith(".py")
                )
                if len(python_files) > _ANALYZE_PROJECT_MAX_FILES:
                    break

        if len(python_files) > _ANALYZE_PROJECT_MAX_FILES:
            return (
                "Error: Project analysis exceeds "
                f"{_ANALYZE_PROJECT_MAX_FILES} Python files; narrow the directory."
            )

        if not python_files:
            return f"No Python files found in: {target_path}"

        # Analyze structure
        import ast

        dependency_graph = defaultdict(set)
        all_functions = []
        all_classes = []
        file_stats = {}

        for py_file in python_files:
            try:
                content = py_file.read_text(encoding="utf-8")
                tree = ast.parse(content)

                # Get relative path for cleaner output
                relative_path = py_file.relative_to(target_path)

                # Count lines
                lines = len(content.splitlines())

                # Extract imports
                imports = []
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            imports.append(alias.name)
                    elif isinstance(node, ast.ImportFrom):
                        if node.module:
                            imports.append(node.module)

                # Extract functions and classes
                functions = []
                classes = []
                for node in ast.walk(tree):
                    if isinstance(node, ast.FunctionDef):
                        functions.append(node.name)
                        all_functions.append(f"{relative_path}:{node.name}")
                    elif isinstance(node, ast.ClassDef):
                        classes.append(node.name)
                        all_classes.append(f"{relative_path}:{node.name}")

                # Store file stats
                file_stats[str(relative_path)] = {
                    "lines": lines,
                    "functions": len(functions),
                    "classes": len(classes),
                    "imports": len(imports),
                }

                # Build dependency graph
                for imp in imports:
                    if include_external or not _is_external_import(imp):
                        dependency_graph[str(relative_path)].add(imp)

            except (SyntaxError, UnicodeDecodeError):
                # Skip files we can't parse
                continue

        # Generate summary
        total_lines = sum(stats["lines"] for stats in file_stats.values())
        total_functions = len(all_functions)
        total_classes = len(all_classes)

        result = [
            f"Project Structure Analysis for: {target_path}",
            f"Files analyzed: {len(file_stats)}",
            f"Total lines: {total_lines}",
            f"Total functions: {total_functions}",
            f"Total classes: {total_classes}",
            "",
            "File breakdown:",
        ]

        # Sort files by lines (largest first)
        sorted_files = sorted(
            file_stats.items(), key=lambda x: x[1]["lines"], reverse=True
        )

        for file_path, stats in sorted_files[:10]:  # Show top 10
            result.append(
                f"  {file_path}: {stats['lines']} lines, {stats['functions']} functions, {stats['classes']} classes"
            )

        if len(sorted_files) > 10:
            result.append(f"  ... and {len(sorted_files) - 10} more files")

        # Show most common imports
        if dependency_graph:
            all_imports = []
            for imports in dependency_graph.values():
                all_imports.extend(imports)

            from collections import Counter

            common_imports = Counter(all_imports).most_common(5)

            result.append("")
            result.append("Most common imports:")
            for imp, count in common_imports:
                result.append(f"  {imp}: {count} files")

        return "\n".join(result)

    except Exception as e:
        return f"Error analyzing project structure: {str(e)}"


def _is_external_import(import_name):
    """Check if an import is external (not local to the project)."""
    external_patterns = [
        "os",
        "sys",
        "json",
        "asyncio",
        "logging",
        "pathlib",
        "datetime",
        "time",
        "typing",
        "collections",
        "itertools",
        "functools",
        "operator",
        "math",
        "requests",
        "httpx",
        "flask",
        "django",
        "fastapi",
        "numpy",
        "pandas",
        "torch",
        "tensorflow",
        "sklearn",
        "matplotlib",
        "seaborn",
        "pytest",
        "unittest",
        "mock",
        "click",
        "argparse",
    ]
    return any(import_name.startswith(pattern) for pattern in external_patterns)


def _strip_diff_fences(diff_content: str) -> str:
    """Remove surrounding ``` fences from diff content if present."""
    if not diff_content:
        return diff_content
    stripped = diff_content.strip()
    if not stripped.startswith("```"):
        return diff_content

    lines = stripped.splitlines()
    if len(lines) < 2:
        return diff_content
    if not lines[-1].strip().startswith("```"):
        return diff_content

    inner = "\n".join(lines[1:-1])
    return inner.strip("\n")


def _build_single_file_patch(
    file_path: str, diff_content: str, workspace_path: str | None
) -> str:
    """Ensure unified diff has headers for a single file patch."""
    lines = diff_content.splitlines()
    if any(line.startswith("--- ") for line in lines):
        return diff_content if diff_content.endswith("\n") else diff_content + "\n"

    rel_path = file_path
    try:
        path_obj = Path(file_path)
        if path_obj.is_absolute() and workspace_path:
            rel_path = str(
                path_obj.resolve().relative_to(Path(workspace_path).resolve())
            )
    except Exception:
        rel_path = file_path

    rel_path = _strip_prefix(rel_path)
    patch = [f"--- a/{rel_path}", f"+++ b/{rel_path}"]
    patch.append(diff_content.lstrip("\n"))
    return "\n".join(patch) + "\n"


def _format_single_file_patch_for_display(
    file_path: str,
    diff_content: str,
    workspace_path: Optional[str] = None,
) -> str:
    """Normalize single-file patch text for user-facing output."""
    normalized = _strip_diff_fences(diff_content)
    try:
        resolved_path = Path(file_path).resolve()
    except Exception:
        resolved_path = Path(file_path)
    display_path = _diff_display_path(file_path, resolved_path, workspace_path)

    lines = normalized.splitlines()
    if len(lines) >= 2 and lines[0].startswith("--- ") and lines[1].startswith("+++"):
        rebuilt = [f"--- a/{display_path}", f"+++ b/{display_path}"]
        rebuilt.extend(lines[2:])
        return "\n".join(rebuilt) + "\n"

    if any(line.startswith("@@") for line in lines):
        rebuilt = [f"--- a/{display_path}", f"+++ b/{display_path}"]
        rebuilt.extend(lines)
        return "\n".join(rebuilt) + "\n"

    return _build_single_file_patch(display_path, normalized, None)


def apply_diff_to_file(
    file_path: str,
    diff_content: str,
    backup: bool = True,
    workspace_path: str | None = None,
    return_json: bool = False,
    allow_fallback: bool = True,
) -> str:
    """Apply exactly one validated unified diff through the shared edit path."""
    from penguin.tools.editing.legacy_multifile import FileEdit, MultiEdit

    del backup  # Compatibility flag. Snapshots are always in memory.
    target = Path(file_path).expanduser()
    root = (
        Path(workspace_path)
        if workspace_path
        else target.parent
        if target.is_absolute()
        else Path.cwd()
    ).resolve()
    if not target.is_absolute():
        target = root / target
    if not target.exists():
        return f"Error: File does not exist: {target}"
    editor = MultiEdit(str(root))
    result = editor.apply_sections(
        [FileEdit(str(target), diff_content, require_existing=True)],
        dry_run=False,
        allow_git=allow_fallback,
    )
    if not result.success:
        if return_json and result.details:
            return json.dumps(result.details)
        return f"Error applying diff: {result.error_messages['apply']}"
    if return_json:
        return json.dumps(
            {
                **result.details,
                "file": result.files_edited[0],
                "backup_created": False,
                "analysis": _analyze_diff(diff_content),
            }
        )
    rendered = _format_single_file_patch_for_display(
        str(file_path), diff_content, workspace_path
    )
    summary = f"Successfully applied diff to {target}"
    return f"{summary}\n{rendered}" if rendered else summary


def _apply_unified_diff(
    original_content: str, diff_content: str
) -> str | dict[str, str]:
    """Validate each hunk against one immutable input, preserving final newlines."""
    import re

    original = original_content.splitlines(keepends=True)
    normalized = [line.rstrip("\r\n") for line in original]
    lines = diff_content.splitlines()
    result: list[str] = []
    cursor = 0
    index = 0
    while index < len(lines) and not lines[index].startswith("@@"):
        index += 1
    if index == len(lines):
        return {"error": "Missing unified hunk"}

    while index < len(lines):
        header = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", lines[index])
        if not header:
            return {"error": "Invalid unified hunk header"}
        old_count = int(header[2] or "1")
        new_count = int(header[4] or "1")
        # A zero-length old range inserts after its stated line number.
        start = int(header[1]) - (1 if old_count else 0)
        index += 1
        expected: list[str] = []
        replacement: list[str] = []
        while index < len(lines) and not lines[index].startswith("@@"):
            line = lines[index]
            index += 1
            if not line or line[0] not in " +-":
                return {"error": "Unexpected unified diff line"}
            tag, value = line[0], line[1:]
            end = "\n"
            if index < len(lines) and lines[index] == r"\ No newline at end of file":
                end = ""
                index += 1
            if tag in " -":
                expected.append(value)
            if tag in " +":
                replacement.append(value + end)
        if len(expected) != old_count or len(replacement) != new_count:
            return {"error": "Unified hunk lengths do not match its header"}
        if expected and normalized[start : start + old_count] != expected:
            # An offset is safe to recover only when the complete block is unique.
            matches = [
                pos
                for pos in range(cursor, len(original) - old_count + 1)
                if normalized[pos : pos + old_count] == expected
            ]
            if len(matches) != 1:
                return {
                    "error": "Context mismatch or ambiguous hunk while applying diff"
                }
            start = matches[0]
        if start < cursor or start + old_count > len(original):
            return {"error": "Overlapping or out-of-range unified hunk"}
        result.extend(original[cursor:start])
        result.extend(replacement)
        cursor = start + old_count

    result.extend(original[cursor:])
    return "".join(result)


def _analyze_diff(diff_content: str) -> dict:
    """Return a simple analysis dict: hunks, adds, dels, contexts."""
    adds = dels = ctx = hunks = 0
    for line in diff_content.splitlines():
        if line.startswith("@@"):
            hunks += 1
        elif line.startswith("+") and not line.startswith("+++"):
            adds += 1
        elif line.startswith("-") and not line.startswith("---"):
            dels += 1
        elif line.startswith(" "):
            ctx += 1
    return {"hunks": hunks, "adds": adds, "dels": dels, "context": ctx}


def preview_unified_diff(diff_content: str) -> str:
    """Produce a human-friendly summary of a unified diff's hunks and line ops."""
    a = _analyze_diff(diff_content)
    parts = [
        "Diff preview:",
        f"  hunks: {a['hunks']}",
        f"  additions: {a['adds']}",
        f"  deletions: {a['dels']}",
        f"  context: {a['context']}",
    ]
    return "\n".join(parts)


def _split_multifile_unified_patch(patch_text: str) -> list[dict[str, str]]:
    """Keep each Git preamble and pair of headers with its own hunks."""
    sections: list[dict[str, str]] = []
    prefix: list[str] = []
    current: list[str] = []
    old = new = ""
    lines = _strip_diff_fences(patch_text).splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith("diff --git "):
            if current:
                sections.append({"from": old, "to": new, "content": "\n".join(current)})
                current = []
            prefix = [line]
        elif line.startswith("--- "):
            if index + 1 >= len(lines) or not lines[index + 1].startswith("+++ "):
                if not current:
                    return []
                current.append(line)
            else:
                if current:
                    sections.append(
                        {"from": old, "to": new, "content": "\n".join(current)}
                    )
                index += 1
                old, new = line[4:].strip(), lines[index][4:].strip()
                if not old or not new:
                    return []
                current = [*prefix, line, lines[index]]
                prefix = []
        elif current:
            current.append(line)
        else:
            prefix.append(line)
        index += 1
    if current:
        sections.append({"from": old, "to": new, "content": "\n".join(current)})
    elif prefix:
        return []
    return sections


def _strip_prefix(path_str: str) -> str:
    # Drop common diff prefixes like a/ and b/
    if path_str.startswith("a/") or path_str.startswith("b/"):
        return path_str[2:]
    return path_str


def apply_unified_patch(
    patch_text: str,
    workspace_path: str | None = None,
    backup: bool = True,
    return_json: bool = False,
) -> str:
    """Apply all unified sections once, preflighting every normal file edit."""
    from penguin.tools.editing.legacy_multifile import FileEdit, MultiEdit

    del backup  # Never write backup files into a checkout.
    sections = _split_multifile_unified_patch(patch_text)
    if not sections:
        return "Error applying diff: No valid file patches found"
    base = Path(workspace_path or ".").resolve()
    edits = []
    for section in sections:
        name = section["from"] if section["to"] == "/dev/null" else section["to"]
        path = base / _strip_prefix(name)
        edits.append(FileEdit(str(path), section["content"]))
    result = MultiEdit(str(base)).apply_sections(edits, dry_run=False)
    if return_json and result.details:
        return json.dumps(result.details)
    if not result.success:
        if result.details.get("status") == "conflict":
            return (
                "Conflict applying patch via git --3way. Conflicted files: "
                + ", ".join(result.details["conflicted"])
            )
        return f"Error applying diff: {result.error_messages['apply']}"
    return f"Successfully applied patch to {len(result.files_edited)} file(s)"


def generate_diff_patch(original_content, new_content, file_path="file"):
    """
    Generate a unified diff patch that can be applied with apply_diff_to_file.
    """
    diff = list(
        difflib.unified_diff(
            original_content.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=f"a/{file_path}",
            tofile=f"b/{file_path}",
            n=3,
        )
    )

    # difflib emits unterminated records for files without a final newline.
    # Keep those records separate and encode the missing newline explicitly.
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in diff
    )


def _diff_display_path(
    requested_path: str,
    resolved_path: Path,
    workspace_path: Optional[str] = None,
) -> str:
    """Render patch paths with Git-compatible separators on every platform."""
    path = resolved_path
    if isinstance(requested_path, str) and requested_path.strip():
        path = Path(requested_path.strip())
        if not path.is_absolute():
            return path.as_posix()
    if workspace_path:
        try:
            return path.resolve().relative_to(Path(workspace_path).resolve()).as_posix()
        except (OSError, RuntimeError, ValueError):
            # An external file cannot be expressed relative to this workspace.
            return path.as_posix()
    return path.as_posix()


def edit_file_with_pattern(
    file_path, search_pattern, replacement, backup=True, workspace_path=None
):
    """
    Edit a file by searching for a pattern and replacing it.
    This is another way to edit files programmatically.
    """
    try:
        # Handle workspace-relative paths
        if workspace_path and not os.path.isabs(file_path):
            target_path = Path(workspace_path) / file_path
        else:
            target_path = Path(file_path)

        target_path = target_path.resolve()

        # Log for debugging (not shown to user)
        logging.getLogger(__name__).debug(
            f"Editing file with pattern replacement: {target_path}"
        )

        if not target_path.exists():
            return f"Error: File does not exist: {target_path}"

        # Legacy backup flag is accepted for compatibility; no repo-local
        # .bak file is created.

        # Read, modify, and write content
        try:
            original_content = target_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            for encoding in ["latin-1", "utf-16"]:
                try:
                    original_content = target_path.read_text(encoding=encoding)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                return "Error: Unable to decode file with common encodings"

        # Apply pattern replacement
        import re

        try:
            # Validate regex pattern before applying
            re.compile(search_pattern)
            modified_content = re.sub(search_pattern, replacement, original_content)
        except re.error as regex_err:
            error_hint = (
                f"Invalid regex pattern: {regex_err}\n\n"
                f"Common fixes:\n"
                f"- Escape special chars: . ^ $ * + ? {{ }} [ ] \\ | ( )\n"
                f"- Use \\\\( to match literal parenthesis\n"
                f"- Use \\\\. to match literal dot\n"
                f"- Check for unbalanced parentheses or brackets\n\n"
                f"Your pattern: {search_pattern}"
            )
            return f"Error editing file: {error_hint}"

        # Check if anything changed
        if modified_content == original_content:
            logging.getLogger(__name__).debug(f"No changes made to: {target_path}")
            return f"No matches found for pattern in {target_path}"

        # Write modified content back
        target_path.write_text(modified_content, encoding="utf-8")

        logging.getLogger(__name__).debug(
            f"Pattern replacement applied to: {target_path}"
        )

        # Generate diff to show what changed
        diff = generate_diff_patch(
            original_content,
            modified_content,
            _diff_display_path(file_path, target_path, workspace_path),
        )

        return f"Successfully edited {target_path}:\n{diff}"

    except Exception as e:
        return f"Error editing file: {str(e)}"


def edit_file_at_line(
    file_path,
    line_number,
    new_content,
    operation="replace",
    backup=True,
    workspace_path=None,
):
    """
    Edit a file at a specific line number.
    This makes it easy to target specific lines for editing.

    Args:
        file_path: Path to the file to edit
        line_number: Line number to edit (1-based)
        new_content: New content for the line
        operation: "replace", "insert_before", "insert_after", or "delete"
        backup: Deprecated compatibility flag; ignored.
        workspace_path: Workspace path for relative paths
    """
    try:
        # Handle workspace-relative paths
        if workspace_path and not os.path.isabs(file_path):
            target_path = Path(workspace_path) / file_path
        else:
            target_path = Path(file_path)

        target_path = target_path.resolve()

        # Log for debugging (not shown to user)
        logging.getLogger(__name__).debug(
            f"Editing file at line {line_number}: {target_path}"
        )

        if not target_path.exists():
            return f"Error: File does not exist: {target_path}"

        # Legacy backup flag is accepted for compatibility; no repo-local
        # .bak file is created.

        # Read original content
        try:
            original_content = target_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            for encoding in ["latin-1", "utf-16"]:
                try:
                    original_content = target_path.read_text(encoding=encoding)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                return "Error: Unable to decode file with common encodings"

        original_lines = original_content.splitlines()

        # Convert to 0-based indexing
        line_index = line_number - 1

        # Validate line number
        if line_index < 0 or line_index >= len(original_lines):
            return f"Error: Line {line_number} does not exist (file has {len(original_lines)} lines)"

        # Apply the operation
        modified_lines = original_lines.copy()

        if operation == "replace":
            modified_lines[line_index] = new_content
        elif operation == "insert_before":
            modified_lines.insert(line_index, new_content)
        elif operation == "insert_after":
            modified_lines.insert(line_index + 1, new_content)
        elif operation == "delete":
            modified_lines.pop(line_index)
        else:
            return f"Error: Unknown operation '{operation}'. Use 'replace', 'insert_before', 'insert_after', or 'delete'"

        # Write modified content back
        modified_content = "\n".join(modified_lines)
        target_path.write_text(modified_content, encoding="utf-8")

        logging.getLogger(__name__).debug(
            f"Line {line_number} operation '{operation}' applied to: {target_path}"
        )

        # Generate diff to show what changed
        diff = generate_diff_patch(original_content, modified_content, str(target_path))

        return f"Successfully edited {target_path} at line {line_number}:\n{diff}"

    except Exception as e:
        return f"Error editing file at line {line_number}: {str(e)}"


def enhanced_write_to_file(path, content, backup=True, workspace_path=None):
    """
    Enhanced file writing with clear path feedback and optional backup.
    """
    try:
        from penguin.utils.path_utils import (
            enforce_allowed_path,
            get_default_write_root,
        )

        # Handle workspace-relative paths
        if workspace_path and not os.path.isabs(path):
            requested_path = Path(workspace_path) / path
        else:
            requested_path = Path(path)

        root_env = os.environ.get("PENGUIN_WRITE_ROOT", "").lower()
        root_pref = (
            root_env
            if root_env in ("project", "workspace")
            else get_default_write_root()
        )
        target_path = enforce_allowed_path(
            requested_path, root_pref=root_pref, cwd_override=workspace_path
        )

        # Log for debugging (not shown to user)
        logging.getLogger(__name__).debug(f"Writing to file: {target_path}")

        # Create parent directories if needed
        target_path.parent.mkdir(parents=True, exist_ok=True)

        # Legacy backup flag is accepted for compatibility; no repo-local
        # .bak file is created.

        # Try different encodings
        encodings = ["utf-8", "latin-1", "utf-16"]

        for encoding in encodings:
            try:
                if target_path.exists():
                    # Generate diff for existing file
                    try:
                        original_content = target_path.read_text(encoding=encoding)
                        result = generate_and_apply_diff(
                            original_content,
                            content,
                            str(target_path),
                            encoding,
                            workspace_path=workspace_path,
                        )
                        logging.getLogger(__name__).debug(
                            f"File updated: {target_path}"
                        )
                        return result
                    except UnicodeDecodeError:
                        continue
                else:
                    # Create new file
                    target_path.write_text(content, encoding=encoding)
                    logging.getLogger(__name__).debug(
                        f"New file created: {target_path}"
                    )
                    return f"New file created: {target_path}"

            except (UnicodeEncodeError, UnicodeDecodeError):
                continue
            except Exception as e:
                logging.getLogger(__name__).debug(
                    f"Error with encoding '{encoding}': {str(e)}"
                )
                continue

        return f"Error writing to file: Unable to encode with encodings: {', '.join(encodings)}"

    except Exception as e:
        return f"Error writing to file {path}: {str(e)}"


def enhanced_read_file(
    path, show_line_numbers=False, max_lines=None, workspace_path=None
):
    """
    Enhanced file reading with clear path feedback and options.
    """
    try:
        # Handle workspace-relative paths
        if workspace_path and not os.path.isabs(path):
            target_path = Path(workspace_path) / path
        else:
            target_path = Path(path)

        target_path = target_path.resolve()

        # Log file reading for debugging (not shown to user)
        logging.getLogger(__name__).debug(f"Reading file: {target_path}")

        if not target_path.exists():
            return f"Error: File does not exist: {target_path}"

        if not target_path.is_file():
            return f"Error: Not a file: {target_path}"

        # Try different encodings
        encodings = ["utf-8", "latin-1", "utf-16"]

        for encoding in encodings:
            try:
                content = target_path.read_text(encoding=encoding)

                # Apply line limit if specified
                if max_lines:
                    lines = content.splitlines()
                    if len(lines) > max_lines:
                        content = "\n".join(lines[:max_lines])
                        content += f"\n... (truncated, showing first {max_lines} lines of {len(lines)})"

                # Add line numbers if requested
                if show_line_numbers:
                    lines = content.splitlines()
                    numbered_lines = []
                    for i, line in enumerate(lines, 1):
                        numbered_lines.append(f"{i:4d}: {line}")
                    content = "\n".join(numbered_lines)

                logging.getLogger(__name__).debug(
                    f"File read successfully: {target_path} ({len(content)} characters)"
                )
                return content

            except UnicodeDecodeError:
                continue

        return f"Error reading file: Unable to decode with encodings: {', '.join(encodings)}"

    except Exception as e:
        return f"Error reading file {path}: {str(e)}"


# =============================================================================
# COMMENTED OUT OLD TOOLS (replaced by enhanced versions above)
# =============================================================================

# def list_files(path="."):
#     """REPLACED BY: list_files_filtered"""
#     try:
#         full_path = os.path.normpath(path)
#         if not os.path.exists(full_path):
#             return f"Error: Directory does not exist: {path}"
#         if not os.path.isdir(full_path):
#             return f"Error: Not a directory: {path}"
#         files = os.listdir(full_path)
#         return "\n".join([
#             f"{f} ({'directory' if os.path.isdir(os.path.join(full_path, f)) else 'file'})"
#             for f in files
#         ])
#     except Exception as e:
#         return f"Error listing files: {str(e)}"

# def find_file(filename: str, search_path: str = ".") -> list[str]:
#     """REPLACED BY: find_files_enhanced"""
#     full_search_path = Path(search_path)
#     matches = list(full_search_path.rglob(filename))
#     return [str(path.relative_to(full_search_path)) for path in matches]

# def write_to_file(path, content):
#     """REPLACED BY: enhanced_write_to_file"""
#     # ... (original implementation)

# def read_file(path):
#     """REPLACED BY: enhanced_read_file"""
#     # ... (original implementation)


# Example usage:
# print(create_folder("test_folder"))
# print(create_file("test_file.txt", "Hello, World!"))
# print(enhanced_write_to_file("test_file.txt", "Updated content"))
# print(enhanced_read_file("test_file.txt"))
# print(list_files_filtered())
# print(encode_image_to_base64("test_image.jpg"))

# =============================================================================
# REPLACE_LINES TOOL - Simpler alternative to apply_diff
# =============================================================================


def replace_lines(
    path: str,
    start_line: int,
    end_line: int,
    new_content: str,
    verify: bool = True,
    workspace_path: Optional[str] = None,
) -> str:
    """
    Replace lines in a file with new content.

    Much simpler than apply_diff - just specify line numbers and new content.
    No need for context lines or unified diff format.
    """
    import os
    import traceback
    import hashlib
    from pathlib import Path
    from penguin.utils.path_utils import enforce_allowed_path, get_default_write_root

    try:
        root_env = os.environ.get("PENGUIN_WRITE_ROOT", "").lower()
        root_pref = (
            root_env
            if root_env in ("project", "workspace")
            else get_default_write_root()
        )
        safe_path = enforce_allowed_path(
            Path(path), root_pref=root_pref, cwd_override=workspace_path
        )

        # Read original
        with open(safe_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        original_content = "".join(lines)

        # Validate line numbers
        if start_line < 1:
            return f"Error: start_line must be >= 1, got {start_line}"
        if end_line > len(lines):
            return f"Error: end_line ({end_line}) exceeds file length ({len(lines)})"
        if start_line > end_line:
            return f"Error: start_line ({start_line}) > end_line ({end_line})"

        # Convert to 0-indexed
        start_idx = start_line - 1
        end_idx = end_line  # exclusive

        # Replace lines
        new_lines_list = new_content.splitlines()
        # Ensure newline at end
        formatted_new_lines = []
        for i, line in enumerate(new_lines_list):
            if i < len(new_lines_list) - 1 or (lines and lines[-1].endswith("\n")):
                if not line.endswith("\n"):
                    line += "\n"
            formatted_new_lines.append(line)

        result_lines = lines[:start_idx] + formatted_new_lines + lines[end_idx:]

        # Write back
        with open(safe_path, "w", encoding="utf-8") as f:
            f.writelines(result_lines)

        modified_content = "".join(result_lines)
        diff = generate_diff_patch(
            original_content,
            modified_content,
            _diff_display_path(path, safe_path, workspace_path),
        )

        # Verify if requested
        if verify:
            with open(safe_path, "r", encoding="utf-8") as f:
                verify_content = f.read()
            new_hash = hashlib.md5(verify_content.encode()).hexdigest()[:8]
            summary = (
                f"Replaced lines {start_line}-{end_line} in {safe_path} "
                f"[verify: {new_hash}]"
            )
            return f"{summary}\n{diff}" if diff else summary

        summary = f"Replaced lines {start_line}-{end_line} in {safe_path}"
        return f"{summary}\n{diff}" if diff else summary

    except Exception as e:
        return f"Error in replace_lines: {str(e)}\n{traceback.format_exc()}"


def insert_lines(
    path: str,
    after_line: int,
    new_content: str,
    workspace_path: Optional[str] = None,
) -> str:
    """Insert lines after a specific line."""
    import os
    import traceback
    from pathlib import Path
    from penguin.utils.path_utils import enforce_allowed_path, get_default_write_root

    try:
        root_env = os.environ.get("PENGUIN_WRITE_ROOT", "").lower()
        root_pref = (
            root_env
            if root_env in ("project", "workspace")
            else get_default_write_root()
        )
        safe_path = enforce_allowed_path(
            Path(path), root_pref=root_pref, cwd_override=workspace_path
        )

        with open(safe_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

        insert_idx = after_line

        if insert_idx < 0 or insert_idx > len(lines):
            return f"Error: after_line ({after_line}) out of range (0-{len(lines)})"

        # Insert new lines
        new_lines_list = new_content.splitlines()
        formatted_new_lines = []
        for i, line in enumerate(new_lines_list):
            if i < len(new_lines_list) - 1 or not line.endswith("\n"):
                line += "\n"
            formatted_new_lines.append(line)

        result_lines = lines[:insert_idx] + formatted_new_lines + lines[insert_idx:]

        with open(safe_path, "w", encoding="utf-8") as f:
            f.writelines(result_lines)

        original_content = "".join(lines)
        modified_content = "".join(result_lines)
        diff = generate_diff_patch(
            original_content,
            modified_content,
            _diff_display_path(path, safe_path, workspace_path),
        )
        summary = (
            f"Inserted {len(new_lines_list)} lines after line {after_line} "
            f"in {safe_path}"
        )
        return f"{summary}\n{diff}" if diff else summary

    except Exception as e:
        return f"Error in insert_lines: {str(e)}\n{traceback.format_exc()}"


def delete_lines(
    path: str,
    start_line: int,
    end_line: int,
    workspace_path: Optional[str] = None,
) -> str:
    """Delete a range of lines."""
    import os
    import traceback
    from pathlib import Path
    from penguin.utils.path_utils import enforce_allowed_path, get_default_write_root

    try:
        root_env = os.environ.get("PENGUIN_WRITE_ROOT", "").lower()
        root_pref = (
            root_env
            if root_env in ("project", "workspace")
            else get_default_write_root()
        )
        safe_path = enforce_allowed_path(
            Path(path), root_pref=root_pref, cwd_override=workspace_path
        )

        with open(safe_path, "r", encoding="utf-8") as f:
            lines = f.readlines()

        if start_line < 1 or end_line > len(lines) or start_line > end_line:
            return f"Error: Invalid line range {start_line}-{end_line} (file has {len(lines)} lines)"

        # Delete lines (convert to 0-indexed)
        start_idx = start_line - 1
        end_idx = end_line

        deleted_count = end_line - start_line + 1
        result_lines = lines[:start_idx] + lines[end_idx:]

        with open(safe_path, "w", encoding="utf-8") as f:
            f.writelines(result_lines)

        original_content = "".join(lines)
        modified_content = "".join(result_lines)
        diff = generate_diff_patch(
            original_content,
            modified_content,
            _diff_display_path(path, safe_path, workspace_path),
        )
        summary = (
            f"Deleted lines {start_line}-{end_line} ({deleted_count} lines) "
            f"from {safe_path}"
        )
        return f"{summary}\n{diff}" if diff else summary

    except Exception as e:
        return f"Error in delete_lines: {str(e)}\n{traceback.format_exc()}"
