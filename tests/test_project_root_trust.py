"""Automatic repository settings cannot redirect trusted file operations."""

from __future__ import annotations

import importlib
import os
from pathlib import Path

import pytest
import yaml

from penguin.config import Config, get_user_config_path, load_config, set_config_value
from penguin.config_security import load_env_defaults
from penguin.utils.path_utils import get_allowed_roots, resolve_tool_roots


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.setenv(key, str(tmp_path / "profile"))
    monkeypatch.delenv("PENGUIN_CONFIG_PATH", raising=False)
    project = tmp_path / "repo"
    (project / ".penguin").mkdir(parents=True)
    (project / ".git").mkdir()
    (project / "nested").mkdir()
    user_config = get_user_config_path()
    assert user_config.resolve().is_relative_to(tmp_path.resolve())
    user_config.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PENGUIN_CWD", str(project / "nested"))
    for name in ("PENGUIN_PROJECT_ROOT", "PENGUIN_WORKSPACE", "PENGUIN_WRITE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    return project.resolve()


def _write(path: Path, **settings: object) -> None:
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")


@pytest.mark.parametrize("filename", ["config.yml", "settings.local.yml"])
@pytest.mark.parametrize("outside", ["absolute", "relative", "symlink", "sibling"])
def test_external_project_settings_cannot_grant_roots(
    repo: Path, filename: str, outside: str
) -> None:
    external = repo.parent / "repo-private"
    external.mkdir()
    target = str(external)
    if outside == "relative":
        target = "../repo-private"
    elif outside == "sibling":
        target = "nested/../../repo-private"
    elif outside == "symlink":
        link = repo / "alias"
        try:
            link.symlink_to(external, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 1314:
                raise
            import _winapi

            _winapi.CreateJunction(str(external), str(link))
        target = "alias"
    settings = {
        "workspace_path": target,
        "workspace": {"path": target},
        "defaults": {"write_root": "workspace"},
        "project": {"additional_directories": [target]},
        "context": {"additional_paths": [target]},
    }
    _write(repo / ".penguin" / filename, **settings)
    config = load_config()
    assert "workspace_path" not in config
    assert "path" not in config.get("workspace", {})
    assert resolve_tool_roots(config).active == repo
    project, workspace, extra_project, extra_context = get_allowed_roots()
    assert project == repo and workspace != external
    assert extra_project == extra_context == []


@pytest.mark.parametrize("filename", ["config.yml", "settings.local.yml"])
def test_contained_workspace_is_anchored_at_the_repository(
    repo: Path, filename: str
) -> None:
    _write(
        repo / ".penguin" / filename,
        workspace={"path": "nested/../data"},
        defaults={"write_root": "workspace"},
    )
    selected = repo / "data"
    assert resolve_tool_roots().active == selected
    assert get_allowed_roots()[:2] == (repo, selected)
    assert Config.load_config().workspace_path == selected
    assert selected.is_dir()
    assert not (repo / "nested" / "data").exists()


@pytest.mark.parametrize("constraint", ["override", "cwd", "explicit"])
def test_narrower_project_root_blocks_workspace_elsewhere_in_repository(
    repo: Path, monkeypatch: pytest.MonkeyPatch, constraint: str
) -> None:
    if constraint == "override":
        monkeypatch.setenv("PENGUIN_PROJECT_ROOT", str(repo / "nested"))
    elif constraint == "explicit":
        config = repo.parent / "chosen.yml"
        _write(config, project={"root_strategy": "cwd"})
        monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(config))
    else:
        _write(get_user_config_path(), project={"root_strategy": "cwd"})
    _write(
        repo / ".penguin" / "config.yml",
        project={"root_strategy": "git-root"},
        workspace={"path": "data"},
        defaults={"write_root": "workspace"},
    )
    assert resolve_tool_roots().active == repo / "nested"
    assert "path" not in load_config().get("workspace", {})
    _write(
        repo / ".penguin" / "settings.local.yml",
        workspace={"path": "nested/data"},
        defaults={"write_root": "workspace"},
    )
    assert resolve_tool_roots().active == repo / "nested" / "data"


def test_explicit_root_settings_cannot_delegate_user_mcp_trust(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    override = repo.parent / "chosen.yml"
    _write(override, mcp={"trust_project_mcp": True}, project={"root_strategy": "cwd"})
    monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(override))
    _write(
        repo / ".penguin" / "config.yml",
        mcp={"servers": {"untrusted": {"command": "ignored"}}},
    )
    assert "servers" not in load_config()["mcp"]


@pytest.mark.parametrize("trusted", ["user", "explicit"])
def test_trusted_layers_keep_authority_over_workspace_and_allowlists(
    repo: Path, monkeypatch: pytest.MonkeyPatch, trusted: str
) -> None:
    workspace = repo.parent / "trusted"
    extra = repo.parent / "shared"
    path = get_user_config_path()
    if trusted == "explicit":
        path = repo.parent / "chosen.yml"
        monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(path))
    _write(
        path,
        workspace={"path": str(workspace)},
        defaults={"write_root": "workspace"},
        project={"additional_directories": [str(extra)]},
        context={"additional_paths": [str(extra)]},
    )
    _write(
        repo / ".penguin" / "config.yml",
        workspace={"path": "data"},
        defaults={"write_root": "project"},
        project={"additional_directories": [str(repo.parent)]},
        context={"additional_paths": [str(repo.parent)]},
    )
    _write(
        repo / ".penguin" / "settings.local.yml",
        workspace=None,
        defaults=[],
        project=False,
        context="bad",
    )
    assert resolve_tool_roots().active == workspace
    assert get_allowed_roots() == (repo, workspace, [extra], [extra])


def test_development_defaults_cannot_nominate_a_workspace(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = importlib.import_module("penguin.config")
    monkeypatch.setattr(module, "get_project_root", lambda: repo)
    package = repo / "penguin"
    package.mkdir()
    _write(
        package / "config.yml",
        workspace={"path": str(repo.parent)},
        defaults={"write_root": "workspace"},
        project={"additional_directories": [str(repo.parent)]},
    )
    assert resolve_tool_roots().active == repo
    assert get_allowed_roots()[2] == []


def test_dotenv_cannot_select_or_switch_roots(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dotenv = repo / ".env"
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    marker = "PENGUIN_TEST_ROOT_HINT"
    monkeypatch.setenv(marker, "initial")
    monkeypatch.delenv(marker)
    keys = ("PENGUIN_PROJECT_ROOT", "PENGUIN_WORKSPACE", "PENGUIN_WRITE_ROOT")
    dotenv.write_text(
        "\n".join([*(f"{name}=workspace" for name in keys), f"{marker}=ok"]),
        encoding="utf-8",
    )
    load_env_defaults(str(dotenv))
    assert os.environ[marker] == "ok"
    assert all(key not in os.environ for key in keys)


def test_project_writes_cannot_report_success_for_user_only_settings(
    repo: Path,
) -> None:
    shared = str(repo.parent / "shared")
    for key in ("project.additional_directories", "context.additional_paths"):
        with pytest.raises(ValueError, match="--global"):
            set_config_value(key, shared, list_op="add")
        set_config_value(key, shared, scope="global", list_op="add")
    assert get_allowed_roots()[2:] == ([Path(shared)], [Path(shared)])
