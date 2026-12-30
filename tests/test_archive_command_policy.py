"""Only the operator or live execution scope can request host commands."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from penguin.config_security import load_env_defaults
from penguin.security.archive_policy import protected_command_scope
from penguin.system.execution_context import ExecutionContext, execution_context_scope

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PENGUIN_ARCHIVE_PROTECT_COMMANDS", raising=False)
    monkeypatch.delenv("PENGUIN_KERNEL_SANDBOX", raising=False)


def test_default_local_command_context_is_unchanged() -> None:
    assert not protected_command_scope()
    with execution_context_scope(ExecutionContext(agent_id="default")):
        assert not protected_command_scope(None)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("PENGUIN_ARCHIVE_PROTECT_COMMANDS", "true"),
        ("PENGUIN_ARCHIVE_PROTECT_COMMANDS", "invalid"),
        ("PENGUIN_KERNEL_SANDBOX", "strict"),
        ("PENGUIN_KERNEL_SANDBOX", "workspace"),
    ],
)
def test_process_only_flags(
    key: str, value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text(f"{key}={value}\n", encoding="utf-8")
    load_env_defaults(str(env))
    assert key not in os.environ
    monkeypatch.setenv(key, value)
    assert protected_command_scope()


def test_child_scope_cannot_be_replaced_by_nested_context() -> None:
    detached = SimpleNamespace(session=SimpleNamespace(id="detached"))
    shared = SimpleNamespace(session=SimpleNamespace(id="shared"))
    registry = SimpleNamespace(
        agent_sessions={"child": detached, "peer": shared, "default": shared},
        sub_agent_parent={"child": "default", "peer": "default"},
    )
    manager = SimpleNamespace(_core=SimpleNamespace(conversation_manager=registry))
    with execution_context_scope(ExecutionContext(agent_id="child")):
        assert protected_command_scope(manager, {"agent_id": "default"})
        assert protected_command_scope(None)
    with execution_context_scope(ExecutionContext(conversation_id="detached")):
        assert protected_command_scope(manager)
        assert protected_command_scope(manager, {"conversation_id": "shared"})
    with execution_context_scope(ExecutionContext(agent_id="peer")):
        assert not protected_command_scope(manager)
        assert protected_command_scope(None)
