"""Drive the local operator workflow without a provider, server or global setup."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from penguin.cli.entrypoint import main
from penguin.cli.runs import runs_app
from penguin.project import ProjectManager, TaskStatus
from penguin.runtime.actions import ActionJournal
from penguin.runtime.execution import execute_attempt
from penguin.tools.runtime import ToolCall

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProjectManager:
    monkeypatch.setenv("PENGUIN_DAEMON_HOME", str(tmp_path / "controls"))
    return ProjectManager(tmp_path / "workspace")


def _invoke(manager: ProjectManager, *args: str, code: int = 0) -> str:
    result = CliRunner().invoke(
        runs_app, ["--workspace", str(manager.workspace_path), *args]
    )
    assert result.exit_code == code, (result.output, result.exception)
    return result.stdout


def test_headless_inspection_and_operator_resolution(
    manager: ProjectManager, capsys: pytest.CaptureFixture[str]
) -> None:
    task = manager.create_task("Action", "Send")
    manager.claim_task(task.id, owner="a")
    [run] = manager.runs.list()
    journal = ActionJournal(manager.storage, run.run_id)
    journal.acquire()
    op = journal.prepare(ToolCall("1", "send", {"body": "private"}, "internal"))
    journal.dispatch(op)
    manager.release_task_claim(task.id, "a")
    capsys.readouterr()
    assert (
        main(["runs", "--workspace", str(manager.workspace_path), "show", run.run_id])
        == 0
    )
    status = json.loads(capsys.readouterr().out)
    assert status["unresolved_actions"] == 1
    [attention] = json.loads(_invoke(manager, "list", "--needs-attention"))
    assert attention["run_id"] == run.run_id
    [action] = json.loads(_invoke(manager, "actions", run.run_id))
    assert action["operation_id"] == op
    assert "private" not in str(action)
    args = ("resolve", run.run_id, op, "--proof", "private-remote-ref", "--outcome")
    _invoke(manager, *args, "maybe", code=2)
    decision = _invoke(manager, *args, "applied")
    assert json.loads(decision)["resolution"] == "applied"
    assert "private" not in decision
    assert json.loads(_invoke(manager, "list", "--needs-attention")) == []
    _invoke(manager, *args, "not_applied", code=1)


@pytest.mark.parametrize("result", ["completed", "pending_review"])
async def test_file_verification_review_and_explicit_approval(
    manager: ProjectManager, tmp_path: Path, result: str
) -> None:
    task = manager.create_task(
        "Delivery", "Write data", acceptance_criteria=["private total"]
    )
    checks = json.dumps(
        [
            {
                "kind": "file",
                "criterion": "private total",
                "reader": "json",
                "expected": {"n": 7},
                "path": "numbers.json",
            }
        ]
    )
    path = manager.workspace_path / "worker.json"
    path.write_text(checks)
    _invoke(manager, "approve-checks", task.id, str(path), code=1)
    plan = tmp_path / "operator.json"
    plan.write_text(checks)
    _invoke(manager, "approve-checks", task.id, str(plan))
    worker_calls = []

    async def operation() -> dict[str, str]:
        worker_calls.append(True)
        return {"status": result}

    run_id = (await execute_attempt(manager, task, operation))["run_id"]
    report = _invoke(manager, "verify", run_id, code=1)
    assert json.loads(report)["acceptance"] == "failed"
    _invoke(manager, "submit", run_id, code=1)
    delivery = manager.workspace_path / "numbers.json"
    delivery.write_text('{"n": 7}')
    proof = _invoke(manager, "verify", run_id)
    assert "private" not in proof and json.loads(proof)["acceptance"] == "verified"
    assert "private total" in _invoke(manager, "show", run_id, "--private")
    assert json.loads(_invoke(manager, "submit", run_id))["review"] == "pending"
    args = ("approve", run_id, "--reviewer", "operator")
    delivery.write_text('{"n": 0}')
    _invoke(manager, *args, code=1)
    delivery.write_text('{"n": 7}')
    assert json.loads(_invoke(manager, *args))["review"] == "approved"
    assert manager.get_task(task.id).status == TaskStatus.COMPLETED
    assert worker_calls == [True] and len(manager.runs.list()) == 1


def test_operator_commands_do_not_create_an_empty_workspace(tmp_path: Path) -> None:
    root = tmp_path / "unrelated"
    result = CliRunner().invoke(runs_app, ["--workspace", str(root), "list"])
    assert result.exit_code and "projects.db" in result.output
    assert not root.exists()
