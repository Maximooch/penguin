"""A real project workflow with an offline execution-scoped publication transport."""

from __future__ import annotations

import shlex
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from penguin.project.contribution_remote import bind_contribution
from penguin.project.git_manager import GitManager
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskStatus
from penguin.project.spec_parser import parse_project_specification_from_markdown
from penguin.project.task_executor import ProjectTaskExecutor
from penguin.project.validation_manager import ValidationManager
from penguin.project.workflow_orchestrator import WorkflowOrchestrator
from penguin.system.execution_context import execution_context_scope
from tests.contribution_fixtures import SLUG, _git, make_repo


class _Worker:
    """Offline command dispatcher providing a targeted pytest report."""

    async def execute_tool_async(
        self, tool_name: str, tool_input: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        assert tool_name == "execute_command"
        assert Path(context["directory"], "test_new_feature.py").is_file()
        argv = shlex.split(tool_input["command"])
        assert argv[1:3] == ["-m", "pytest"]
        assert argv[-1] == "./test_new_feature.py"
        report = next(arg for arg in argv if arg.startswith("--junitxml="))
        target = Path(report.split("=", 1)[1])
        assert target.name == "results.xml"
        target.write_text('<testsuite><testcase name="test_hello"/></testsuite>')
        return {"status": "completed", "process_status": "exited", "returncode": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_ack", [False, True])
async def test_full_mvp_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost_ack: bool
) -> None:
    r = make_repo(tmp_path, monkeypatch)
    _git(r.root, "restore", "--", "note.txt")
    paths = ("new_feature.py", "test_new_feature.py")
    r.broker.grant = r.grant = replace(r.grant, paths=paths)
    r.broker.fault = "draft" if lost_ack else ""
    manager = ProjectManager(workspace_path=tmp_path / "state")
    git = GitManager(r.root, manager, SLUG)

    async def run(**_kwargs: Any) -> dict[str, str]:
        (r.root / paths[0]).write_text("def hello():\n    return 'hello'\n")
        (r.root / paths[1]).write_text(
            "from new_feature import hello\n\n"
            "def test_hello():\n    assert hello() == 'hello'\n"
        )
        return {"status": "completed", "message": "Feature implemented"}

    workflow = WorkflowOrchestrator(
        manager,
        ProjectTaskExecutor(SimpleNamespace(start=run), manager, git.git_integration),
        ValidationManager(workspace_path=r.root, tools=_Worker()),
        git,
    )
    parse_result = await parse_project_specification_from_markdown(
        markdown_content="# Feature project\n## Tasks\n- Test a new feature.\n",
        project_manager=manager,
    )
    assert parse_result["status"] == "success"
    (task,) = await manager.list_tasks_async()
    with execution_context_scope(r.ctx), bind_contribution(r.grant, r.broker):
        result = await workflow.run_next_task()
        assert (
            result and result.get("final_status") == TaskStatus.PENDING_REVIEW.value
        ), result
        receipt = result["pr_result"]
        if lost_ack:
            assert receipt["status"] == "outcome_unknown"
            assert "pr_url" not in receipt
            r.broker.fault = ""
            receipt = await git.create_pr_for_task(
                task, {**result["validation"], "changed_files": list(paths)}
            )
        assert receipt["status"] == ("already_exists" if lost_ack else "created"), (
            receipt
        )
        assert receipt["pr_url"] == f"https://github.com/{SLUG}/pull/88"
        assert _git(r.bare, "rev-parse", receipt["branch"]) == receipt["commit_sha"]
        assert task.title in _git(r.bare, "log", "-1", "--pretty=%B", receipt["branch"])
        assert git.git_integration.get_current_branch() == "trunk"
    assert r.broker.effects == ["push", "draft"]
    assert all((r.root / path).is_file() for path in paths)
    final_task = await manager.get_task_async(task.id)
    assert final_task.status == TaskStatus.PENDING_REVIEW
