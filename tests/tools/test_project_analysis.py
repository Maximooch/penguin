"""Project discovery, scan authorization and syntax warning regressions."""

from __future__ import annotations

import ast
import json
import subprocess
import threading
import warnings
from pathlib import Path
from typing import Any

import pytest

from penguin.security.tool_permissions import extract_resources_from_input
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.builtin_schemas import build_builtin_tool_schemas
from penguin.tools.core import project_analysis, support
from penguin.tools.runtime import ToolCall, execute_tool_calls_serially
from penguin.tools.tool_manager import ToolManager


def _source(root: Path, relative: str, source: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _report(root: Path, **kwargs: Any) -> dict[str, Any]:
    report = support.analyze_project_structure(root, format="json", **kwargs)
    assert isinstance(report, dict) and "error" not in report, report
    return report


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ToolManager:
    root = tmp_path / "project"
    workspace = root / "data"
    workspace.mkdir(parents=True)
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(root))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(workspace))
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "project")
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    return ToolManager({}, lambda *_a: None, fast_startup=True)


@pytest.mark.parametrize("git", [True, False])
def test_mixed_inventory_prunes_dependencies_even_when_tracked(
    tmp_path: Path, git: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    exclusions = (
        ".venv",
        "venv",
        ".worktrees",
        "__pycache__",
        "node_modules",
        "build",
        "dist",
        "target",
        "logs",
        "tool-results",
        ".cache",
        ".penguin",
        "reference",
        "vendor",
        "sample-exclusion",
    )
    monkeypatch.setattr(
        support,
        "_ANALYZE_PROJECT_SKIP_DIRS",
        support._ANALYZE_PROJECT_SKIP_DIRS | {"sample-exclusion"},
    )
    for name in exclusions:
        _source(tmp_path, f"{name}/dependency.py", "class Excluded: pass")
    _source(tmp_path, "main.go", "package main\nfunc main() {}\n")
    _source(tmp_path, "lib/module.py", "class Widget:\n    async def run(self): pass")
    _source(tmp_path, "demo.tsx", "const element = <br/>")
    _source(tmp_path, "démo.js", "let i = 0")
    _source(tmp_path, "lib/rust.rs", "fn main() {}")
    _source(tmp_path, "README.md", "Only documentation")
    _source(tmp_path, ".env.py", "bad = True")
    if git:
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "add", "-f", "."], check=True)
        _source(tmp_path, ".gitignore", "generated/\nignored.go\n")
        _source(tmp_path, "generated/build.py", "bad = True")
        _source(tmp_path, "ignored.go", "package ignored")
    report = _report(tmp_path, respect_gitignore=git)
    assert report["gitignore_applied"] is git
    source = report["inventory"]
    assert source["files"] == source["files_read"] == 5
    assert source["lines"] == 7
    assert set(source["by_language"]) == {
        "Go",
        "JavaScript",
        "TypeScript",
        "Rust",
        "Python",
    }
    assert source["by_language"]["Go"]["lines"] == 2
    python = report["python"]
    assert python["files_analyzed"] == python["functions"] == python["classes"] == 1
    skipped = report["skipped"]
    assert set(exclusions) <= {item["path"] for item in skipped["directories"]}
    assert skipped["unsupported_extensions"][".md"] == 1
    assert skipped["file_reasons"]["excluded"] == 1
    assert "dependency.py" not in json.dumps(report)
    if git:
        assert skipped["file_reasons"]["git_ignored"] == 1
        assert skipped["directory_reasons"]["git_ignored_or_empty"] == 1
        assert _report(tmp_path, respect_gitignore=False)["inventory"]["files"] == 7


def test_nested_repository_selected_explicitly_includes_go(tmp_path: Path) -> None:
    nested = tmp_path / "example"
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    _source(nested, "cmd/main.go", "package main")
    _source(nested, ".venv/lib/test.py", "pass")
    _source(nested, "benchmark.py", "import sys\nimport runner\nfrom . import data")
    _source(nested, "runner.py", "pass")
    assert _report(tmp_path)["inventory"]["files"] == 0
    direct = _report(nested)
    assert direct["inventory"]["by_language"]["Go"]["files"] == 1
    assert {row["name"] for row in direct["python"]["most_common_imports"]} == {
        "runner",
        ".data",
    }
    full = _report(tmp_path, include_external=True, respect_gitignore=False)
    assert full["inventory"]["files"] == 3
    assert "sys" in {row["name"] for row in full["python"]["most_common_imports"]}
    summary = support.analyze_project_structure(nested)
    assert "Go: 1 files" in summary
    assert "Python AST metrics" in summary
    assert "Files analyzed: 2" in summary


def test_syntax_errors_and_invalid_escapes_have_paths_and_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _source(tmp_path, "lib/warning.py", '# comment\npattern = "\\d"\n')
    _source(tmp_path, "broken.py", "def oops(:\n    pass")
    _source(tmp_path, "valid.py", "def valid(): pass")
    (tmp_path / "binary.go").write_bytes(b"x\x00y")
    (tmp_path / "non-text.rs").write_bytes(b"\xff\xff")
    with warnings.catch_warnings(record=True) as outer:
        warnings.simplefilter("error")
        result = _report(tmp_path)
        summary = support.analyze_project_structure(tmp_path)
    assert not outer
    assert "<unknown>" not in capsys.readouterr().err
    assert result["inventory"]["files"] == 5
    assert result["inventory"]["files_read"] == 3
    assert result["python"]["files_analyzed"] == 2
    assert result["python"]["lines"] == 3
    assert result["skipped"]["file_reasons"] == {"unreadable": 2, "python_parse": 1}
    assert result["diagnostic_count"] == 4
    by_path = {row["path"]: row for row in result["diagnostics"]}
    assert by_path["broken.py"]["line"] == 1
    assert by_path["broken.py"]["category"] == "SyntaxError"
    warning = by_path["lib/warning.py"]
    assert warning["line"] == 2
    assert warning["category"] in {"SyntaxWarning", "DeprecationWarning"}
    assert "lib/warning.py:2" in summary
    assert "broken.py:1" in summary


@pytest.mark.parametrize("broken", [False, True])
def test_unrelated_warning_is_never_attached_to_the_analyzed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    source_path = tmp_path / "target.py"
    observed = []
    parse = ast.parse

    def parse_with_noise(source: str, filename: str) -> ast.Module:
        thread = threading.Thread(
            target=warnings.warn, args=("unrelated operation", UserWarning)
        )
        thread.start()
        thread.join()
        return parse(source, filename=filename)

    def report(category: str, line: int, message: str) -> None:
        observed.append(message)

    monkeypatch.setattr(project_analysis.ast, "parse", parse_with_noise)
    with pytest.warns(UserWarning, match="unrelated operation"):
        if broken:
            with pytest.raises(SyntaxError):
                project_analysis.parse_python_source("(", source_path, report=report)
        else:
            project_analysis.parse_python_source("pass", source_path, report=report)
    assert not observed


def test_parser_always_passes_filename(tmp_path: Path) -> None:
    path = tmp_path / "example.py"
    with pytest.raises(SyntaxError) as error:
        project_analysis.parse_python_source("def oops(", path)
    assert error.value.filename == str(path)
    assert isinstance(project_analysis.parse_python_source("pass", path), ast.Module)


def test_fallback_does_not_use_git_paths_and_diagnostics_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> None:
        assert kwargs["timeout"] == 15 and "env" in kwargs
        raise subprocess.TimeoutExpired(args[0], 15)

    monkeypatch.setattr(project_analysis.subprocess, "run", unavailable)
    for number in range(40):
        _source(tmp_path, f"bad-{number}.py", "x = (")
    result = _report(tmp_path)
    assert result["discovery"] == "walk"
    assert result["respect_gitignore"] and not result["gitignore_applied"]
    assert result["diagnostic_count"] == 40
    assert len(result["diagnostics"]) == 30
    assert "did not apply .gitignore" in support.analyze_project_structure(tmp_path)


def test_source_cap_independent_of_python_cap_and_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source(tmp_path, "one.go", "package one")
    _source(tmp_path, "two.ts", "let a = 1")
    monkeypatch.setattr(support, "_ANALYZE_PROJECT_MAX_FILES", 0)
    assert _report(tmp_path)["inventory"]["files"] == 2
    monkeypatch.setattr(project_analysis, "_MAX_SOURCE_FILES", 1)
    assert "exceeds 1 source files" in support.analyze_project_structure(tmp_path)
    assert "cancelled" in support.analyze_project_structure(
        tmp_path, cancelled=lambda: True
    )
    assert "format" in support.analyze_project_structure(tmp_path, format="invalid")


def test_dispatch_uses_active_directory_and_agent_policy(
    manager: ToolManager, tmp_path: Path
) -> None:
    root = Path(manager.project_root)
    _source(root, "allowed.py", "class Public: pass")
    _source(root, "private.py", "class Private: pass")
    _source(root, "data/summary.py", "class WorkspaceOnly: pass")
    _source(root, "hidden/another.py", "class Another: pass")
    manager.agent_policies.register(
        "reader",
        {"denied_paths": ["private.py", "hidden", "hidden/*"]},
        default_tools=["analyze_project"],
    )
    arguments = {"format": "json", "path": str(tmp_path)}
    context = {"agent_id": "reader", "directory": str(root)}
    assert extract_resources_from_input("analyze_project", arguments, context) == [
        str(root)
    ]
    assert extract_resources_from_input(
        "analyze_project", {**arguments, "directory": "hidden"}, context
    ) == [str(root / "hidden")]
    tool = manager.get_tool("analyze_project")
    with execution_context_scope(
        ExecutionContext(
            agent_id="reader", directory=str(root), allowed_roots=(str(root),)
        )
    ):
        result = tool(**arguments)
        assert result["inventory"]["files_read"] == 1
        assert result["python"]["classes"] == 1
        assert result["python"]["largest_files"][0]["path"] == "allowed.py"
        assert "private.py" not in json.dumps(result)
        assert result["skipped"]["file_reasons"]["permission"] == 1
        assert result["skipped"]["directory_reasons"]["permission"] == 1
        assert "outside" in str(support.analyze_project_structure(tmp_path))
        assert "error" in manager._execute_analyze_project(
            {"directory": "..", "format": "json"}, file_root=str(root), context=context
        )


def test_timeout_signals_worker_and_stops_subsequent_reads(
    manager: ToolManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    released = threading.Event()
    observed = threading.Event()

    def slow_scan(**options: Any) -> str:
        if not released.wait(2) or not options["cancelled"]():
            raise AssertionError("The scan should receive the timeout signal")
        observed.set()
        return "late result"

    monkeypatch.setenv("PENGUIN_TOOL_TIMEOUT_ANALYZE", "0")
    monkeypatch.setattr(support, "analyze_project_structure", slow_scan)
    assert json.loads(manager.execute_tool("analyze_project", {}))["error"] == "timeout"
    released.set()
    assert observed.wait(2)


@pytest.mark.asyncio
async def test_native_runtime_replays_requested_json(manager: ToolManager) -> None:
    _source(Path(manager.project_root), "main.go", "package main")
    call = ToolCall("project", "analyze_project", {"format": "json"}, "responses")
    [result] = await execute_tool_calls_serially(
        [call], lambda tool: manager.execute_tool_async(tool.name, tool.arguments)
    )
    assert result.status == "completed"
    assert json.loads(result.output)["inventory"]["by_language"]["Go"]["files"] == 1


def test_schema_and_plugin_describe_both_output_formats(tmp_path: Path) -> None:
    from penguin.tools.plugins.core_tools.main import CoreToolsPlugin

    schema = next(
        item
        for item in build_builtin_tool_schemas()
        if item["name"] == "analyze_project"
    )
    properties = schema["input_schema"]["properties"]
    assert properties["format"]["enum"] == ["text", "json"]
    plugin = CoreToolsPlugin._analyze_project_tool(None)
    assert set(properties) == {param.name for param in plugin.parameters}
    _source(tmp_path, "main.go", "package main")
    result = plugin.handler(directory=str(tmp_path), format="json")
    assert result["inventory"]["by_language"]["Go"]["files"] == 1
    assert result["python"]["files_analyzed"] == 0
