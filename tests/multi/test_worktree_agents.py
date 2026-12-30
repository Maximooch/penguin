"""Use real child storage, Git, execution scopes and a deterministic turn double."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from penguin.core_runtime.agent_lifecycle_facade import AgentLifecycleCoreFacade
from penguin.environments import (
    EnvironmentConflict,
    EnvironmentManager,
    EnvironmentStatus,
    active_environment,
)
from penguin.multi.administration import AgentAdministration
from penguin.multi.admission import validate_spawn_request
from penguin.multi.control import control_agent
from penguin.multi.controller import shutdown_agent_trees
from penguin.multi.executor import get_executor
from penguin.multi.observation import agent_status
from penguin.multi.spawn import AgentAdmissionService
from penguin.security.scoped_paths import enforce_execution_path
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.tool_environment import build_tool_environment
from penguin.web.services.agent_admission import AgentSpawnRequest, create_agent
from tests.environments import conftest as environment_fixtures

if TYPE_CHECKING:
    from collections.abc import Callable

private_home = environment_fixtures.private_home
git = environment_fixtures.git
repository = environment_fixtures.repository


@pytest.fixture
def service(core: Any, repository: Path) -> AgentAdmissionService:
    parent = core.conversation_manager.agent_sessions["default"]
    parent.session.metadata["directory"] = str(repository)
    assert parent.save()
    return AgentAdmissionService(core)


@pytest.fixture
def manager(core: Any) -> EnvironmentManager:
    return EnvironmentManager(core.conversation_manager.workspace_path)


def _request(**changes: Any) -> dict[str, Any]:
    return {
        "id": "worker",
        "isolation": "worktree",
        "request_id": "once",
        "initial_prompt": "implement",
        **changes,
    }


def test_worktree_permission_contract_rejects_ambient_arguments() -> None:
    validate_spawn_request(_request())
    for options in (
        {"isolation": "shared"},
        {"isolation": True},
        {"directory": "/foreign"},
        {"environment_id": "env_bad"},
        {"share_session": True},
        {"share_context_window": True},
    ):
        with pytest.raises(ValueError):
            validate_spawn_request(_request(**options))


@pytest.mark.asyncio
async def test_initial_and_delegated_turns_use_same_protected_worktree(
    core: Any,
    service: AgentAdmissionService,
    manager: EnvironmentManager,
    repository: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    carried = []
    monkeypatch.setenv("PENGUIN_API_KEY", "private")
    core.publish_sub_agent_session_created.return_value = {
        "id": "wrong-session",
        "directory": str(repository),
        "agent_mode": "build",
    }
    execute = AgentLifecycleCoreFacade.run_agent_prompt_in_session.__get__(core)
    core.run_agent_prompt_in_session = execute

    async def process(**kwargs: Any) -> dict[str, Any]:
        scope = get_current_execution_context()
        assert scope and scope.agent_id == "worker"
        checkout = active_environment()
        assert checkout and checkout.directory == scope.directory
        assert scope.directory == scope.project_root == scope.workspace_root
        assert scope.allowed_roots == (scope.directory,)
        assert "PENGUIN_API_KEY" not in build_tool_environment()
        assert kwargs["conversation_id"] == scope.session_id
        with pytest.raises(ValueError):
            enforce_execution_path(repository / "main.py")
        target = enforce_execution_path(Path(scope.directory) / "main.py")
        target.write_text(kwargs["input_data"]["text"])
        carried.append((scope.session_id, checkout.environment_id))
        return {"assistant_response": "ok"}

    core.process = AsyncMock(side_effect=process)
    receipt = await service.spawn(_request())
    spec = receipt.spec
    payload = receipt.payload()
    assert payload["status"] == "ok"
    assert payload["session_id"] == spec.session_id
    assert payload["environment_id"] == spec.environment_id
    assert payload["environment"]["review"]["tracked"] == 1
    assert spec.directory != str(repository)
    assert (Path(spec.directory) / "main.py").read_text() == "implement"
    assert spec.environment_id
    with pytest.raises(EnvironmentConflict):
        manager.acquire(spec.environment_id, "foreign")
    with pytest.raises(ValueError, match="executor"):
        await execute("worker", "outside")
    task = await service.tree.executor.submit(
        "worker",
        "second",
        {
            "directory": str(repository),
            "environment_id": "wrong",
            "session_id": "foreign",
        },
    )
    await service.tree.executor.wait_for("worker")
    assert carried == [(spec.session_id, spec.environment_id)] * 2
    assert (Path(spec.directory) / "main.py").read_text() == "second"
    assert (repository / "main.py").read_bytes() == b"base\n"
    assert task.metadata["environment_id"] == spec.environment_id
    assert manager.store.get(spec.environment_id).status is EnvironmentStatus.READY
    assert all(
        saved.environment_id == spec.environment_id
        for saved in service.tree.store.tasks()
    )
    projected = agent_status(service.tree.executor, {"id": "worker"})["agent"]
    assert projected["environment_id"] == spec.environment_id
    assert "directory" not in projected["environment"]
    await control_agent(core, "delete_sub_agent", {"id": "worker"})
    assert manager.store.get(spec.environment_id).status is EnvironmentStatus.STOPPED
    assert (Path(spec.directory) / "main.py").read_text() == "second"


@pytest.mark.asyncio
async def test_parallel_idempotent_spawn_only_provisions_one_checkout(
    service: AgentAdmissionService,
    manager: EnvironmentManager,
    core: Any,
) -> None:
    first, duplicate = await asyncio.gather(
        service.spawn(_request()), service.spawn(_request())
    )
    assert {first.replayed, duplicate.replayed} == {False, True}
    assert first.spec == duplicate.spec
    assert len(manager.store.list()) == 1
    core.run_agent_prompt_in_session.assert_awaited_once()
    with pytest.raises(ValueError, match="Conflicting"):
        await service.spawn(_request(isolation="inherit"))


@pytest.mark.asyncio
async def test_web_admission_and_nested_child_inherit_fresh_worktrees(
    core: Any,
    service: AgentAdmissionService,
    repository: Path,
    manager: EnvironmentManager,
) -> None:
    observed = []

    async def turn(agent: str, prompt: str, **kwargs: Any) -> dict[str, Any]:
        current = active_environment()
        assert current and current.directory == kwargs["directory"]
        observed.append(current)
        (Path(current.directory) / "main.py").write_text(agent)
        if agent == "worker":
            nested = await AgentAdmissionService(core).spawn(
                {"id": "nested", "initial_prompt": "verify"}
            )
            assert nested.spec.parent_agent_id == "worker"
            assert nested.spec.environment_id != current.environment_id
        return {"assistant_response": "ok"}

    core.run_agent_prompt_in_session.side_effect = turn
    payload = AgentSpawnRequest(parent="default", **_request())
    response = await create_agent(core, payload)
    assert response["admission"]["status"] == "ok"
    outer, child = observed
    assert child.parent_environment_id == outer.environment_id
    assert child.directory != outer.directory
    assert child.source_dirty
    assert child.base_commit == outer.base_commit
    assert (Path(outer.directory) / "main.py").read_text() == "worker"
    assert (Path(child.directory) / "main.py").read_text() == "nested"
    assert (repository / "main.py").read_bytes() == b"base\n"
    assert len(manager.store.list()) == 2


@pytest.mark.asyncio
async def test_restart_reattaches_verified_checkout_without_replaying(
    core: Any,
    core_factory: Callable[[], Any],
    service: AgentAdmissionService,
    manager: EnvironmentManager,
) -> None:
    receipt = await service.spawn(_request())
    spec = receipt.spec
    (Path(spec.directory) / "user-note").write_text("preserve")
    await shutdown_agent_trees(core)
    fresh = core_factory()
    executor = get_executor(fresh, create=False)
    assert executor.owner.runtimes["worker"] == spec
    assert manager.store.get(spec.environment_id).status is EnvironmentStatus.READY
    fresh.run_agent_prompt_in_session.assert_not_called()
    await executor.submit("worker", "verify")
    await executor.wait_for("worker")
    assert (
        fresh.run_agent_prompt_in_session.call_args.kwargs["directory"]
        == spec.directory
    )
    assert (Path(spec.directory) / "user-note").read_text() == "preserve"
    await shutdown_agent_trees(fresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["registry", "moved", "reassigned", "session"])
async def test_invalid_checkout_never_falls_back_to_parent(
    core: Any,
    core_factory: Callable[[], Any],
    service: AgentAdmissionService,
    manager: EnvironmentManager,
    damage: str,
) -> None:
    receipt = await service.spawn(_request())
    spec = receipt.spec
    await shutdown_agent_trees(core)
    if damage == "registry":
        manager.store.database.rename(manager.store.database.with_suffix(".saved"))
    elif damage == "moved":
        path = Path(spec.directory)
        path.rename(path.with_name("preserved"))
        path.mkdir()
    elif damage == "reassigned":
        damaged = replace(spec, directory=str(manager.store.workspace))
        with service.tree.store.transaction() as db:
            db.execute(
                "UPDATE agent_runtimes SET spec=? WHERE runtime=?",
                (json.dumps(damaged.to_dict()), spec.runtime_id),
            )
    else:
        path = (
            manager.store.workspace
            / "conversations"
            / "worker"
            / f"{spec.session_id}.json"
        )
        data = json.loads(path.read_text(encoding="utf-8"))
        data["metadata"]["directory"] = str(manager.store.workspace)
        path.write_text(json.dumps(data), encoding="utf-8")
    fresh = core_factory()
    with pytest.raises(ValueError):
        get_executor(fresh, create=False)
    fresh.run_agent_prompt_in_session.assert_not_called()
    assert "worker" not in fresh.engine.agents


@pytest.mark.asyncio
async def test_failed_publication_retires_checkout_without_discarding_work(
    service: AgentAdmissionService,
    manager: EnvironmentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: Any) -> None:
        raise RuntimeError("storage failed")

    monkeypatch.setattr(service.tree, "publish", fail)
    with pytest.raises(RuntimeError, match="storage failed"):
        await service.spawn(_request())
    [retained] = manager.store.list()
    assert (
        retained.status == EnvironmentStatus.STOPPED
        and Path(retained.directory).exists()
    )
    assert not service.tree.runtimes and not service.tree.executor.latest("worker")


@pytest.mark.asyncio
async def test_policy_failures_cannot_allocate_a_worktree(
    service: AgentAdmissionService,
    manager: EnvironmentManager,
    repository: Path,
) -> None:
    for restrictions in (
        {"approval_policy": {"mode": "deny"}},
        {"permission_mode": "read_only"},
        {"allowed_roots": ()},
    ):
        with (
            execution_context_scope(
                ExecutionContext(
                    agent_id="default", directory=str(repository), **restrictions
                )
            ),
            pytest.raises(ValueError),
        ):
            await service.spawn(_request())
    assert not manager.store.list()
    assert not service.tree.runtimes


@pytest.mark.asyncio
async def test_cli_reports_checkout_and_preserves_history_after_retirement(
    service: AgentAdmissionService,
    manager: EnvironmentManager,
) -> None:
    spec = (await service.spawn(_request())).spec
    admin = AgentAdministration(manager.store.workspace, spec.root_session_id)
    child = next(record for record in admin.roster() if record["id"] == "worker")
    assert child["environment_id"] == spec.environment_id
    assert "directory" not in child
    assert admin.update("delete", "worker")["status"] == "deleted"
    assert not admin.roster()
    [record] = admin.tasks()["tasks"]
    assert record["environment_id"] == spec.environment_id
    assert "directory" not in record
    assert manager.store.get(spec.environment_id).status is EnvironmentStatus.STOPPED
    assert Path(spec.directory).is_dir()


@pytest.mark.asyncio
async def test_offline_archive_keeps_runtime_on_failed_environment_retirement(
    service: AgentAdmissionService,
    manager: EnvironmentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receipt = await service.spawn(_request(initial_prompt=None))
    spec = receipt.spec
    store = service.tree.store

    def fail(*args: Any) -> None:
        raise OSError("registry locked")

    with monkeypatch.context() as patch:
        patch.setattr(EnvironmentManager, "stop", fail)
        with pytest.raises(ValueError, match="retire"):
            store.archive(spec)
    assert store.runtimes() == [spec]
    assert manager.store.get(spec.environment_id).status is EnvironmentStatus.READY
    store.archive(spec)
    assert store.runtimes() == []
    assert manager.store.get(spec.environment_id).status is EnvironmentStatus.STOPPED
    assert Path(spec.directory).is_dir()
