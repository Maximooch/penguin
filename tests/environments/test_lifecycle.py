"""Environment lifecycle, durable ownership, permission and concurrency contracts."""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from penguin.environments import (
    EnvironmentConflict,
    EnvironmentFailure,
    EnvironmentManager,
    EnvironmentMissing,
    EnvironmentStatus as State,
    active_environment,
)
from penguin.environments.models import allowed_transition
from penguin.security.scoped_paths import enforce_execution_path
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.system.tool_environment import (
    build_tool_environment,
    tool_environment_scope,
)

if TYPE_CHECKING:
    from penguin.environments.models import ExecutionEnvironment


def test_transition_policy_and_local_lifecycle(manager: EnvironmentManager) -> None:
    assert allowed_transition(State.READY, State.RUNNING)
    for terminal in (State.STALE, State.STOPPED, State.FAILED):
        assert not allowed_transition(terminal, State.RUNNING)
    root = manager.store.workspace
    record = manager.create(root)
    assert record.provider == "local"
    fresh = EnvironmentManager(root)
    assert fresh.store.get(record.environment_id) == record
    with fresh.execution(record.environment_id, "run_once") as lease:
        assert fresh.store.get(record.environment_id) == lease
        assert lease.status is State.RUNNING
        assert manager.recover(record.environment_id) == lease
        with pytest.raises(EnvironmentConflict):
            manager.stop(record.environment_id)
        with pytest.raises(EnvironmentConflict):
            manager.acquire(record.environment_id, "another")
    with pytest.raises(EnvironmentConflict):
        manager.release(lease)
    with pytest.raises(EnvironmentConflict):
        manager.stop(record.environment_id, remove=True)
    manager.stop(record.environment_id)
    assert root.is_dir()
    with pytest.raises(EnvironmentConflict):
        fresh.acquire(record.environment_id, "again")
    assert [item["status"] for item in fresh.store.events(record.environment_id)] == [
        "pending",
        "spawning",
        "connecting",
        "ready",
        "running",
        "ready",
        "stopped",
    ]


@pytest.mark.parametrize(
    "identifier", ["", "../outside", "C:/path", "env_NOTVALID", "env_" + "a" * 33]
)
def test_foreign_and_invalid_identifiers_never_provision_controls(
    manager: EnvironmentManager,
    identifier: str,
) -> None:
    assert not manager.store.list()
    with pytest.raises(EnvironmentMissing):
        manager.store.get(identifier)
    assert not manager.store.directory.exists()


def test_only_one_owner_can_claim_a_revision(manager: EnvironmentManager) -> None:
    record = manager.create(manager.store.workspace)
    gate = threading.Barrier(4)

    def claim(index: int) -> ExecutionEnvironment | None:
        service = EnvironmentManager(manager.store.workspace)
        gate.wait(timeout=5)
        try:
            return service.acquire(record.environment_id, f"run_{index}")
        except EnvironmentConflict:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        leases = list(pool.map(claim, range(4)))
    [winner] = [lease for lease in leases if lease]
    assert manager.store.get(record.environment_id) == winner
    assert manager.release(winner).status == State.READY


def test_owner_recovery_requires_confirmed_exit_and_explicit_reconnect(
    manager: EnvironmentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penguin.environments import manager as environment_manager

    record = manager.create(manager.store.workspace)
    lease = manager.acquire(record.environment_id, "lost")
    assert manager.recover(record.environment_id) == lease
    assert not environment_manager._owner_exited(replace(lease, owner_host="remote"))
    assert not environment_manager._owner_exited(replace(lease, owner_pid=-1))
    monkeypatch.setattr(environment_manager, "_owner_exited", lambda owner: True)
    stale = manager.recover(record.environment_id)
    assert stale.status == State.STALE and stale.run_id is None
    assert stale.reason == "owner_exited"
    with pytest.raises(EnvironmentConflict):
        manager.acquire(record.environment_id, "unsafe")
    with pytest.raises(EnvironmentConflict):
        manager.release(lease)
    ready = manager.reconnect(record.environment_id)
    assert ready.status == State.READY and ready.reason is None


def test_policy_and_credential_scope_restored_on_failure(
    manager: EnvironmentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = manager.store.workspace
    record = manager.create(root)
    monkeypatch.setenv("PENGUIN_API_KEY", "secret")
    parent = ExecutionContext(
        session_id="s",
        agent_id="a",
        permission_mode="read_only",
        agent_mode="plan",
        subagents_enabled=False,
        allowed_roots=(str(root),),
        approval_policy={"mode": "deny"},
    )
    before = os.getcwd()
    with (
        execution_context_scope(parent),
        tool_environment_scope({"ONLY_PARENT": "private"}),
    ):
        with pytest.raises(RuntimeError, match="provider"):
            with manager.execution(record.environment_id, "run_error") as lease:
                assert active_environment() == lease
                context = get_current_execution_context()
                assert context is not None
                assert context.agent_id == "a" and context.session_id == "s"
                assert context.subagents_enabled is False
                assert context.permission_mode == "read_only"
                assert context.approval_policy == {"mode": "deny"}
                assert (
                    context.directory
                    == context.project_root
                    == context.workspace_root
                    == str(root)
                )
                assert context.allowed_roots == (str(root),)
                with pytest.raises(ValueError):
                    enforce_execution_path(root.parent / "outside")
                env = build_tool_environment()
                assert "PENGUIN_API_KEY" not in env and "ONLY_PARENT" not in env
                with pytest.raises(ValueError):
                    build_tool_environment({"GIT_DIR": "outside"})
                raise RuntimeError("provider")
        assert get_current_execution_context() == parent
        assert active_environment() is None
        assert build_tool_environment()["PENGUIN_API_KEY"] == "secret"
    assert os.getcwd() == before
    assert manager.store.get(record.environment_id).status == State.READY


def test_empty_or_restricted_roots_cannot_mint_a_worktree(
    manager: EnvironmentManager,
    repository: Path,
) -> None:
    record = manager.create(repository)
    with execution_context_scope(ExecutionContext(allowed_roots=())):
        with pytest.raises(EnvironmentConflict):
            manager.create(repository)
        with (
            pytest.raises(EnvironmentConflict),
            manager.execution(record.environment_id, "bad"),
        ):
            pytest.fail("A scoped task cannot enter a foreign checkout")
    with execution_context_scope(ExecutionContext(allowed_roots=(str(repository),))):
        with pytest.raises(EnvironmentConflict):
            manager.create(repository, provider="worktree")
    with execution_context_scope(ExecutionContext(permission_mode="read_only")):
        with pytest.raises(EnvironmentConflict):
            manager.create(repository, provider="worktree")
    assert manager.store.list() == [record]


def test_control_paths_reject_linked_registry_and_home_inside_project(
    manager: EnvironmentManager,
    private_home: Path,
) -> None:
    record = manager.create(manager.store.workspace)
    other = private_home / "elsewhere"
    os.link(manager.store.database, other)
    with pytest.raises(EnvironmentFailure):
        manager.store.get(record.environment_id)
    with pytest.raises(EnvironmentFailure):
        EnvironmentManager(
            manager.store.workspace, home=manager.store.workspace / "runtime"
        )


@pytest.mark.asyncio
async def test_waiter_cancelled_during_claim_releases_durable_lease(
    manager: EnvironmentManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = manager.create(manager.store.workspace)
    entered = threading.Event()
    resume = threading.Event()
    claim = manager.acquire

    def blocked(environment_id: str, run_id: str) -> ExecutionEnvironment:
        lease = claim(environment_id, run_id)
        entered.set()
        assert resume.wait(5)
        return lease

    async def worker() -> None:
        async with manager.async_execution(record.environment_id, "cancel"):
            pytest.fail("Cancelled worker must not start a turn")

    monkeypatch.setattr(manager, "acquire", blocked)
    task = asyncio.create_task(worker())
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert manager.store.get(record.environment_id).status == State.READY


@pytest.mark.asyncio
async def test_parallel_worktree_children_have_distinct_tool_roots(
    manager: EnvironmentManager,
    repository: Path,
) -> None:
    root = manager.create(repository, provider="worktree")
    async with manager.async_execution(root.environment_id, "root"):
        children = await asyncio.gather(
            *(
                asyncio.to_thread(
                    manager.create, Path(root.directory), provider="worktree"
                )
                for _ in range(2)
            )
        )
        assert len({record.directory for record in children}) == 2
        started = [asyncio.Event(), asyncio.Event()]

        async def write(index: int) -> None:
            child = children[index]
            assert child.parent_environment_id == root.environment_id
            async with manager.async_execution(
                child.environment_id, f"run_{index}"
            ) as lease:
                started[index].set()
                await asyncio.wait_for(started[1 - index].wait(), 10)
                current = get_current_execution_context()
                assert current is not None and current.directory == child.directory
                assert active_environment() == lease
                target = enforce_execution_path(Path(current.directory) / "main.py")
                target.write_text(str(index))
                for foreign in (
                    repository,
                    Path(root.directory),
                    Path(children[1 - index].directory),
                ):
                    with pytest.raises(ValueError):
                        enforce_execution_path(foreign / "main.py")

        await asyncio.gather(write(0), write(1))
        assert get_current_execution_context().directory == root.directory
    assert active_environment() is None
    assert (repository / "main.py").read_bytes() == b"base\n"
    for index, child in enumerate(children):
        assert (Path(child.directory) / "main.py").read_text() == str(index)
        assert manager.store.get(child.environment_id).review.tracked == 1
