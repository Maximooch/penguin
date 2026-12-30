"""Read actual artifacts and run regressions against disposable Git inputs."""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING

import pytest

from penguin.project import ProjectManager, TaskStatus
from penguin.project.claims import scheduled_task
from penguin.project.exceptions import StateTransitionError, VerificationPending
from penguin.runtime import code_verifier
from penguin.runtime.attempts import bind_attempt
from penguin.runtime.execution import execute_attempt
from penguin.runtime.recovery import recovery_sweep
from penguin.runtime.submissions import submit_verified_run
from penguin.runtime.verifiers import CodeCheck, FileCheck, capture, check_file

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("reader", "data", "expected", "reason"),
    [
        ("json", b'{"ok":true}', {"ok": True}, "reader_confirmed"),
        ("json", b'{"ok":1}', {"ok": True}, "content_mismatch"),
        ("json", b'{"x":1,"x":2}', {"x": 2}, "reader_rejected"),
        ("json", b'{"x": NaN}', {"x": 0}, "reader_rejected"),
        ("csv", b"name,n\nbob,1\n", {"name": "bob", "n": "1"}, "reader_confirmed"),
        ("csv", b"name,n\nbob\n", {"name": "bob"}, "invalid_row"),
        ("csv", b"name,name\nbob,1\n", {"name": "bob"}, "invalid_header"),
        ("csv", b"name,n\n", {"name": "bob"}, "content_mismatch"),
        ("csv", b" ", {"name": "bob"}, "empty_artifact"),
    ],
)
def test_real_reader_and_expected_values(
    tmp_path: Path, reader: str, data: bytes, expected: dict, reason: str
) -> None:
    check = FileCheck(
        criterion="report", reader=reader, path="report", expected=expected
    )
    (tmp_path / "report").write_bytes(data)
    assert check_file(check, capture(check, tmp_path, tmp_path)).reason == reason


def _git(root: Path, *args: str) -> str:
    # The fixture owns its repository and may run inside another git process.
    # Its config and index must be independent of the caller's environment.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.check_output(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-C",
            str(root),
            *args,
        ],
        env=env,
        text=True,
    ).strip()


@pytest.fixture
def code_project(tmp_path: Path) -> tuple[Path, CodeCheck]:
    root = tmp_path / "project"
    root.mkdir()
    app = root / "app.py"
    app.write_text(
        "import sys\ndef fix(n): return n-1\n"
        "if __name__ == '__main__': print(fix(int(sys.argv[1])))\n"
    )
    _git(root, "init", "-q")
    _git(root, "add", "app.py")
    _git(root, "commit", "-qm", "baseline")
    test = tmp_path / "approved.py"
    test.write_text(
        "from app import fix\n"
        "def test_fix(): assert fix(1) == 2\n"
        "def test_known(): assert 1 == 2\n"
        "def test_other(): assert abs(fix(0)) == 1\n"
    )
    check = CodeCheck(
        criterion="fix the offset",
        base_revision=_git(root, "rev-parse", "HEAD"),
        inputs=("app.py",),
        validator=test,
        regression="test_fix",
        entrypoint="app.py",
        arguments=("10",),
        expected_stdout="11",
    )
    app.write_text(app.read_text().replace("n-1", "n+1"))
    return root, check


def test_verify_real_regression_and_usage(code_project: tuple[Path, CodeCheck]) -> None:
    root, check = code_project
    snapshot = capture(check, root, root)
    result = code_verifier.check_code(check, snapshot, root)
    assert result.outcome == "passed", result
    assert result.counts == {
        "baseline_failures": 2,
        "remaining_failures": 1,
        "executed": 3,
        "usage_exit_code": 0,
    }
    assert result.details["remaining"] == ["test_known"]
    assert snapshot.revision == check.base_revision
    assert "n+1" in (root / "app.py").read_text()
    assert not (root / "test_penguin_verifier.py").exists()


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("empty", "empty_collection"),
        ("clean_base", "regression_not_reproduced"),
        ("new", "new_failures"),
        ("usage", "usage_failed"),
        ("missing", "missing_test_report"),
    ],
)
def test_invalid_test_observations_do_not_pass(
    code_project: tuple[Path, CodeCheck],
    fault: str,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, check = code_project
    if fault == "empty":
        check.validator.write_text("pass")
    elif fault == "clean_base":
        check = check.model_copy(update={"regression": "test_other"})
    elif fault == "new":
        check.validator.write_text(
            check.validator.read_text() + "def test_regressed(): assert fix(3) == 2\n"
        )
    elif fault == "usage":
        check = check.model_copy(update={"expected_stdout": "12"})
    else:
        monkeypatch.setattr(code_verifier, "_run", lambda *a: (0, b"all tests passed"))
    result = code_verifier.check_code(check, capture(check, root, root), root)
    assert result.outcome != "passed" and result.reason == reason


async def test_approval_pins_the_validator_and_the_exact_revision(
    tmp_path: Path,
    code_project: tuple[Path, CodeCheck],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, check = code_project
    monkeypatch.setenv("PENGUIN_DAEMON_HOME", str(tmp_path / "controls"))
    manager = ProjectManager(tmp_path / "workspace")
    project = manager.create_project("CLI", "Exercise app.py", workspace_path=root)
    task = manager.create_task(
        "Fix",
        "Offset",
        project_id=project.id,
        task_type="code",
        acceptance_criteria=[check.criterion],
    )
    for path in (root, manager.workspace_path):
        local = check.model_copy(update={"validator": path / "approved.py"})
        with pytest.raises(ValueError, match="worker root"):
            manager.runs.approve_checks(task.id, [local])
    manager.runs.approve_checks(task.id, [check])
    async with scheduled_task(manager, task.id) as claim:
        [run] = manager.runs.list()
        with bind_attempt("worker"), pytest.raises(PermissionError):
            manager.runs.verify(run.run_id)
        with pytest.raises(VerificationPending, match="operator verification"):
            manager.mark_task_execution_ready_for_review(
                task.id, claim_id=claim.owner, response="private finished work"
            )
    manager = ProjectManager(tmp_path / "workspace")
    monkeypatch.setattr("penguin.runtime.recovery.owner_has_exited", lambda _: True)
    assert recovery_sweep(manager.storage).repaired == 0
    assert manager.get_task(task.id).status == TaskStatus.RUNNING
    assert not manager.claim_task(task.id, owner="replacement")
    status = manager.runs.completion(run.run_id)
    assert status.execution == "succeeded" and status.review == "awaiting_verification"
    assert "private" not in str(status.public_view())
    with pytest.raises(ValueError, match="verified evidence"):
        submit_verified_run(manager, run.run_id)

    async def duplicate() -> dict[str, str]:
        pytest.fail("Waiting for verification cannot launch the worker again")

    blocked = await execute_attempt(manager, task, duplicate)
    assert blocked["message"] == "awaiting_verification"
    approved = check.validator.read_bytes()
    check.validator.write_text("raise AssertionError")
    with monkeypatch.context() as patch:
        patch.setattr(code_verifier, "_run", lambda *a: pytest.fail("ran edited code"))
        changed = manager.runs.verify(run.run_id)
    assert changed.status == "stale" and changed.checks[0].reason == "validator_changed"
    check.validator.write_bytes(approved)
    result = manager.runs.verify(run.run_id)
    assert result.status == "verified"
    assert result.checks[0].counts["remaining_failures"] == 1
    _git(root, "commit", "--allow-empty", "-qm", "Different revision")
    assert manager.runs.completion(run.run_id).acceptance.status == "stale"
    with pytest.raises(StateTransitionError, match="verification is stale"):
        manager.mark_task_execution_ready_for_review(task.id, claim_id=claim.owner)
    latest = manager.runs.verify(run.run_id)
    assert latest.status == "verified"
    assert latest.checks[0].revision != result.checks[0].revision
    pending = submit_verified_run(manager, run.run_id)
    assert pending.execution_history[-1].response == "private finished work"
    assert manager.runs.completion(run.run_id).review == "pending"
    assert len(manager.runs.list()) == 1
    pending.approve("reviewer")
    check.validator.write_text("pass")
    with pytest.raises(StateTransitionError, match="Verification changed"):
        manager.storage.update_task(pending)
    check.validator.write_bytes(approved)
    assert manager.storage.update_task(pending)
    assert manager.runs.completion(run.run_id).review == "approved"
