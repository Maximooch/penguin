"""All repositories, profiles, credentials and settings are private to one test."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import pytest

from penguin.environments import EnvironmentManager

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@pytest.fixture(autouse=True)
def private_home(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Keep Windows checkout paths short, including on a CI runner."""
    with TemporaryDirectory(prefix="pe-") as name:
        base = Path(name).resolve()
        home = base / "home"
        home.mkdir()
        for key in (
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "XDG_CONFIG_HOME",
        ):
            monkeypatch.setenv(key, str(home))
        for key in (
            "PENGUIN_PROVIDER_CREDENTIALS_STORE",
            "PENGUIN_PROVIDER_AUTH_STORE",
        ):
            monkeypatch.setenv(key, str(home / f"{key}.json"))
        monkeypatch.setenv("PENGUIN_WORKSPACE", str(base / "ws"))
        monkeypatch.setenv("PENGUIN_ENVIRONMENT_HOME", str(home / "environments"))
        monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
        monkeypatch.setenv("PENGUIN_TOOL_ENVIRONMENT", "local")
        yield base


@pytest.fixture
def manager(private_home: Path) -> EnvironmentManager:
    workspace = private_home / "ws"
    workspace.mkdir()
    return EnvironmentManager(workspace)


@pytest.fixture
def git(private_home: Path) -> Callable[..., bytes]:
    """Run local Git in the designated temporary fixture only."""
    binary = shutil.which("git")
    if binary is None:
        pytest.skip("Git is required for worktree contracts")

    def execute(root: Path, *args: str) -> bytes:
        assert root.resolve().is_relative_to(private_home)
        env = {
            name: os.environ[name]
            for name in (
                "HOME",
                "USERPROFILE",
                "PATH",
                "SYSTEMROOT",
                "WINDIR",
                "TMP",
                "TEMP",
            )
            if name in os.environ
        }
        env.update(
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_TERMINAL_PROMPT="0",
            GIT_ALLOW_PROTOCOL="none",
        )
        return subprocess.run(
            [
                binary,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=root,
            check=True,
            capture_output=True,
            env=env,
            timeout=15,
        ).stdout

    return execute


@pytest.fixture
def repository(private_home: Path, git: Callable[..., bytes]) -> Path:
    repo = private_home / "our repo & files"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "main.py").write_bytes(b"base\n")
    (repo / ".gitignore").write_bytes(b"ignored.txt\n")
    git(repo, "add", "--", "main.py", ".gitignore")
    git(repo, "commit", "-qm", "Fixture base")
    return repo
