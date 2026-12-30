"""The CLI, HTTP and clarification routes share real SQLite claims and RunMode."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from typer.testing import CliRunner

from penguin.core_runtime.process_lifecycle import get_session_request_gate
from penguin.core_runtime.runmode_facade import RunModeCoreFacade
from penguin.project.manager import ProjectManager
from penguin.project.markdown import MAX_MARKDOWN_BYTES
from penguin.project.models import TaskStatus
from penguin.security.approval_owner import approval_owner_scope
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.web.routes import (
    ClarificationAnswerRequest,
    ProjectRunRequest,
    ProjectStartRequest,
    resume_task_clarification,
    run_project,
    start_project,
)

if TYPE_CHECKING:
    from pathlib import Path

_SPEC = "# Demo\n\n## Tasks\n- One\n- Two\n"
_DONE = {"status": "pending_review", "finish_status": "done"}
_ASK = {"status": "waiting_input", "question": "Which target?"}


class _Engine:
    default_agent_id = "default"

    def __init__(self, core: _Core, answers: list[dict[str, Any]]) -> None:
        self.core = core
        self.answers = answers
        self.calls: list[tuple[ExecutionContext, str, str]] = []
        self.loads: list[str] = []
        self._pending_scoped_conversation_managers = {}
        self.available = True
        self.abandoned = False

    def get_conversation_manager(self, actor):
        view = SimpleNamespace(session=SimpleNamespace(id="not-target"))

        def load(session_id, *, require_existing_session):
            assert require_existing_session
            self.loads.append(session_id)
            if self.available:
                view.session = self.core.session
            return self.available

        view.load = load
        return SimpleNamespace(conversation=view)

    def prime_scoped_conversation_manager(self, actor, manager):
        scope = get_current_execution_context()
        self._pending_scoped_conversation_managers[(scope.request_id, actor)] = manager

    async def run_task(self, *, agent_id, task_name, **kwargs):
        if self.abandoned:
            raise asyncio.CancelledError
        scope = get_current_execution_context()
        manager = self._pending_scoped_conversation_managers.pop(
            (scope.request_id, agent_id)
        )
        session = manager.conversation.session.id
        assert get_session_request_gate(self.core, session).locked()
        self.calls.append((scope, session, task_name))
        return self.answers.pop(0)


class _Core(RunModeCoreFacade):
    def __init__(self, root: Path, *answers: dict[str, Any]) -> None:
        self.project_manager = ProjectManager(root)
        self.runtime_config = SimpleNamespace(project_root=root)
        self.session = SimpleNamespace(
            id="target",
            metadata={
                "directory": str(root),
                "agent_id": "default",
                "agent_mode": "build",
            },
        )
        self.conversation_manager = SimpleNamespace(
            session_manager=SimpleNamespace(
                sessions={self.session.id: (self.session, None)}
            )
        )
        self.engine = _Engine(self, list(answers))
        self._handle_run_mode_event = AsyncMock()
        self.emit_ui_event = AsyncMock()
        self._interrupted = False

    def _prepare_runmode_stream_callback(self, callback):
        return callback

    def finalize_streaming_message(self):
        return None


@pytest.mark.parametrize("continuous", [True, False])
def test_cli_import_selects_real_tasks_without_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, continuous: bool
) -> None:
    from penguin.cli import cli

    core = _Core(tmp_path, _DONE, _DONE)
    monkeypatch.setattr(cli, "_initialize_core_components_globally", AsyncMock())
    monkeypatch.setattr(cli, "_core", core)
    source = tmp_path / "demo.md"
    source.write_text(_SPEC, encoding="utf-8")
    result = CliRunner().invoke(
        cli.project_app,
        [
            "run",
            str(source),
            "--continuous" if continuous else "--no-continuous",
            "--time-limit",
            "5",
        ],
    )
    assert result.exit_code == 0, result.output + str(result.exception)
    [project] = core.project_manager.list_projects()
    assert project.name == "Demo"
    assert [call[2] for call in core.engine.calls] == (
        ["One", "Two"] if continuous else ["One"]
    )
    assert "Imported 2 tasks." in result.output
    assert ("idle" if continuous else "pending_review") in result.output
    assert "pull request" not in result.output.lower()
    assert len(core.project_manager.get_ready_tasks(project.id)) == int(not continuous)
    if not continuous:
        result = CliRunner().invoke(
            cli.project_app, ["start", "Demo", "--no-continuous"]
        )
        assert result.exit_code == 0
        assert core.engine.calls[-1][2] == "Two"


@pytest.mark.asyncio
async def test_credential_bound_clarification_roundtrip(tmp_path: Path) -> None:
    core = _Core(tmp_path, _ASK, _DONE)
    parent = ExecutionContext(
        permission_mode="workspace",
        approval_policy={"ask": "always"},
        allowed_roots=(str(tmp_path),),
        subagents_enabled=False,
    )
    with execution_context_scope(parent), approval_owner_scope("credential-a"):
        payload = await run_project(
            ProjectRunRequest(
                markdown_content=_SPEC, session_id="target", time_limit=5
            ),
            core=core,
        )
        execution = payload["execution"]["execution"]
        assert execution["result"]["status"] == "waiting_input"
        assert execution["result"]["message"] == "Which target?"
        task_id = execution["result"]["task_id"]
        request = ClarificationAnswerRequest(answer="Linux", session_id="target")
        with (
            approval_owner_scope("credential-b"),
            pytest.raises(HTTPException) as caught,
        ):
            await resume_task_clarification(task_id, request, core=core)
        assert caught.value.status_code == 409
        assert len(core.engine.calls) == 1
        assert core.project_manager.get_task(task_id).status == TaskStatus.RUNNING
        response = await resume_task_clarification(task_id, request, core=core)
        assert response["result"]["status"] == "pending_review"
        assert get_current_execution_context() is parent
    assert core.engine.loads == ["target", "target"]
    assert len(core.engine.calls) == 2
    for scope, session_id, title in core.engine.calls:
        assert title == "One"
        assert scope.session_id == session_id == scope.conversation_id == "target"
        assert scope.require_existing_session
        assert scope.directory == str(tmp_path)
        assert scope.agent_id == "default" and scope.agent_mode == "build"
        assert scope.permission_mode == parent.permission_mode
        assert scope.approval_policy == parent.approval_policy
        assert scope.allowed_roots == parent.allowed_roots
        assert not scope.subagents_enabled
    assert not get_session_request_gate(core, "target").locked()
    assert core.project_manager.get_task(task_id).status == TaskStatus.PENDING_REVIEW


@pytest.mark.asyncio
@pytest.mark.parametrize("rebind", [False, True])
async def test_every_selection_loads_target_and_waits_for_prior_writer(
    tmp_path: Path,
    rebind: bool,
) -> None:
    core = _Core(tmp_path, _DONE, _DONE)
    source = tmp_path / "demo.md"
    source.write_text(_SPEC, encoding="utf-8-sig")
    gate = get_session_request_gate(core, "target")
    async with gate:
        future = asyncio.create_task(
            run_project(
                ProjectRunRequest(spec_path="demo.md", session_id="target"), core=core
            )
        )

        async def wait_for_writer():
            while not gate.claiming:
                if future.done():
                    future.result()
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_for_writer(), timeout=5)
        assert not core.engine.loads
        if rebind:
            core.session.metadata["agent_mode"] = "plan"
    result = await asyncio.wait_for(future, timeout=10)
    assert result["source"] == str(source)
    if rebind:
        assert result["execution"]["execution"]["result"]["status"] == "failed"
        assert not core.engine.calls
        return
    assert core.engine.loads == ["target", "target"]
    assert [item[1] for item in core.engine.calls] == ["target", "target"]
    assert result["execution"]["execution"]["result"]["submitted_for_review"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("abort", [False, True])
async def test_missing_or_cancelled_session_does_not_redirect(
    tmp_path: Path, abort: bool
) -> None:
    core = _Core(tmp_path, _DONE)
    core.engine.available = abort
    core.engine.abandoned = abort
    project = core.project_manager.create_project(
        "Project", "", initial_task_titles=["Task"]
    )
    run = start_project(
        ProjectStartRequest(
            project_identifier=project.id, session_id="target", continuous=False
        ),
        core=core,
    )
    if abort:
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        result = await run
        assert result["execution"]["result"]["status"] == "failed"
    assert not core.engine._pending_scoped_conversation_managers
    assert not core.engine.calls
    assert not get_session_request_gate(core, "target").locked()
    assert not core._runmode_active


@pytest.mark.parametrize("limit", [0, -1, 1.5, True, "1"])
def test_strict_whole_minutes(limit: Any) -> None:
    with pytest.raises(ValidationError):
        ProjectRunRequest(time_limit=limit)
    with pytest.raises(ValidationError):
        ProjectStartRequest(project_identifier="demo", time_limit=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"spec_path": "demo.md", "markdown_content": _SPEC},
        {"spec_path": "../demo.md"},
        {"spec_path": ".private/demo.md"},
        {"spec_path": "memory/demo.md"},
        {"spec_path": r"\\share\docs\demo.md"},
        {"spec_path": "demo.txt"},
        {"spec_path": "demo.md:stream.md"},
        {"spec_path": "missing.md"},
        {"markdown_content": "# Empty\n## Tasks"},
        {"markdown_content": _SPEC, "session_id": "missing"},
        {"markdown_content": _SPEC, "session_id": "../target"},
    ],
)
async def test_invalid_input_never_imports_or_executes(
    tmp_path: Path, arguments: dict[str, str]
) -> None:
    core = _Core(tmp_path)
    (tmp_path / "demo.md").write_text(_SPEC, encoding="utf-8")
    with pytest.raises(HTTPException) as error:
        await run_project(ProjectRunRequest(**arguments), core=core)
    assert error.value.status_code in {400, 404, 422}
    assert not core.project_manager.list_projects()
    assert not core.engine.calls


@pytest.mark.asyncio
async def test_root_actor_and_busy_checks_precede_import(tmp_path: Path) -> None:
    core = _Core(tmp_path)
    child = tmp_path / "sub"
    child.mkdir()
    spec = ProjectRunRequest(markdown_content=_SPEC, session_id="target")
    for directory in (tmp_path.parent, child):
        with pytest.raises(HTTPException):
            await run_project(
                spec.model_copy(update={"directory": str(directory)}), core=core
            )
    core.session.metadata["agent_id"] = "other"
    with pytest.raises(HTTPException, match="session_agent_mismatch"):
        await run_project(spec, core=core)
    core.session.metadata.pop("agent_id")
    core._runmode_active = True
    with pytest.raises(HTTPException) as busy:
        await run_project(spec, core=core)
    assert busy.value.status_code == 409
    assert not core.project_manager.list_projects()


@pytest.mark.asyncio
async def test_file_input_rejects_aliases_and_invalid_bytes(tmp_path: Path) -> None:
    core = _Core(tmp_path)
    source = tmp_path / "demo.md"
    source.write_text(_SPEC, encoding="utf-8")
    alias = tmp_path / "alias.md"
    os.link(source, alias)
    request = ProjectRunRequest(spec_path=str(source))
    with pytest.raises(HTTPException):
        await run_project(request, core=core)
    alias.unlink()
    for data in (b"\xff", b"x" * (MAX_MARKDOWN_BYTES + 1)):
        source.write_bytes(data)
        with pytest.raises(HTTPException):
            await run_project(request, core=core)
    assert not core.project_manager.list_projects()
