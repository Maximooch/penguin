from __future__ import annotations

from typing import TYPE_CHECKING

from penguin.tools.tool_manager import ToolManager

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _dummy_log_error(exc: Exception, context: str = "") -> None:
    del exc, context


def test_create_file_respects_effective_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    monkeypatch.setenv("PENGUIN_CWD", str(tmp_path))
    monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("PENGUIN_WRITE_ROOT", "project")

    tool_manager = ToolManager(
        config={},
        log_error_func=_dummy_log_error,
        fast_startup=True,
    )
    tool_manager.set_project_root(project_root)
    tool_manager.set_execution_root("project")

    result = tool_manager.execute_tool(
        "create_file",
        {"path": "random_test.py", "content": "print(30)\n"},
        context={
            "directory": str(project_root),
            "project_root": str(project_root),
            "workspace_root": str(project_root),
        },
    )

    created = project_root / "random_test.py"
    assert created.exists()
    assert created.read_text() == "print(30)\n"
    assert "File created successfully" in str(result)
