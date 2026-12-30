from pathlib import Path
from types import SimpleNamespace

import pytest

from penguin.project.validation_manager import ValidationManager


class FakeProcess:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self._stdout = stdout.encode()
        self._stderr = stderr.encode()

    async def communicate(self):
        return self._stdout, self._stderr


@pytest.mark.asyncio
async def test_validation_includes_acceptance_criteria_evidence(monkeypatch, tmp_path):
    manager = ValidationManager(workspace_path=tmp_path)
    task = SimpleNamespace(
        title="Acceptance Criteria Task",
        acceptance_criteria=[
            "CLI returns 200",
            "Response contains health payload",
        ],
        metadata={
            "acceptance_checks": {"CLI returns 200": {"pytest": "api::test_cli"}}
        },
    )

    async def fake_create_subprocess_exec(*args, **kwargs):
        report = next(
            arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")
        )
        Path(report).write_text(
            '<testsuites><testsuite><testcase classname="api" name="test_cli"/>'
            '<testcase classname="api" name="test_unrelated"/></testsuite></testsuites>'
        )
        return FakeProcess(returncode=0, stdout="2 passed", stderr="")

    monkeypatch.setattr(
        "asyncio.create_subprocess_exec",
        fake_create_subprocess_exec,
    )

    result = await manager.validate_task_completion(
        task,
        changed_files=["tests/test_health.py"],
    )

    assert result["validated"] is True
    assert result["evidence"]["executed"] == 2
    assert result["review_required"] is True
    assert result["acceptance_criteria_gate_passed"] is True
    assert len(result["acceptance_criteria_results"]) == 2
    assert result["acceptance_criteria_results"] == [
        {
            "criterion": "CLI returns 200",
            "source": "pytest",
            "case": "api::test_cli",
            "status": "verified",
        },
        {
            "criterion": "Response contains health payload",
            "source": "manual",
            "status": "manual_review",
        },
    ]
    assert not result["acceptance_fully_verified"]
    assert result["manual_review_count"] == 1
    assert result["evidence"]["passed_cases"] == ["api::test_cli"]
    assert result["evidence"]["tests_passed"] is True
    assert result["evidence"]["tests_run"] is True


@pytest.mark.asyncio
async def test_validation_marks_acceptance_criteria_unchecked_without_tests(
    monkeypatch, tmp_path
):
    manager = ValidationManager(workspace_path=tmp_path)
    task = SimpleNamespace(
        title="Unchecked Acceptance Criteria Task",
        acceptance_criteria=["A real criterion"],
    )

    async def fake_create_subprocess_exec(*args, **kwargs):
        return FakeProcess(returncode=5, stdout="collected 0 items", stderr="")

    monkeypatch.setattr(
        "asyncio.create_subprocess_exec",
        fake_create_subprocess_exec,
    )

    result = await manager.validate_task_completion(task, changed_files=[])

    assert result["validated"] is False
    assert result["acceptance_criteria_gate_passed"] is False
    assert result["acceptance_criteria_results"][0]["status"] == "unchecked"
    assert result["evidence"]["tests_run"] is False
