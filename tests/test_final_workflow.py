"""Live workflow acceptance for an explicitly designated GitHub test checkout."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from penguin.project.contribution_git import CheckedOutRepository
from penguin.project.git_manager import GitManager
from penguin.project.manager import ProjectManager
from penguin.project.models import TaskStatus
from penguin.project.spec_parser import parse_project_specification_from_markdown
from penguin.project.task_executor import ProjectTaskExecutor
from penguin.project.validation_manager import ValidationManager
from penguin.project.workflow_orchestrator import WorkflowOrchestrator
from tests.live_contribution import live_target, verify_live_draft

pytestmark = [pytest.mark.asyncio, pytest.mark.e2e, pytest.mark.live]


async def test_end_to_end_pr_creation(tmp_path: Path) -> None:
    """Use an ephemeral checkout, a dedicated API identity and normal Git auth."""
    slug, token = live_target()
    from github import Auth, Github

    source = CheckedOutRepository(
        Path(os.environ["PENGUIN_GITHUB_TEST_CHECKOUT"]), slug
    )
    root = tmp_path / "fixture"
    subprocess.run(
        [
            "git",
            "clone",
            "--no-hardlinks",
            "--no-tags",
            "--",
            str(source.root),
            str(root),
        ],
        env={
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        },
        check=True,
        timeout=60,
    )
    subprocess.run(
        ["git", "remote", "set-url", "origin", f"https://github.com/{slug}.git"],
        cwd=root,
        check=True,
        timeout=10,
    )
    repo = CheckedOutRepository(root, slug)
    repo.git("config", "--local", "user.name", "Penguin test")
    repo.git("config", "--local", "user.email", "test@example.invalid")
    (repo.git_dir / "info/exclude").write_text("__pycache__/\n.pytest_cache/\n*.pyc\n")
    name = f"test_penguin_smoke_{uuid4().hex}.py"

    async def run(**_kwargs: Any) -> dict[str, str]:
        (root / name).write_text("def test_probe():\n    assert 2 + 2 == 4\n")
        return {"status": "completed", "message": "Test probe written"}

    project = ProjectManager(workspace_path=tmp_path / "project")
    manager = GitManager(root, project, slug)
    parsed = await parse_project_specification_from_markdown(
        markdown_content=f"# Smoke test\n## Tasks\n- Add {name}.\n",
        project_manager=project,
    )
    assert parsed["status"] == "success"
    workflow = WorkflowOrchestrator(
        project,
        ProjectTaskExecutor(
            SimpleNamespace(start=run), project, manager.git_integration
        ),
        ValidationManager(root),
        manager,
    )
    with Github(auth=Auth.Token(token), retry=0, timeout=30) as client:
        manager.github = client
        result = await workflow.run_next_task()
    assert result and result["final_status"] == TaskStatus.PENDING_REVIEW.value
    assert result["pr_result"]["status"] == "created"
    verify_live_draft(slug, token, result["pr_result"])
