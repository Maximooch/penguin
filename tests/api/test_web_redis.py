"""Process-only, bounded Redis configuration. None of these tests connect."""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest

from penguin.config_security import load_env_defaults
from penguin.web.services import web_redis
from penguin.web.services.web_admission import AdmissionUnavailable

if TYPE_CHECKING:
    from pathlib import Path


_PREFIX = "PENGUIN_WEB_REDIS_"


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith(_PREFIX):
            monkeypatch.delenv(key)


def test_operator_controls_cannot_be_loaded_or_aliased_from_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    keys = ["URL", "SCOPE", "PASSWORD_FILE", "USERNAME", "PASSWORD"]
    path = tmp_path / ".env"
    path.write_text(
        "".join(f"{_PREFIX}{key}=untrusted\n" for key in keys)
        + "PENGUIN_WEB_RATE_AUTH_PER_MINUTE=0\n"
        + "PENGUIN_WEB_QUOTA_USER_PER_DAY=0\n"
        + "REDIS_TEST_ALIAS=${PENGUIN_WEB_REDIS_URL}\n",
        encoding="utf-8",
    )
    with patch.dict(os.environ):
        os.environ.pop("PENGUIN_WEB_RATE_AUTH_PER_MINUTE", None)
        os.environ.pop("PENGUIN_WEB_QUOTA_USER_PER_DAY", None)
        load_env_defaults(str(path))
        assert web_redis.configured_redis() is None
        assert "PENGUIN_WEB_RATE_AUTH_PER_MINUTE" not in os.environ
        assert "PENGUIN_WEB_QUOTA_USER_PER_DAY" not in os.environ
        assert "REDIS_TEST_ALIAS" not in os.environ


@pytest.mark.parametrize(
    "url",
    [
        "redis://remote.example",
        "redis://192.0.2.10",
        "redis://localHost.example",
        "redis://[::ffff:192.0.2.10]",
        "rediss://host?ssl_cert_reqs=none",
        "rediss://host?socket_timeout=300",
        "rediss://account:private@host",
        "rediss://host/1#test",
        "rediss://host:0",
        "redis://",
        "rediss://host/a",
        "http://localhost",
        "unix:///tmp/cache.sock",
        "rediss://host/\n1",
        "rediss://host\\name",
    ],
)
def test_deny_unsafe_endpoints_without_dialing(url: str) -> None:
    with pytest.raises(ValueError):
        web_redis._connection_options({"URL": url})


@pytest.mark.parametrize(
    ("url", "host", "secure"),
    [
        ("redis://localhost:6379/3", "127.0.0.1", False),
        ("redis://127.0.0.2/3", "127.0.0.2", False),
        ("redis://[::1]/3", "::1", False),
        ("rediss://remote.example/3", "remote.example", True),
    ],
)
def test_tls_and_timeout_options(url: str, host: str, secure: bool) -> None:
    values = web_redis._connection_options({"URL": url})
    assert values["host"] == host and values["db"] == 3 and values["port"] == 6379
    assert values["ssl"] is secure
    assert values["ssl_cert_reqs"] == "required" and values["ssl_check_hostname"]
    assert 0 < values["socket_connect_timeout"] <= 1
    assert 0 < values["socket_timeout"] <= 1


def test_secret_file_must_be_single_private_and_bounded(tmp_path: Path) -> None:
    path = tmp_path / "auth.secret"
    settings = {
        "URL": "rediss://remote.example:6380",
        "USERNAME": "web",
        "PASSWORD_FILE": str(path),
    }
    path.write_text("synthetic-secret\n", encoding="utf-8")
    path.chmod(0o600)
    values = web_redis._connection_options(settings)
    assert values["username"] == "web" and values["password"] == "synthetic-secret"
    path.write_bytes(b"x" * 4097)
    with pytest.raises(ValueError):
        web_redis._connection_options(settings)
    path.write_bytes(b"synthetic-key")
    path.with_suffix(".other").hardlink_to(path)
    with pytest.raises(PermissionError):
        web_redis._connection_options(settings)
    settings["PASSWORD_FILE"] = "relative.txt"
    with pytest.raises(ValueError):
        web_redis._connection_options(settings)


def test_missing_dependency_partial_settings_and_failures_never_go_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert web_redis.configured_redis() is None
    connect = Mock(side_effect=AssertionError("Unexpected network"))
    monkeypatch.setattr(web_redis, "_connect", connect)
    monkeypatch.setenv(_PREFIX + "URL", "redis://127.0.0.1")
    partial = web_redis.configured_redis()
    assert partial is not None
    with pytest.raises(AdmissionUnavailable):
        partial.execute("return 1", ["key"], [])
    monkeypatch.setenv(_PREFIX + "SCOPE", "test")
    monkeypatch.setitem(sys.modules, "redis.exceptions", None)
    configured = web_redis.configured_redis()
    assert configured is not None
    with pytest.raises(AdmissionUnavailable):
        configured.execute("return 1", ["key"], [])
    connect.assert_not_called()


def test_driver_is_lazy_and_connection_details_are_not_exposed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = pytest.importorskip("redis")
    secret = "test-credential-must-not-leak"
    monkeypatch.setenv(_PREFIX + "URL", "rediss://remote.example")
    monkeypatch.setenv(_PREFIX + "SCOPE", "test")
    factory = Mock(side_effect=redis.exceptions.ConnectionError(secret))
    monkeypatch.setattr(redis, "Redis", factory)
    backend = web_redis.configured_redis()
    assert backend is not None
    factory.assert_not_called()
    with pytest.raises(AdmissionUnavailable) as caught:
        backend.execute("return 1", ["key"], [])
    assert secret not in str(caught.value) and caught.value.__suppress_context__
    assert factory.call_count == 1


@pytest.mark.parametrize("suffix", ["", "-shm", "-journal", "-wal"])
def test_webhook_store_rejects_indirect_database_and_journal_files(
    tmp_path: Path, suffix: str
) -> None:
    from penguin.web.services.github_delivery import DeliveryQueue

    data = tmp_path / "outside"
    data.write_bytes(b"private")
    data.chmod(0o600)
    path = tmp_path / "deliveries.db"
    path.with_name(path.name + suffix).hardlink_to(data)
    with pytest.raises(PermissionError):
        DeliveryQueue(path)
    assert data.read_bytes() == b"private"
