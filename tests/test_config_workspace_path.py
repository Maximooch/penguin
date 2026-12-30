"""Tests for workspace path fallback behavior in config loading."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    import pytest

config_module = importlib.import_module("penguin.config")


def test_workspace_path_from_config_data_falls_back_when_not_writable(
    tmp_path,
    monkeypatch,
) -> None:
    configured = tmp_path / "configured"
    configured.mkdir()
    fallback = tmp_path / "fallback"
    monkeypatch.delenv("PENGUIN_WORKSPACE", raising=False)
    monkeypatch.setattr(config_module, "WORKSPACE_PATH", fallback)

    def fake_access(path: object, _mode: int) -> bool:
        return Path(path) != configured

    monkeypatch.setattr(config_module.os, "access", fake_access)

    resolved = config_module._workspace_path_from_config_data(
        {"workspace": {"path": str(configured)}}
    )

    assert resolved == fallback
    assert fallback.exists()


def test_explicit_skipped_model_config_does_not_inherit_default_model(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.yml"
    workspace = tmp_path / "workspace"
    config_path.write_text(
        yaml.safe_dump({"workspace": {"path": str(workspace)}, "model": None}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("PENGUIN_CWD", str(tmp_path / "outside-project"))
    monkeypatch.delenv("PENGUIN_DEFAULT_MODEL", raising=False)
    monkeypatch.delenv("PENGUIN_DEFAULT_PROVIDER", raising=False)
    monkeypatch.delenv("PENGUIN_WORKSPACE", raising=False)

    cfg = config_module.Config.load_config()

    assert cfg.workspace_path == workspace
    assert cfg.model_config.model == ""
    assert cfg.model_config.provider == ""


def test_partial_model_settings_do_not_synthesize_model_or_provider(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.yml"
    workspace = tmp_path / "workspace"
    config_path.write_text(
        yaml.safe_dump(
            {
                "workspace": {"path": str(workspace)},
                "model": {"temperature": 0.2},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("PENGUIN_CWD", str(tmp_path / "outside-project"))
    monkeypatch.delenv("PENGUIN_DEFAULT_MODEL", raising=False)
    monkeypatch.delenv("PENGUIN_DEFAULT_PROVIDER", raising=False)
    monkeypatch.delenv("PENGUIN_WORKSPACE", raising=False)

    cfg = config_module.Config.load_config()

    assert cfg.model_config.model == ""
    assert cfg.model_config.provider == ""


def test_provider_override_does_not_synthesize_default_model(
    monkeypatch, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.yml"
    config_path.write_text(
        yaml.safe_dump({"workspace": {"path": str(tmp_path / "workspace")}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("PENGUIN_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.setenv("PENGUIN_CWD", str(tmp_path / "outside-project"))
    monkeypatch.delenv("PENGUIN_DEFAULT_MODEL", raising=False)
    monkeypatch.setenv("PENGUIN_DEFAULT_PROVIDER", "anthropic")
    monkeypatch.delenv("PENGUIN_WORKSPACE", raising=False)

    cfg = config_module.Config.load_config()

    assert cfg.model_config.model == ""
    assert cfg.model_config.provider == "anthropic"


def test_environment_only_model_survives_first_project_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first dashboard save must keep the daemon's explicit service settings."""
    path = tmp_path / "config.yml"
    monkeypatch.setenv("PENGUIN_DEFAULT_MODEL", "local-test")
    monkeypatch.setenv("PENGUIN_DEFAULT_PROVIDER", "openai_compatible")
    monkeypatch.setenv("PENGUIN_CLIENT_PREFERENCE", "native")
    monkeypatch.setenv("PENGUIN_WORKSPACE", str(tmp_path / "workspace"))
    before = config_module.Config.load_config(path)
    path.write_text("gateway:\n  concurrency: 2\n", encoding="utf-8")
    after = config_module.Config.load_config(path)
    for config in (before, after):
        assert config.model_config.model == "local-test"
        assert config.model_config.provider == "openai_compatible"
        assert config.workspace_path == tmp_path / "workspace"
