"""Initialization, failures and delayed cells must respect the active Run."""

from __future__ import annotations

import sys
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from IPython.core.interactiveshell import InteractiveShell

from penguin.project import ProjectManager
from penguin.runtime.actions import ActionBlocked
from penguin.runtime.execution import execute_attempt
from penguin.tools.runtime import ToolCall, execute_tool_calls_serially
from penguin.utils.notebook import NotebookExecutor

if TYPE_CHECKING:
    from contextvars import Context


@pytest.fixture
def executor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> NotebookExecutor:
    project = tmp_path / "project"
    project.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setattr("penguin.config.WORKSPACE_PATH", str(workspace))
    monkeypatch.setattr(InteractiveShell, "instance", lambda: SimpleNamespace())
    monkeypatch.setattr("penguin.utils.notebook.hosted_tools_enabled", lambda: False)
    notebook = NotebookExecutor()
    assert Path.cwd() == project.resolve()
    return notebook


def test_notebook_restores_callers_directory_and_streams_on_failure(
    executor: NotebookExecutor,
) -> None:
    original = Path.cwd(), sys.stdout, sys.stderr

    def fail(code: str) -> None:
        assert Path.cwd() == Path(executor.active_directory).resolve()
        raise RuntimeError("kernel unavailable")

    executor.shell.run_cell = fail
    assert "kernel unavailable" in executor.execute_code("cell")
    assert (Path.cwd(), sys.stdout, sys.stderr) == original


async def test_delayed_cell_cannot_start_after_receipt(
    tmp_path: Path, executor: NotebookExecutor
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task("Python", "Run a cell")
    delayed: list[Context] = []
    executor.shell.run_cell = lambda code: pytest.fail("Late cell was executed")

    async def dispatch(call: ToolCall) -> str:
        delayed.append(copy_context())
        return "done"

    async def operation() -> dict[str, str]:
        await execute_tool_calls_serially(
            [ToolCall("cell", "code_execution", {"code": "pass"}, "internal")],
            dispatch,
        )
        return {"status": "completed"}

    outcome = await execute_attempt(manager, task, operation)
    assert outcome["status"] == "completed"
    with pytest.raises(ActionBlocked, match="lost_action_owner"):
        delayed[0].run(executor.execute_code, "cell")
