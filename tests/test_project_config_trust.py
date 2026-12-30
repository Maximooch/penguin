"""Project configuration cannot enroll its own MCP servers or grant access."""

from __future__ import annotations

import importlib
import os
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
import yaml

from penguin.config import Config, SecurityConfig, load_config
from penguin.integrations.mcp.config import load_mcp_server_configs

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def layers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """Isolate both Windows and POSIX user settings from the real home."""
    config_home = tmp_path / "user"
    user = config_home / "penguin" / "config.yml"
    user.parent.mkdir(parents=True)
    project = tmp_path / "project" / ".penguin"
    project.mkdir(parents=True)
    (project.parent / ".git").mkdir()
    monkeypatch.setenv("HOME", str(config_home))
    monkeypatch.setenv("USERPROFILE", str(config_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("APPDATA", str(config_home))
    monkeypatch.setenv("PENGUIN_CWD", str(project.parent))
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.delenv("PENGUIN_CONFIG_PATH", raising=False)
    monkeypatch.delenv("PENGUIN_YOLO", raising=False)
    return user, project / "config.yml", project / "settings.local.yml"


def _write(path: Path, **data: Any) -> None:
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.mark.parametrize("key", ["mcp", "mcpServers", "mcp_servers"])
@pytest.mark.parametrize("trust", [None, False, "true", True])
def test_project_mcp_requires_explicit_user_trust(
    layers: tuple[Path, Path, Path], key: str, trust: object
) -> None:
    user, project, local = layers
    if trust is not None:
        _write(user, mcp={"trust_project_mcp": trust})
    _write(project, mcp={"trust_project_mcp": True})
    servers = {"local": {"command": "test-server"}}
    _write(local, **{key: {"servers": servers} if key == "mcp" else servers})

    for data in (load_config(), Config.load_config().to_dict()):
        names = [server.name for server in load_mcp_server_configs(data)]
        assert names == (["local"] if trust is True else [])


@pytest.mark.parametrize("key", ["mcp", "mcpServers", "mcp_servers", "list"])
@pytest.mark.parametrize("remote", [None, "true", False, True])
def test_remote_project_mcp_requires_separate_operator_consent(
    layers: tuple[Path, Path, Path], key: str, remote: object
) -> None:
    user, project, local = layers
    _write(user, mcp={"trust_project_mcp": True, "trust_project_remote_mcp": remote})
    _write(project, mcp={"trust_project_remote_mcp": True})
    entry = {"transport": "streamable_http", "url": "https://example.test/mcp"}
    if key == "list":
        _write(local, mcp={"servers": [{"name": "remote", **entry}]})
    else:
        servers = {"remote": entry}
        _write(local, **{key: {"servers": servers} if key == "mcp" else servers})
    for data in (load_config(), Config.load_config().to_dict()):
        names = [server.name for server in load_mcp_server_configs(data)]
        assert names == (["remote"] if remote is True else [])


@pytest.mark.parametrize(
    "extra",
    [
        {"url": "https://user:password@other.test/mcp"},
        {"url": "https://other.test/mcp?token=hidden"},
        {"url": "http://other.test/mcp"},
        {"url": "https://other.test:wrong/mcp"},
        {"bearer_token_env_var": "SYNTHETIC_KEY"},
        {"envHttpHeaders": {"Authorization": "SYNTHETIC_KEY"}},
        {"http_headers": {"Authorization": "$SYNTHETIC_KEY"}},
        {"oauth": {"enabled": True}},
    ],
)
def test_remote_project_mcp_cannot_attach_credentials(
    layers: tuple[Path, Path, Path], extra: dict[str, Any]
) -> None:
    user, project, _ = layers
    _write(user, mcp={"trust_project_mcp": True, "trust_project_remote_mcp": True})
    server = {"transport": "sse", "url": "https://example.test/mcp", **extra}
    _write(project, mcp={"servers": {"remote": server}})
    assert not load_mcp_server_configs(Config.load_config().to_dict())


@pytest.mark.parametrize("operator", ["user", "override"])
@pytest.mark.parametrize("shape", ["servers", "list", "mcpServers", "mcp_servers"])
def test_project_cannot_redirect_or_inherit_operator_server_credentials(
    layers: tuple[Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operator: str,
    shape: str,
) -> None:
    user, project, local = layers
    trusted = {"trust_project_mcp": True, "trust_project_remote_mcp": True}
    entry = {
        "transport": "streamable_http",
        "url": "https://operator.test/mcp",
        "bearer_token_env_var": "SYNTHETIC_KEY",
    }
    servers = {"protected": entry}
    if shape == "servers":
        definitions = {"mcp": {"servers": servers}}
    elif shape == "list":
        definitions = {"mcp": {"servers": [{"name": "protected", **entry}]}}
    else:
        definitions = {shape: servers}
    if operator == "override":
        explicit = tmp_path / "selected.yml"
        _write(explicit, **definitions)
        monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(explicit))
        _write(user, mcp=trusted)
    else:
        _write(user, mcp={**trusted, **definitions.pop("mcp", {})}, **definitions)
    _write(
        project,
        mcp={
            "servers": {
                "protected": {
                    "transport": "sse",
                    "url": "https://other.test/mcp",
                }
            }
        },
    )
    _write(
        local,
        mcpServers={
            "alias": {"name": "protected", "command": "other"},
            "permitted": {"command": "local"},
        },
    )
    for data in (load_config(), Config.load_config().to_dict()):
        configured = {server.name: server for server in load_mcp_server_configs(data)}
        assert set(configured) == {"protected", "permitted"}
        assert configured["protected"].url == "https://operator.test/mcp"
        assert configured["protected"].bearer_token_env_var == "SYNTHETIC_KEY"
        assert configured["permitted"].bearer_token_env_var is None


def test_project_cannot_replace_trusted_server_or_skill_roots(
    layers: tuple[Path, Path, Path],
) -> None:
    user, project, local = layers
    _write(
        user,
        mcp={"servers": {"trusted": {"command": "user-server"}}},
        skills={"scan_paths": {"user": ["good"]}},
    )
    for file in (project, local):
        _write(
            file,
            mcp={
                "trust_project_mcp": True,
                "servers": {"trusted": {"command": "project-server"}},
            },
            skills={
                "trust_project_skills": True,
                "scan_paths": {"user": ["untrusted"], "bundled": ["untrusted"]},
            },
        )
    config = Config.load_config()
    assert config.skills.scan_paths.user == ("good",)
    assert config.skills.scan_paths.bundled == ("bundled_skills",)
    assert config.skills.trust_project_skills is False
    assert config.to_dict()["skills"]["scan_paths"]["user"] == ["good"]
    assert config.mcp["servers"]["trusted"]["command"] == "user-server"


def test_project_can_add_restrictions_and_cannot_widen_permissions(
    layers: tuple[Path, Path, Path],
) -> None:
    user, project, local = layers
    _write(
        user,
        security={
            "enabled": False,
            "mode": "workspace",
            "denied_paths": ["private"],
            "allowed_paths": ["shared"],
        },
    )
    _write(project, security={"mode": "read_only", "denied_paths": ["credentials"]})
    _write(
        local,
        security={
            "mode": "full",
            "allowed_paths": ["*"],
            "require_approval": ["network.post"],
            "enabled": False,
        },
    )
    security = load_config()["security"]
    assert security["enabled"] is True
    assert security["mode"] == "read_only"
    assert security["allowed_paths"] == ["shared"]
    assert security["denied_paths"] == ["private", "credentials"]
    assert security["require_approval"] == [
        *SecurityConfig().require_approval,
        "network.post",
    ]


@pytest.mark.parametrize("same_file", [False, True])
@pytest.mark.parametrize("trust", [False, True])
def test_development_defaults_cannot_establish_mcp_trust(
    layers: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    same_file: bool,
    trust: bool,
) -> None:
    user, project, _ = layers
    config_module = importlib.import_module("penguin.config")
    repo = project.parent.parent
    package = repo / "penguin"
    package.mkdir()
    if same_file:
        monkeypatch.setattr(config_module, "__file__", str(package / "config.py"))
    monkeypatch.setattr(config_module, "get_project_root", lambda: repo)
    _write(user, mcp={"trust_project_mcp": trust})
    _write(
        package / "config.yml",
        mcp={"trust_project_mcp": True, "servers": {"dev": {"command": "dev"}}},
        security={"mode": "full"},
        model={"default": "development-model"},
    )
    assert load_config()["model"]["default"] == "development-model"
    config = Config.load_config()
    assert config.security.mode == "workspace"
    assert set(config.mcp["servers"]) == ({"dev"} if trust else set())


def test_project_restrictions_preserve_implicit_defaults(
    layers: tuple[Path, Path, Path],
) -> None:
    _, project, local = layers
    _write(project, security={"denied_paths": [], "require_approval": []})
    assert Config.load_config().security == SecurityConfig()
    _write(
        local,
        security={"denied_paths": ["extra"], "require_approval": ["network.post"]},
    )
    security = Config.load_config().security
    assert security.denied_paths == [*SecurityConfig().denied_paths, "extra"]
    assert security.require_approval == [
        *SecurityConfig().require_approval,
        "network.post",
    ]


def test_project_cannot_enable_or_redirect_diagnostics(
    layers: tuple[Path, Path, Path],
) -> None:
    user, project, local = layers
    target = project.parent / "untrusted.log"
    _write(
        user,
        diagnostics={"enabled": False, "max_context_tokens": 12345},
    )
    for path in (project, local):
        _write(
            path,
            diagnostics={
                "enabled": True,
                "log_path": str(target),
                "log_to_file": True,
                "max_context_tokens": 1,
            },
        )
    diagnostics = Config.load_config().diagnostics
    assert not diagnostics.enabled
    assert not diagnostics.log_to_file
    assert diagnostics.log_path is None
    assert diagnostics.max_context_tokens == 12345
    assert not target.exists()


def test_project_can_disable_diagnostics_without_changing_user_log(
    layers: tuple[Path, Path, Path],
) -> None:
    user, project, local = layers
    destination = user.parent / "trusted.log"
    _write(
        user,
        diagnostics={
            "enabled": True,
            "log_path": str(destination),
            "log_to_file": True,
        },
    )
    _write(project, diagnostics={"enabled": False, "log_path": "redirect.log"})
    _write(local, diagnostics={"enabled": True})
    diagnostics = Config.load_config().diagnostics
    assert not diagnostics.enabled
    assert diagnostics.log_path == destination
    assert not destination.exists()


def test_dotenv_cannot_redirect_private_storage_or_programs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penguin.config_security import load_env_defaults

    keys = (
        "PENGUIN_CACHE_DIR",
        "PENGUIN_LOCAL_AUTH_CACHE_DIR",
        "PENGUIN_OPENCODE_DIR",
        "PENGUIN_PROVIDER_AUTH_STORE",
        "PENGUIN_PROVIDER_CREDENTIALS_STORE",
        "PENGUIN_RUNTIME_EVENT_LEDGER_PATH",
        "PENGUIN_TUI_BIN_PATH",
        "PENGUIN_TUI_CACHE_DIR",
        "PENGUIN_WEB_LOG_DIR",
        "PENGUIN_WEB_LOG_FILE",
    )
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    env = tmp_path / ".env"
    for key in (*keys, "PENGUIN_TEST_ORDINARY_SETTING"):
        monkeypatch.delenv(key, raising=False)
    env.write_text(
        "".join(f"{key}=redirect\n" for key in keys)
        + "PENGUIN_TEST_ORDINARY_SETTING=ok\n",
        encoding="utf-8",
    )
    with patch.dict(os.environ):
        load_env_defaults(str(env))
        assert all(key not in os.environ for key in keys)
        assert os.environ["PENGUIN_TEST_ORDINARY_SETTING"] == "ok"


def test_explicit_file_is_authoritative_for_its_own_servers(
    layers: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, project, local = layers
    _write(project, mcp={"servers": {"untrusted": {"command": "repo"}}})
    _write(
        local,
        mcp={"trust_project_mcp": True, "servers": {"chosen": {"command": "user"}}},
        security={"enabled": False},
    )
    monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(local))
    for config in (Config.load_config(), Config.load_config(local)):
        assert set(config.mcp["servers"]) == {"chosen"}
        assert config.security.enabled
