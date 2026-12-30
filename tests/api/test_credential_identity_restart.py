"""Verify caller isolation and key retention across independent web processes."""

from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from fastapi import FastAPI, WebSocketException
from fastapi.testclient import TestClient

from penguin.config import get_user_config_path
from penguin.config_security import load_env_defaults
from penguin.security.credential_identity import local_identity_key
from penguin.web.middleware import auth

if TYPE_CHECKING:
    from pathlib import Path

_API_KEY = "offline-identity-test-key-A"
_OTHER = "offline-identity-test-key-B"


@pytest.fixture(autouse=True)
def profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("PENGUIN_JWT_SECRET", "PENGUIN_SESSION_SECRET", "LINK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", f"{_API_KEY},{_OTHER}")
    path = get_user_config_path().parent / "private" / "credential-owner.key"
    assert path.is_relative_to(tmp_path)
    return path


def _owner(config: auth.AuthConfig, **headers: str) -> str | None:
    connection = SimpleNamespace(headers=headers, cookies={})
    verified = auth.authenticate_connection(connection, config)
    return auth.connection_approval_owner(connection, verified, config)


def test_profile_owner_survives_process_restart_and_signing_key_does_not(
    profile: Path,
) -> None:
    code = """
import hashlib, json, os
from penguin.web.middleware import auth
config = auth.AuthConfig()
login = auth.authenticate_local_session_token('offline-identity-test-key-A', config)
signing = hashlib.sha256(auth.get_session_secret(config).encode()).hexdigest()
assert 'PENGUIN_SESSION_SECRET' not in os.environ
print(login['metadata']['approval_owner'], signing)
"""

    def fresh_process() -> tuple[str, str]:
        output = subprocess.run(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            text=True,
            check=True,
            timeout=30,
        )
        owner, cookie = output.stdout.strip().splitlines()[-1].split()
        return owner, cookie

    first, cookie = fresh_process()
    second, new_cookie = fresh_process()
    assert first == second == _owner(auth.AuthConfig(), **{"X-API-Key": _API_KEY})
    assert _owner(auth.AuthConfig(), **{"X-API-Key": _OTHER}) != first
    assert cookie != new_cookie
    assert len(profile.read_bytes()) == 32
    for file in profile.parent.iterdir():
        assert _API_KEY.encode() not in file.read_bytes()
    if os.name == "posix":
        assert profile.stat().st_mode & 0o077 == 0
        assert profile.parent.stat().st_mode & 0o077 == 0


def test_cookie_requires_fresh_login_after_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = auth.AuthConfig()
    exchange = auth.authenticate_local_session_token(_API_KEY, config)
    token = auth.create_session_token(
        exchange["subject"],
        auth_method=exchange["method"],
        metadata=exchange["metadata"],
        config=config,
    )
    owner = auth.validate_session_token(token, config)["metadata"]["approval_owner"]
    monkeypatch.setattr(auth, "_EPHEMERAL_COOKIE_SECRET", "r" * 48)
    with pytest.raises(auth.AuthenticationError):
        auth.validate_session_token(token, config)
    assert _owner(config, **{"X-API-Key": _API_KEY}) == owner


def test_explicit_secrets_support_multiple_workers_and_rotation(
    profile: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_JWT_SECRET", "a" * 48)
    first = auth.AuthConfig()
    bearer = auth.AuthenticationMiddleware(FastAPI(), config=first).create_jwt("tester")
    key = _owner(first, **{"X-API-Key": _API_KEY})
    token = _owner(first, Authorization=f"Bearer {bearer}")
    assert key and token and key != token
    assert token == _owner(auth.AuthConfig(), Authorization=f"Bearer {bearer}")
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "b" * 48)
    assert key != _owner(first, **{"X-API-Key": _API_KEY})
    assert token != _owner(first, Authorization=f"Bearer {bearer}")
    assert not profile.exists()


def test_concurrent_first_use_retains_one_key(profile: Path) -> None:
    with ThreadPoolExecutor(max_workers=8) as pool:
        keys = set(pool.map(lambda _: local_identity_key(), range(32)))
    assert keys == {profile.read_bytes()}


def test_invalid_key_rejects_http_and_websocket_without_silent_rotation(
    profile: Path,
) -> None:
    local_identity_key()
    profile.write_bytes(b"partial")
    app = FastAPI()
    app.add_middleware(auth.AuthenticationMiddleware, config=auth.AuthConfig())

    @app.get("/check")
    async def check() -> None:
        pytest.fail("A request reached the handler without an identity")

    headers = {"X-API-Key": _API_KEY}
    response = TestClient(app).get("/check", headers=headers)
    assert response.status_code == 503
    assert str(profile) not in response.text and _API_KEY not in response.text
    with pytest.raises(WebSocketException) as failure:
        auth.websocket_approval_owner(
            SimpleNamespace(headers=headers), {"method": "api_key"}
        )
    assert failure.value.code == 1013
    assert profile.read_bytes() == b"partial"


def test_reject_hardlinked_identity_file(profile: Path) -> None:
    original = local_identity_key()
    os.link(profile, profile.with_suffix(".other"))
    with pytest.raises(PermissionError):
        local_identity_key()
    assert profile.read_bytes() == original


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
@pytest.mark.parametrize("parent", [False, True])
def test_reject_shared_storage(profile: Path, parent: bool) -> None:
    original = local_identity_key()
    target = profile.parent if parent else profile
    target.chmod(0o755 if parent else 0o644)
    with pytest.raises(PermissionError):
        local_identity_key()
    assert profile.read_bytes() == original


def test_dotenv_cannot_supply_authentication_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = (
        "PENGUIN_AUTH_ENABLED",
        "PENGUIN_ALLOW_INSECURE_NO_AUTH",
        "PENGUIN_API_KEYS",
        "PENGUIN_SESSION_SECRET",
        "PENGUIN_AUTH_STARTUP_TOKEN",
        "PENGUIN_JWT_SECRET",
        "PENGUIN_PUBLIC_ENDPOINTS",
        "PENGUIN_A2A_API_KEY",
        "PENGUIN_LINK_AUTH_REQUIRED",
        "LINK_API_KEY",
        "PENGUIN_PERMISSION_REPLY_REQUIRE_SESSION",
        "penguin_jwt_secret",
    )
    for name in (*names, "PYTHON_DOTENV_DISABLED", "EXAMPLE_OPTION"):
        monkeypatch.delenv(name, raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "".join(f"{key}=unsafe\n" for key in names) + "EXAMPLE_OPTION=safe\n",
        encoding="utf-8",
    )
    load_env_defaults(str(dotenv))
    assert not set(names).intersection(os.environ)
    assert os.environ.pop("EXAMPLE_OPTION") == "safe"
