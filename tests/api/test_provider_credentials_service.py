"""Tests for general provider credentials service behavior."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from penguin.web.services import provider_credentials


def _use_default_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("PENGUIN_PROVIDER_CREDENTIALS_STORE", raising=False)
    monkeypatch.delenv("PENGUIN_PROVIDER_AUTH_STORE", raising=False)
    # Assert containment before any test credential is written.
    assert Path.home().resolve() == tmp_path.resolve()
    assert provider_credentials._store_path().resolve().is_relative_to(tmp_path)
    assert provider_credentials._legacy_store_path().resolve().is_relative_to(tmp_path)


def test_credentials_default_store_path_and_permissions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _use_default_stores(tmp_path, monkeypatch)

    provider_credentials.set_provider_credential(
        "openrouter", {"type": "api", "key": "sk-test"}
    )

    store_path = tmp_path / ".config" / "penguin" / "providers" / "credentials.json"
    assert store_path.exists()
    payload = json.loads(store_path.read_text(encoding="utf-8"))
    assert payload["providers"]["openrouter"]["key"] == "sk-test"

    if os.name == "posix":
        assert os.stat(store_path).st_mode & 0o777 == 0o600
    else:
        assert os.access(store_path, os.R_OK | os.W_OK)


def test_credentials_reads_legacy_store_when_primary_missing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _use_default_stores(tmp_path, monkeypatch)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    legacy_path = tmp_path / ".config" / "penguin" / "provider_auth.json"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": {
                    "openrouter": {"type": "api", "key": "legacy-key"},
                },
            }
        ),
        encoding="utf-8",
    )

    records = provider_credentials.get_provider_credentials()
    assert records["openrouter"]["key"] == "legacy-key"


def test_apply_oauth_credentials_updates_openai_runtime(monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_OAUTH_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_OAUTH_REFRESH_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_OAUTH_EXPIRES_AT_MS", raising=False)
    monkeypatch.delenv("OPENAI_ACCOUNT_ID", raising=False)

    core = SimpleNamespace(
        model_config=SimpleNamespace(provider="openai", api_key=None)
    )
    provider_credentials.apply_credentials_to_runtime(
        core,
        "openai",
        {
            "type": "oauth",
            "access": "oauth-access-token",
            "refresh": "oauth-refresh-token",
            "expires": 1700000000000,
            "accountId": "acct_987",
        },
    )

    assert os.environ["OPENAI_OAUTH_ACCESS_TOKEN"] == "oauth-access-token"
    assert os.environ["OPENAI_OAUTH_REFRESH_TOKEN"] == "oauth-refresh-token"
    assert os.environ["OPENAI_OAUTH_EXPIRES_AT_MS"] == "1700000000000"
    assert os.environ["OPENAI_ACCOUNT_ID"] == "acct_987"
    assert core.model_config.api_key == "oauth-access-token"


def test_oauth_record_refresh_window_helpers() -> None:
    now_ms = 1_700_000_000_000
    record = {
        "type": "oauth",
        "access": "access-token",
        "refresh": "refresh-token",
        "expires": now_ms + 1_000,
    }

    assert provider_credentials.oauth_record_expired(record, now_ms=now_ms) is False
    assert (
        provider_credentials.oauth_record_needs_refresh(
            record,
            now_ms=now_ms,
            refresh_window_ms=5_000,
        )
        is True
    )

    expired = dict(record)
    expired["expires"] = now_ms - 1
    assert provider_credentials.oauth_record_expired(expired, now_ms=now_ms) is True
    assert (
        provider_credentials.oauth_record_needs_refresh(
            expired,
            now_ms=now_ms,
            refresh_window_ms=0,
        )
        is True
    )


def test_openai_stored_oauth_beats_environment_api_key(tmp_path: Path, monkeypatch) -> None:
    _use_default_stores(tmp_path, monkeypatch)
    monkeypatch.delenv("OPENAI_OAUTH_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_OAUTH_REFRESH_TOKEN", raising=False)
    monkeypatch.delenv("OPENAI_OAUTH_EXPIRES_AT_MS", raising=False)
    monkeypatch.delenv("OPENAI_ACCOUNT_ID", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-openai")

    provider_credentials.set_provider_credential(
        "openai",
        {
            "type": "oauth",
            "access": "oauth-access",
            "refresh": "oauth-refresh",
            "expires": 1_900_000_000_000,
            "accountId": "acct-123",
        },
    )

    record = provider_credentials.get_provider_credential("openai")

    assert record is not None
    assert record["type"] == "oauth"
    assert record["access"] == "oauth-access"
    assert "key" not in record


def test_placeholder_api_record_is_not_treated_as_connected(monkeypatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    assert (
        provider_credentials.provider_connected(
            "openrouter",
            {"openrouter": {"type": "api", "key": "sk-test"}},
        )
        is False
    )


def test_placeholder_api_record_does_not_override_runtime_key(monkeypatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    core = SimpleNamespace(
        model_config=SimpleNamespace(provider="openrouter", api_key="sk-real-runtime")
    )

    provider_credentials.apply_credentials_to_runtime(
        core,
        "openrouter",
        {"type": "api", "key": "sk-test"},
    )

    assert core.model_config.api_key == "sk-real-runtime"
    assert os.getenv("OPENROUTER_API_KEY") is None


def test_modal_structured_record_round_trip_and_runtime(monkeypatch) -> None:
    for name in (
        "MODAL_ENDPOINT",
        "MODAL_PROXY_TOKEN_ID",
        "MODAL_PROXY_TOKEN_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)

    provider_credentials.set_provider_credential(
        "modal",
        {
            "type": "modal",
            "endpoint": " https://example-endpoint.modal.direct ",
            "tokenId": " wk-test ",
            "tokenSecret": " ws-test ",
        },
    )
    record = provider_credentials.get_provider_credential("modal")

    assert record == {
        "type": "modal",
        "endpoint": "https://example-endpoint.modal.direct",
        "tokenId": "wk-test",
        "tokenSecret": "ws-test",
    }
    assert provider_credentials.provider_connected("modal", {"modal": record}) is True

    core = SimpleNamespace(
        model_config=SimpleNamespace(provider="modal", api_base=None)
    )
    provider_credentials.apply_credentials_to_runtime(core, "modal", record)

    assert os.getenv("MODAL_ENDPOINT") == "https://example-endpoint.modal.direct"
    assert os.getenv("MODAL_PROXY_TOKEN_ID") == "wk-test"
    assert os.getenv("MODAL_PROXY_TOKEN_SECRET") == "ws-test"
    assert core.model_config.api_base == "https://example-endpoint.modal.direct"


def test_modal_structured_record_requires_all_fields() -> None:
    for payload in (
        {"type": "modal", "tokenId": "wk", "tokenSecret": "ws"},
        {"type": "modal", "endpoint": "https://example-endpoint.modal.direct", "tokenSecret": "ws"},
        {"type": "modal", "endpoint": "https://example-endpoint.modal.direct", "tokenId": "wk"},
    ):
        with pytest.raises(ValueError):
            provider_credentials.set_provider_credential("modal", payload)


def test_modal_record_can_come_from_environment(
    monkeypatch, isolate_provider_credentials
) -> None:
    monkeypatch.setenv("MODAL_ENDPOINT", "https://example-endpoint.modal.direct")
    monkeypatch.setenv("MODAL_PROXY_TOKEN_ID", "wk-test")
    monkeypatch.setenv("MODAL_PROXY_TOKEN_SECRET", "ws-test")

    assert provider_credentials.provider_connected("modal") is True
