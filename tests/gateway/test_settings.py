"""Configuration editing and watcher tests without filesystem timing assumptions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from watchdog.events import FileModifiedEvent, FileMovedEvent

from penguin.gateway import settings
from penguin.gateway.channels import GatewayError
from penguin.gateway.settings import ConfigFile, RuntimeWatcher
from penguin.system.bootstrap import WorkspaceBootstrap

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    "text",
    [
        "bad: [",
        "api: yes",
        "a: &a [*a]",
        "[]",
        "1: invalid",
        "security: 2",
        "performance: 1",
        "project: 5",
        "model: openai",
        "workspace: {create_dirs: false}",
        "gateway:\n  mcp: 1",
        "gateway:\n  concurrency: 0",
        "gateway:\n  unknown: foo",
        "#" + "a" * (128 * 1024),
    ],
)
def test_invalid_edits_do_not_replace_config(project: Path, text: str) -> None:
    file = ConfigFile(project)
    file.path.write_text("gateway: {}\n")
    before = file.read()
    with pytest.raises(GatewayError) as failure:
        file.save(text, before["revision"])
    assert failure.value.code == "INVALID_CONFIG"
    assert file.read() == before


@pytest.mark.parametrize(
    "text",
    [
        "api_key: private",
        "token: private",
        'a: {"token": private}',
        "client_secret: private",
        "auth: Bearer private",
        "host: https://user:private@example.com",
        "password: private",
    ],
)
def test_sensitive_configs_require_local_editor(project: Path, text: str) -> None:
    file = ConfigFile(project)
    before = file.read()
    with pytest.raises(GatewayError) as failure:
        file.save(text, before["revision"])
    assert failure.value.code == "CONFIG_LOCKED" and "private" not in str(failure.value)
    file.path.write_text(text, encoding="utf-8")
    with pytest.raises(GatewayError, match="locally"):
        file.read()


def test_revisions_are_scoped_to_the_project_file(project: Path) -> None:
    file = ConfigFile(project)
    other = file.path.with_name("settings.local.yml")
    other.write_text("token: private")
    assert file.read()["text"] == ""
    persisted = file.save("gateway: {mcp: true}", file.read()["revision"])
    assert persisted == file.read()
    file.path.write_text("gateway: {mcp: false}")
    with pytest.raises(GatewayError, match="changed"):
        file.save(**persisted)
    assert file.read()["text"] == "gateway: {mcp: false}"
    assert other.read_text() == "token: private"
    file.path.write_bytes(b"\xff")
    with pytest.raises(GatewayError):
        file.read()


def test_watcher_handles_renames_missing_dirs_and_invalid_changes(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(settings, "time", SimpleNamespace(monotonic=lambda: now))
    override = project / "new" / "override.yml"
    monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(override))
    workspace = WorkspaceBootstrap(project)
    watcher = RuntimeWatcher(project, workspace)
    config = project / ".penguin" / "config.yml"
    assert not watcher.ready()
    config.write_text("[")
    watcher.on_any_event(FileModifiedEvent(str(config)))
    assert not watcher.ready()
    now += 0.5
    assert not watcher.ready()
    config.write_text("gateway: {concurrency: 2}")
    watcher.on_any_event(FileMovedEvent("draft.yml", str(config)))
    assert not watcher.ready()
    now += 0.3
    assert not watcher.ready()
    now += 0.2
    assert watcher.ready() and watcher.ready()
    override.parent.mkdir()
    override.write_text("gateway: {mcp: true}")
    now += 2
    assert not watcher.ready()
    now += 1
    assert watcher.ready()
    config.unlink()
    now += 2
    assert not watcher.ready()
    now += 1
    assert watcher.ready()
    workspace.invalidate = Mock()
    watcher.on_any_event(
        FileMovedEvent("draft.md", str(workspace.directory / "SYSTEM.md"))
    )
    workspace.invalidate.assert_called_once()
    assert watcher.ready()
    override.write_text("gateway: {concurrency: 0}")
    now += 2
    assert not watcher.ready()
    now += 1
    assert not watcher.ready()
