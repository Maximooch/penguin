"""Real claims, offline test reports and recipe checks exercised through VERIFY."""

from __future__ import annotations

import shlex
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from penguin.orchestration.backend import WorkflowPhase
from penguin.orchestration.phases import PHASES, ITUVRunner
from penguin.project.exceptions import StateTransitionError, ValidationError
from penguin.project.manager import ProjectManager
from penguin.project.models import ArtifactEvidence, TaskStatus
from penguin.project.validation_manager import ValidationManager
from penguin.project.verification import AcceptancePlan
from penguin.project.workflow_orchestrator import WorkflowOrchestrator

_CRITERIA = [
    "Endpoint is reachable",
    "First use succeeds",
    "Bundle has an ID",
    "Copy is clear",
]
_CHECKS = {
    _CRITERIA[0]: {"pytest": "api.TestHealth::test_ready"},
    _CRITERIA[1]: {"recipe_step": 1},
    _CRITERIA[2]: {"artifact": "client"},
}
_CASE = '<testcase classname="api.TestHealth" name="test_ready"/>'
_OTHER = '<testcase classname="internal" name="test_private"/>'
_RECIPE = {"name": "smoke", "steps": [{"shell": "private usage command"}]}


class Dispatcher:
    """Provide the command protocol and file boundary without running a shell."""

    def __init__(self, mode: str = "ok"):
        self.mode = mode
        self.tests = 0
        self.steps = 0

    async def execute_tool_async(
        self, tool_name: str, arguments: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        assert tool_name == "execute_command"
        assert context["directory"]
        command = arguments["command"]
        code = 0
        if command == "private usage command":
            self.steps += 1
            if self.mode == "failed_step":
                code = 1
        else:
            self.tests += 1
            argv = shlex.split(command)
            assert argv[1:3] == ["-m", "pytest"]
            report = Path(
                next(
                    arg.split("=", 1)[1]
                    for arg in argv
                    if arg.startswith("--junitxml=")
                )
            )
            if self.mode == "missing_pytest":
                raise FileNotFoundError("pytest")
            if self.mode == "timeout":
                raise TimeoutError
            cases = {
                "no_tests": "",
                "unrelated": _OTHER,
                "skipped": _CASE.replace("/>", "><skipped/></testcase>") + _OTHER,
                "ambiguous": _CASE * 2,
                "bad_report": "<testcase/>",
                "failed_case": _CASE.replace("/>", "><failure/></testcase>") + _OTHER,
            }.get(self.mode, _CASE + _OTHER)
            if self.mode == "no_tests":
                code = 5
            if self.mode != "no_report":
                report.write_text(f"<testsuite>{cases}</testsuite>")
        return {"status": "completed", "process_status": "exited", "returncode": code}


def fixture(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    mode: str = "ok",
    checks: dict[str, Any] | None = None,
):
    manager = ProjectManager(path)
    task = manager.create_task(
        "Create bundle",
        "Test",
        acceptance_criteria=_CRITERIA,
        acceptance_checks=checks if checks is not None else _CHECKS,
    )
    task.recipe = "smoke"
    manager.storage.update_task(task)
    monkeypatch.setattr(
        manager, "resolve_task_recipe_async", AsyncMock(return_value=_RECIPE)
    )
    tools = Dispatcher(mode)
    return manager, task, tools


def record_bundle(manager: ProjectManager, task_id: str, owner: str) -> None:
    (manager.artifact_root / "client.json").write_text('{"id":"private file contents"}')
    manager.record_artifact(
        task_id,
        ArtifactEvidence(
            key="client",
            kind="json",
            path="client.json",
            metadata={"required_keys": ["id"]},
            valid=True,
        ),
        claim_id=owner,
    )


def project_workflow(manager, task, tools, *, artifact=True):
    async def execute(claim):
        assert claim.id == task.id
        if artifact:
            record_bundle(manager, task.id, claim.transition_history[-1].user_id)
        return {"status": "completed", "changed_files": ["client.json"]}

    worker = SimpleNamespace(
        execute_task=execute,
        run_mode=SimpleNamespace(core=SimpleNamespace(tool_manager=tools)),
    )
    git = SimpleNamespace(
        create_pr_for_task=AsyncMock(
            return_value={"status": "created", "pr_url": "offline"}
        )
    )
    return WorkflowOrchestrator(
        manager, worker, ValidationManager(manager.workspace_path, tools=tools), git
    ), git


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("no_tests", "No tests found"),
        ("missing_pytest", "pytest not found"),
        ("timeout", "timed out"),
        ("skipped", "required pytest case"),
        ("unrelated", "required pytest case"),
        ("no_report", "Missing passing"),
        ("ambiguous", "Could not verify"),
        ("failed_case", "Missing passing"),
        ("bad_report", "Could not verify"),
    ],
)
async def test_project_test_fault_stops_use_and_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, reason: str
) -> None:
    manager, task, tools = fixture(tmp_path, monkeypatch, mode=mode)
    workflow, git = project_workflow(manager, task, tools)
    result = await workflow.run_next_task()
    assert result["status"] == "validation_failed", result
    assert reason in result["validation_result"]["summary"]
    assert manager.get_task(task.id).status == TaskStatus.FAILED
    assert tools.tests == 1 and tools.steps == 0
    git.create_pr_for_task.assert_not_awaited()
    [run] = manager.runs.list()
    assert not manager.runs.evidence(run.run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "missing", "failed_step", "missing_step"])
async def test_project_publication_requires_mixed_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    checks = _CHECKS
    if mode == "missing_step":
        checks = {**_CHECKS, _CRITERIA[1]: {"recipe_step": 2}}
    manager, task, tools = fixture(tmp_path, monkeypatch, mode=mode, checks=checks)
    workflow, git = project_workflow(manager, task, tools, artifact=mode != "missing")
    result = await workflow.run_next_task()
    [run] = manager.runs.list()
    evidence = {e.evidence_type: e for e in manager.runs.evidence(run.run_id)}
    assert tools.tests == 1 and tools.steps == 1, result
    if mode != "ok":
        assert "acceptance" not in evidence
        assert manager.get_task(task.id).status == TaskStatus.FAILED
        git.create_pr_for_task.assert_not_awaited()
        return
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW, result
    git.create_pr_for_task.assert_awaited_once()
    assert result["validation"]["manual_review_count"] == 1
    assert not result["validation"]["acceptance_fully_verified"]
    assert evidence["acceptance"].status == "review_required"
    reports = evidence["acceptance"].payload["checks"]
    assert [r["source"] for r in reports] == [
        "pytest",
        "recipe_step",
        "artifact",
        "manual",
    ]
    assert [r["status"] for r in reports] == ["verified"] * 3 + ["manual_review"]
    assert evidence["test"].payload["passed_cases"] == ["api.TestHealth::test_ready"]
    assert evidence["usage"].payload["steps"] == 1
    assert "private" not in str(evidence)
    assert "private" not in str(result["validation"])
    assert manager.approve_task(task.id, "reviewer").status == TaskStatus.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["ok", "replaced", "changed_criteria", "forged_summary", "after_verify"]
)
async def test_native_and_worker_shared_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    manager, task, tools = fixture(tmp_path, monkeypatch)
    engine = SimpleNamespace(
        run_task=AsyncMock(
            return_value={"status": "completed", "finish_status": "done"}
        )
    )
    runner = ITUVRunner(manager, engine, tools, task.id, "owner")
    await runner.claim()
    evidence = {}
    for phase in PHASES[:3]:
        evidence[phase.value] = await runner.execute(phase, evidence)
    record_bundle(manager, task.id, "owner")
    if mode == "replaced":
        (tmp_path / "client.json").write_text('{"id":"changed"}')
    elif mode == "changed_criteria":
        current = manager.get_task(task.id)
        current.acceptance_criteria[-1] = "Changed while running"
        manager.storage.update_task(current)
    elif mode == "forged_summary":
        evidence["test"]["executed"] = 900
    if mode not in {"ok", "after_verify"}:
        with pytest.raises(ValidationError):
            await runner.execute(WorkflowPhase.VERIFY, evidence)
        return
    evidence["verify"] = await runner.execute(WorkflowPhase.VERIFY, evidence)
    assert evidence["verify"]["manual_review_count"] == 1
    assert "private" not in str(evidence)
    if mode == "after_verify":
        (tmp_path / "client.json").unlink()
        with pytest.raises(StateTransitionError, match="artifact evidence"):
            await runner.submit(evidence)
        assert manager.get_task(task.id).status == TaskStatus.RUNNING
        return
    await runner.submit(evidence)
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW


@pytest.mark.parametrize(
    "check",
    [
        {"pytest": "unqualified"},
        {"recipe_step": False},
        {"recipe_step": 0},
        {"artifact": "../bad"},
        {"shell": "never"},
        {"artifact": "a", "pytest": "class::name"},
        None,
    ],
)
def test_reject_unspecified_or_ambiguous_checks(check: Any) -> None:
    with pytest.raises(ValidationError):
        AcceptancePlan.parse(["criterion"], {"criterion": check}, "smoke")


def test_artifact_only_manual_submission_cannot_fabricate_a_pass(
    tmp_path: Path,
) -> None:
    manager = ProjectManager(tmp_path)
    task = manager.create_task(
        "Manual",
        "inspect report",
        acceptance_criteria=["client exists"],
        acceptance_checks={"client exists": {"artifact": "client"}},
    )
    context = {
        "task_evidence": {"not_tested": {"reason": "Reviewing a saved JSON export"}}
    }
    with pytest.raises(StateTransitionError, match="artifact"):
        manager.mark_task_execution_ready_for_review(task.id, context=context)
    manager.claim_task(task.id, owner="owner")
    record_bundle(manager, task.id, "owner")
    manager.mark_task_execution_ready_for_review(
        task.id, claim_id="owner", context=context
    )
    [run] = manager.runs.list()
    records = {e.evidence_type: e for e in manager.runs.evidence(run.run_id)}
    assert records["acceptance"].status == "validated"
    assert records["acceptance"].payload["checks"][0]["source"] == "artifact"
    assert "test" not in records
    assert records["not_tested"].status == "not_tested"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "replaced", "modified_plan"])
async def test_approval_rechecks_the_submitted_artifact_and_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    manager, task, tools = fixture(tmp_path, monkeypatch)
    workflow, _ = project_workflow(manager, task, tools)
    await workflow.run_next_task()
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW
    if change == "deleted":
        (tmp_path / "client.json").unlink()
    elif change == "replaced":
        (tmp_path / "client.json").write_text('{"id": 2}')
        manager.record_artifact(
            task.id,
            ArtifactEvidence(
                key="client",
                kind="json",
                path="client.json",
                metadata={"required_keys": ["id"]},
                valid=True,
            ),
        )
    else:
        changed = manager.get_task(task.id)
        changed.metadata.pop("acceptance_checks")
        manager.storage.update_task(changed)
    restarted = ProjectManager(tmp_path)
    with pytest.raises(StateTransitionError, match="changed after submission"):
        restarted.approve_task(task.id, "reviewer")
    assert manager.get_task(task.id).status == TaskStatus.PENDING_REVIEW


@pytest.mark.asyncio
async def test_reused_worker_id_cannot_attach_earlier_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.runtime.evidence import record_validation

    manager, task, tools = fixture(tmp_path, monkeypatch)
    earlier = manager.claim_task(task.id, owner="worker")
    proof = await ValidationManager(tmp_path, tools=tools).validate_task_completion(
        earlier, []
    )
    assert proof["validated"]
    assert not proof["acceptance_criteria_gate_passed"]  # deferred until VERIFY
    assert manager.release_task_claim(task.id, "worker")
    manager.claim_task(task.id, owner="worker")
    with pytest.raises(ValidationError, match="lost its task claim"):
        record_validation(manager.storage, earlier, "worker", proof)
    assert all(not manager.runs.evidence(run.run_id) for run in manager.runs.list())
