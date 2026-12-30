"""Shell isolation is a launch decision, independent of the command string."""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest

from penguin.security import process_launch as policy
from penguin.security.kernel_sandbox import SANDBOX_ACTIVE_ENV_VAR
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.tools.process_runtime import ProcessRuntime
from penguin.utils import ProcessManager

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    workspace = tmp_path / "data"
    (workspace / "conversations").mkdir(parents=True)
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(workspace))
    for name in (
        "PENGUIN_ARCHIVE_PROTECT_COMMANDS",
        "PENGUIN_KERNEL_SANDBOX",
        SANDBOX_ACTIVE_ENV_VAR,
    ):
        monkeypatch.delenv(name, raising=False)
    shared = SimpleNamespace(session=SimpleNamespace(id="shared"))
    private = SimpleNamespace(session=SimpleNamespace(id="detached"))
    registry = SimpleNamespace(
        agent_sessions={"worker": private, "peer": shared, "default": shared},
        sub_agent_parent={"worker": "default", "peer": "default"},
    )
    return SimpleNamespace(
        project_root=checkout,
        workspace_root=workspace,
        _core=SimpleNamespace(conversation_manager=registry),
    )


def _prepare(
    manager: SimpleNamespace, path: Path | None = None
) -> policy.ProcessLaunch:
    return policy.prepare_process_launch(
        manager,
        "opaque shell source",
        path or manager.project_root,
        manager.workspace_root / "process-logs",
        None,
        ("shared", "default"),
        None,
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PENGUIN_ARCHIVE_PROTECT_COMMANDS", "true"),
        ("PENGUIN_KERNEL_SANDBOX", "workspace"),
        ("PENGUIN_KERNEL_SANDBOX", "strict"),
        ("PENGUIN_KERNEL_SANDBOX", "invalid-mode"),
    ],
)
def test_missing_backend_never_creates_process_or_logs(
    manager: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(policy.shutil, "which", lambda *_a, **_k: None)
    logs = manager.workspace_root / "logs"
    service = ProcessRuntime(manager=manager, log_dir=logs)
    for override in (None, {"PATH": "untrusted", name: "off"}):
        result = service.start("never run", cwd=str(manager.project_root), env=override)
        assert result["status"] == "error"
        assert "Protected shell" in result["error"]
        assert "untrusted" not in result["error"]
    assert not service.list_processes()
    assert not logs.exists()


def test_nested_flag_never_silently_authorizes_launch(
    manager: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SANDBOX_ACTIVE_ENV_VAR, "1")
    monkeypatch.setenv("PENGUIN_KERNEL_SANDBOX", "strict")
    with pytest.raises(policy.CommandDenied, match="Nested"):
        _prepare(manager)


@pytest.mark.parametrize(
    ("actor", "owner"),
    [
        (ExecutionContext(agent_id="worker"), ("shared", "default")),
        (ExecutionContext(conversation_id="detached"), ("", "agent")),
        (ExecutionContext(agent_id="default"), ("detached", "worker")),
    ],
)
def test_detached_identity_denied_even_if_owner_is_missing_or_forged(
    manager: SimpleNamespace, actor: ExecutionContext, owner: tuple[str, str]
) -> None:
    logs = manager.workspace_root / "logs"
    runtime = ProcessRuntime(log_dir=logs, manager=manager)
    with execution_context_scope(actor):
        denied = runtime.start("private command", owner=owner)
    assert "isolated agents" in denied["error"]
    assert not logs.exists()
    with execution_context_scope(ExecutionContext(agent_id="peer")):
        assert _prepare(manager).backend is None


@pytest.mark.asyncio
async def test_named_process_checks_live_scope_without_manager(
    manager: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = manager.workspace_root / "logs"
    service = ProcessManager(log_dir=logs)
    try:
        with execution_context_scope(ExecutionContext(agent_id="worker")):
            assert "Error starting" in await service.start_process("x", "denied")
        monkeypatch.setenv("PENGUIN_ARCHIVE_PROTECT_COMMANDS", "1")
        monkeypatch.setattr(policy.shutil, "which", lambda *_a, **_k: None)
        with execution_context_scope(ExecutionContext(agent_id="default")):
            assert "Error starting" in await service.start_process("x", "denied")
        assert not logs.exists()
        assert not await service.list_processes()
    finally:
        await service.close()


@pytest.mark.parametrize("readonly", [True, False])
def test_sandbox_rejects_unauthorized_and_overlapping_roots(
    manager: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, readonly: bool
) -> None:
    monkeypatch.setenv("PENGUIN_KERNEL_SANDBOX", "workspace")
    if readonly:
        monkeypatch.setenv("PENGUIN_ARCHIVE_PROTECT_COMMANDS", "true")
    monkeypatch.setattr(policy, "_trusted_backend", lambda **kw: "/usr/bin/bwrap")
    checkout = manager.project_root
    archive = manager.workspace_root / "conversations"
    for invalid in (archive, archive.parent, archive.parent.parent):
        manager.project_root = invalid
        with pytest.raises(policy.CommandDenied, match="separate authorized"):
            _prepare(manager)
    manager.project_root = checkout
    with execution_context_scope(ExecutionContext(allowed_roots=())):
        with pytest.raises(policy.CommandDenied):
            _prepare(manager)
    with execution_context_scope(ExecutionContext(workspace_root=str(checkout))):
        with pytest.raises(policy.CommandDenied):
            _prepare(manager)
    with pytest.raises(policy.CommandDenied):
        _prepare(manager, archive)
    if readonly:
        manager.project_root = None
        with pytest.raises(policy.CommandDenied):
            _prepare(manager, checkout)


@pytest.mark.parametrize("readonly", [True, False])
def test_linux_wrapper_pins_checkout_and_omits_ambient_values(
    manager: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, readonly: bool
) -> None:
    monkeypatch.setenv("PENGUIN_KERNEL_SANDBOX", "strict")
    monkeypatch.setenv("SECRET", "ambient")
    if readonly:
        monkeypatch.setenv("PENGUIN_ARCHIVE_PROTECT_COMMANDS", "true")
    monkeypatch.setattr(policy, "_trusted_backend", lambda **kw: "/usr/bin/bwrap")
    monkeypatch.setattr(policy, "sys", SimpleNamespace(platform="linux"))
    plan = _prepare(manager)
    assert "SECRET" not in plan.environment
    assert plan.environment[SANDBOX_ACTIVE_ENV_VAR] == "1"
    assert "opaque shell" not in repr(plan)
    with (manager.project_root / "test").open("wb") as stream:
        fd = stream.fileno()

        @contextmanager
        def pinned(path: Path) -> Iterator[int]:
            assert path == manager.project_root
            yield fd

        monkeypatch.setattr(policy, "pin_posix_directory", pinned)
        with pytest.raises(policy.CommandDenied):
            with plan.arguments():
                pytest.fail("A changed checkout cannot be mounted")
        plan = replace(plan, identity=os.fstat(fd))
        with plan.arguments() as (argv, passed):
            assert argv[0] == "/usr/bin/bwrap"
            assert passed == (fd,)
            assert argv[-1] == plan.command
            assert "--bind" not in argv
            assert str(manager.workspace_root) not in str(argv)
            if readonly:
                assert "--unshare-all" in argv
                assert "--disable-userns" in argv
                assert "--ro-bind-fd" in argv
                assert "--bind-fd" not in argv
                assert "/" not in argv
                assert "/project" in argv
            else:
                assert "--unshare-net" in argv
                assert "--bind-fd" in argv
                assert "--tmpfs" in argv


def test_operator_backend_search_ignores_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "untrusted")
    monkeypatch.setattr(policy, "sys", SimpleNamespace(platform="linux"))
    which = Mock(return_value=None)
    monkeypatch.setattr(policy.shutil, "which", which)
    with pytest.raises(policy.CommandDenied):
        policy._trusted_backend(readonly=True)
    which.assert_called_once_with("bwrap", path=os.defpath)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux bubblewrap integration"
)
def test_readonly_kernel_rejects_checkout_writes_and_hides_archive(
    manager: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENGUIN_ARCHIVE_PROTECT_COMMANDS", "true")
    try:
        policy._trusted_backend(readonly=True)
    except policy.CommandDenied:
        pytest.skip("Linux bubblewrap unavailable")
    runtime = ProcessRuntime(manager=manager, log_dir=manager.workspace_root / "logs")
    project = manager.project_root
    archive = manager.workspace_root / "conversations"
    (project / "source").write_text("ready", encoding="utf-8")
    (archive / "secret").write_text("other session", encoding="utf-8")
    (project / "alias").symlink_to(archive / "secret")
    try:
        record = runtime.start(
            "test -r source && test ! -r alias && ! (echo write > source)",
            cwd=str(project),
        )
        result = runtime.poll(record["process_id"], wait_ms=5000, wait_for_exit=True)
        if (
            "Operation not permitted" in result.get("output", "")
            and "bwrap:" in result["output"]
        ):
            pytest.skip("Host has disabled user namespaces")
        assert result["returncode"] == 0
        assert (project / "source").read_text(encoding="utf-8") == "ready"
        assert (archive / "secret").read_text(encoding="utf-8") == "other session"
    finally:
        runtime.cleanup()
