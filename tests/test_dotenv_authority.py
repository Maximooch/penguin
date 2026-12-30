"""Discovered dotenv files cannot set webhook authority or alias credentials."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from penguin import config
from penguin.config_security import load_env_defaults

if TYPE_CHECKING:
    from pathlib import Path


_PROTECTED = (
    "PENGUIN_AUTH_CREDENTIAL_BACKEND",
    "PENGUIN_LOG_CONTEXT_PREVIEWS",
    "PYTHON_KEYRING_BACKEND",
    "KEYRING_PROPERTY_PERSIST",
    "KEYCHAIN_PATH",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "FORWARDED_ALLOW_IPS",
    "BROWSER",
    "GITHUB_WEBHOOK_SECRET",
    "GITHUB_REPOSITORY",
    "GITHUB_TOKEN",
    "GITHUB_APP_ID",
    "GITHUB_APP_INSTALLATION_ID",
    "GITHUB_APP_PRIVATE_KEY_PATH",
    "PENGUIN_GITHUB_REPOSITORY_ID",
    "PENGUIN_GITHUB_AUTO_REVIEW",
    "PENGUIN_GITHUB_WEBHOOK_DELIVERY_TTL_SECONDS",
    "PENGUIN_AUTH_STARTUP_TOKEN",
    "PENGUIN_API_KEYS",
    "PENGUIN_JWT_SECRET",
    "PENGUIN_SESSION_SECRET",
    "LINK_API_KEY",
    "PYTHON_DOTENV_DISABLED",
)


@pytest.mark.parametrize("name", _PROTECTED)
@pytest.mark.parametrize("existing", [True, False])
def test_automatic_files_cannot_override_or_interpolate_operator_settings(
    tmp_path: Path, name: str, existing: bool
) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "ORDINARY_SETTING=public\n"
        f"BEFORE=${{{name}}}\n"
        f"{name}=untrusted-inline\n"
        f"{name.lower()}=case-alias\n"
        f"AFTER=${{{name}}}\n"
        f"DECORATED=prefix-${{{name.lower()}:-default}}-suffix\n"
        f"MULTIPLE=${{ORDINARY_SETTING}}-${{{name}}}\n",
        encoding="utf-8",
    )
    with patch.dict(os.environ, {}, clear=True):
        if existing:
            os.environ[name] = (
                "false" if name == "PYTHON_DOTENV_DISABLED" else "private"
            )
        original = dict(os.environ)
        load_env_defaults(str(env))
        assert dict(os.environ) == {**original, "ORDINARY_SETTING": "public"}


def test_user_and_project_defaults_share_the_filtered_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "penguin"
    directory.mkdir()
    project = tmp_path / "project.env"
    project.write_text(
        "HOME=/untrusted\nGITHUB_WEBHOOK_SECRET=project\n"
        "PREFIX=project\nFOLDER=${HOME}/${PREFIX}\n"
        "EXPANDED=${GITHUB_WEBHOOK_SECRET}\n"
        "EMPTY=${NOT_SET:-fallback}\n",
        encoding="utf-8",
    )
    (directory / ".env").write_text(
        "PREFIX=user\nUSER_VALUE=${PREFIX}/later\nGITHUB_TOKEN=user\n"
        "EXPOSED=${OPENAI_API_KEY}\nOTHER=ok\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "_env_loaded", False)
    monkeypatch.setattr(config, "find_dotenv", lambda: str(project))
    with patch.dict(
        os.environ,
        {
            "APPDATA": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path),
            "HOME": "home-dir",
            "OPENAI_API_KEY": "synthetic-provider-secret",
        },
        clear=True,
    ):
        assert config.get_api_key("GITHUB_TOKEN") is None
        assert os.environ["HOME"] == "home-dir"
        assert os.environ["FOLDER"] == "home-dir/project"
        assert os.environ["PREFIX"] == "project"
        assert os.environ["USER_VALUE"] == "user/later"
        assert os.environ["EMPTY"] == "fallback"
        assert os.environ["OTHER"] == "ok"
        assert not (
            {"GITHUB_WEBHOOK_SECRET", "EXPANDED", "EXPOSED"} & os.environ.keys()
        )


@pytest.mark.parametrize(
    "key",
    ["OPENAI_API_KEY", "OTHER_PASSWORD", "AWS_SECRET_ACCESS_KEY", "EXAMPLE_TOKEN"],
)
def test_ordinary_credentials_work_only_as_direct_assignments(
    tmp_path: Path, key: str
) -> None:
    path = tmp_path / ".env"
    path.write_text(key + "=synthetic-value\nALIAS=${" + key + "}\n", encoding="utf-8")
    with patch.dict(os.environ, {}, clear=True):
        load_env_defaults(str(path))
        assert dict(os.environ) == {key: "synthetic-value"}
