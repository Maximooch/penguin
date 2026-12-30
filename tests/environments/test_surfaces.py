"""End-to-end CLI, RunMode, process cwd and public web projection contracts."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from penguin.cli.entrypoint import main
from penguin.environments import (
    EnvironmentFailure,
    EnvironmentManager,
    run_in_environment,
)
from penguin.system.execution_context import get_current_execution_context
from penguin.system.tool_environment import hosted_tools_enabled, resolve_tool_cwd
from penguin.tools.process_runtime import ProcessRuntime
from penguin.web.environment_routes import environment_router
from penguin.web.routes import get_core
from tests.test_runmode_runtime_scope import _core


def test_cli_create_list_status_review_and_stop(
    repository: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def invoke(*args: str) -> Any:
        assert main(["environment", *args]) == 0
        return json.loads(capsys.readouterr().out)

    created = invoke("create", "--provider", "worktree", "--directory", str(repository))
    key = created["environment_id"]
    assert created["provider"] == "worktree"
    [listed] = invoke("list")
    assert listed == created
    assert invoke("status", key)["events"][-1]["status"] == "ready"
    assert invoke("handoff", key)["paths"] == []
    assert invoke("stop", key)["removed"] is False
    assert invoke("stop", key, "--remove")["removed"] is True
    assert main(["cli", "environment", "status", "../outside"]) == 1
    assert "not found" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_real_runmode_propagates_scope_and_releases_only_after_review(
    manager: EnvironmentManager,
    repository: Path,
) -> None:
    record = manager.create(repository, provider="worktree")
    captured = []

    async def run_task(**kwargs: Any) -> dict[str, Any]:
        captured.append((kwargs, get_current_execution_context()))
        Path(resolve_tool_cwd(None), "main.py").write_text("change under review")
        return {
            "status": "pending_review",
            "finish_status": "done",
            "assistant_response": "verified",
        }

    core = _core(run_task)
    core.conversation_manager = SimpleNamespace(workspace_path=manager.store.workspace)
    output = await run_in_environment(
        core, manager, record.environment_id, "Review the change", max_iterations=3
    )
    assert output["result"]["status"] == "pending_review"
    assert output["environment"]["status"] == "ready"
    assert output["environment"]["review"]["tracked"] == 1
    [(request, context)] = captured
    assert request["max_iterations"] == 3
    assert request["task_context"]["run_id"] == output["run_id"]
    assert request["task_context"]["environment_id"] == record.environment_id
    assert context.directory == record.directory
    assert context.allowed_roots == (record.directory,)
    assert Path(record.directory, "main.py").read_text() == "change under review"
    assert (repository / "main.py").read_bytes() == b"base\n"
    core.conversation_manager.workspace_path = repository
    with pytest.raises(EnvironmentFailure, match="workspace"):
        await run_in_environment(core, manager, record.environment_id, "wrong")
    assert len(captured) == 1


def test_process_manager_honors_omitted_relative_and_disallowed_cwd(
    manager: EnvironmentManager,
    private_home: Path,
) -> None:
    from penguin.utils.notebook import NotebookExecutor

    root = manager.store.workspace
    (root / "sub").mkdir()
    env = manager.create(root)
    runtime = ProcessRuntime(log_dir=private_home / "logs")
    notebook = object.__new__(NotebookExecutor)
    notebook.active_directory = str(private_home)
    with manager.execution(env.environment_id, "terminal"):
        assert hosted_tools_enabled()
        assert "disabled" in notebook.execute_code(
            "raise AssertionError('not executed')"
        )
        assert resolve_tool_cwd(None) == str(root)
        assert resolve_tool_cwd("sub") == str(root / "sub")
        for cwd in ("..", str(private_home)):
            denied = runtime.start("echo denied", cwd=cwd)
            assert denied["status"] == "error" and "outside" in denied["error"]
        for cwd, destination in ((None, root), ("sub", root / "sub")):
            started = runtime.start(
                "echo verified > terminal.txt", cwd=cwd, owner=("s", "a")
            )
            key = started["process_id"]
            try:
                process = runtime._processes[key]
                assert process.process.wait(timeout=5) == 0
                process.reader.join(timeout=5)
                assert process.owner == ("s", "a")
                assert (destination / "terminal.txt").read_text().strip() == "verified"
            finally:
                runtime.stop(key)
    assert not hosted_tools_enabled()


def test_environment_projection_is_read_only_and_excludes_private_metadata(
    manager: EnvironmentManager,
) -> None:
    app = FastAPI()
    core = SimpleNamespace(
        conversation_manager=SimpleNamespace(workspace_path=manager.store.workspace)
    )
    app.dependency_overrides[get_core] = lambda: core
    app.include_router(environment_router)

    @app.middleware("http")
    async def auth(request: Request, call_next: Any) -> Any:
        request.state.auth_method = request.headers.get("x-test-auth")
        return await call_next(request)

    client = TestClient(app)
    base = "/api/v1/environments"
    assert client.get(base).json() == {"environments": []}
    assert not manager.store.directory.exists()
    record = manager.create(manager.store.workspace)
    path = f"{base}/{record.environment_id}"
    with manager.execution(record.environment_id, "run_api"):
        recent = client.get(base).json()["environments"]
        assert len(recent) == 1 and recent[0]["status"] == "running"
        assert recent[0]["run_id"] == "run_api"
    response = client.get(path)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready" and body["events"][-1]["status"] == "ready"
    for key in (
        "source",
        "directory",
        "owner_pid",
        "owner_host",
        "base_commit",
        "git_identity",
    ):
        assert key not in body
    assert manager.store.workspace.name not in response.text
    assert client.get(f"{base}/bad_id").status_code == 404
    assert client.get(f"{base}?limit=501").status_code == 422
    assert client.get(base, headers={"x-test-auth": "link_service"}).status_code == 403
    assert client.post(base).status_code == 405
    assert client.delete(path).status_code == 405
