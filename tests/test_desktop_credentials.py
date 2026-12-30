"""Opt-in native-keyring storage with no dependency on a live desktop session."""

from __future__ import annotations

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from penguin.llm.model_config import ModelConfig
from penguin.llm.provider_registry import ProviderRegistry
from penguin.security import desktop_store
from penguin.security.desktop_store import DesktopStore, DesktopStoreError
from penguin.setup import wizard
from penguin.web.services import provider_credentials as credentials

_BACKEND = "PENGUIN_AUTH_CREDENTIAL_BACKEND"


class MemoryKeyring:
    """Implement just the OS interface used by the store."""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.reads = 0
        self.ignore_write = False

    def get_password(self, service: str, username: str) -> str | None:
        self.reads += 1
        return self.entries.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        if not self.ignore_write:
            self.entries[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        del self.entries[(service, username)]


@pytest.fixture(autouse=True)
def ring(monkeypatch: pytest.MonkeyPatch) -> MemoryKeyring:
    fake = MemoryKeyring()
    monkeypatch.setattr(desktop_store, "_native_keyring", lambda: fake)
    monkeypatch.setenv(_BACKEND, "keyring")
    return fake


def _store() -> DesktopStore:
    return DesktopStore(credentials._store_path(), "providers")


def _save(name: str = "openrouter", key: str = "saved-value") -> None:
    credentials.set_provider_credential(name, {"type": "api", "key": key})


def test_absent_vault_does_not_touch_desktop(
    tmp_path: Path, ring: MemoryKeyring
) -> None:
    vault = DesktopStore(tmp_path / "absent" / "client", "mcp-oauth")
    assert vault.read() is None
    assert ring.reads == 0
    assert not vault.path.parent.exists()
    vault.check_available()
    assert ring.reads == 1
    assert ring.entries == {}
    assert not vault.path.parent.exists()


def test_large_record_and_reentrant_updates(ring: MemoryKeyring) -> None:
    vault = _store()
    record = {"access": "opaque-credential" * 4096, "expires": 42}
    with vault.transaction(), vault.transaction():
        assert vault.read() is None
        vault.write(record)
        assert vault.read() == record
    assert _store().read() == record
    key = next(iter(ring.entries.values()))
    assert len(key) < 100
    assert not credentials._store_path().exists()
    ciphertext = vault.path.read_text("ascii")
    assert "opaque-credential" not in ciphertext and key not in ciphertext
    if os.name == "posix":
        assert stat.S_IMODE(vault.path.stat().st_mode) == 0o600
    vault.delete()
    vault.delete()
    assert not vault.path.exists() and not ring.entries


def test_other_store_or_namespace_cannot_open_an_envelope(
    tmp_path: Path, ring: MemoryKeyring
) -> None:
    original = _store()
    original.write({"protected": True})
    other = DesktopStore(tmp_path / "other", "providers")
    other.write({"protected": False})
    other.path.write_bytes(original.path.read_bytes())
    other.check_available()
    with pytest.raises(DesktopStoreError):
        other.read()
    same_path = DesktopStore(credentials._store_path(), "mcp-oauth")
    with pytest.raises(DesktopStoreError):
        same_path.write({})
    assert original.read() == {"protected": True}
    assert len(ring.entries) == 2


def test_missing_native_key_cannot_reinitialize_existing_store(
    ring: MemoryKeyring,
) -> None:
    vault = _store()
    _save()
    original = vault.path.read_bytes()
    ring.entries.clear()
    for action in (vault.check_available, vault.read, vault.delete, _save):
        with pytest.raises(DesktopStoreError):
            action()
        assert not ring.entries
        assert vault.path.read_bytes() == original


def test_failure_to_save_key_leaves_no_plaintext_or_vault(ring: MemoryKeyring) -> None:
    ring.ignore_write = True
    with pytest.raises(DesktopStoreError):
        _save()
    assert not _store().path.exists()
    assert not credentials._store_path().exists()


def test_backend_errors_are_sanitized_and_never_fall_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def unavailable() -> Any:
        raise FileNotFoundError("sensitive-backend-info")

    monkeypatch.setattr(desktop_store, "_native_keyring", unavailable)
    for action in (_store().check_available, _save):
        with pytest.raises(DesktopStoreError) as exc:
            action()
        assert "sensitive-backend-info" not in str(exc.value)
    assert not wizard._persist_api_key("openai", "sensitive-entry")
    assert not credentials._store_path().exists()
    assert not (wizard._user_config_dir() / ".env").exists()
    assert "sensitive-" not in caplog.text
    assert "OPENAI_API_KEY" not in os.environ


def test_atomic_failure_keeps_previous_value(monkeypatch: pytest.MonkeyPatch) -> None:
    _save()

    def fail(*args: Any) -> None:
        raise OSError("failed write")

    monkeypatch.setattr(desktop_store, "atomic_write_text", fail)
    with pytest.raises(DesktopStoreError):
        _save(key="second")
    assert credentials.get_provider_credential("openrouter") == {
        "type": "api",
        "key": "saved-value",
    }


def test_tampering_and_oversize_input_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = _store()
    vault.write({"old": 1})
    original = vault.path.read_bytes()
    monkeypatch.setattr(desktop_store, "_MAX_BYTES", len(original))
    with pytest.raises(DesktopStoreError):
        vault.write({"large": "x" * len(original)})
    assert vault.path.read_bytes() == original
    for value in (b"broken", original + b"_"):
        vault.path.write_bytes(value)
        with pytest.raises(DesktopStoreError):
            vault.read()
        with pytest.raises(DesktopStoreError):
            vault.write({"new": 2})
        assert vault.path.read_bytes() == value


def test_unsafe_files_never_reach_the_native_backend(
    tmp_path: Path, ring: MemoryKeyring
) -> None:
    vault = _store()
    victim = tmp_path / "victim"
    victim.write_bytes(b"keep")
    victim.chmod(0o600)
    os.link(victim, vault.path)
    for action in (vault.read, vault.delete, _save):
        with pytest.raises(DesktopStoreError):
            action()
    assert ring.reads == 0
    assert victim.read_bytes() == b"keep"


@pytest.mark.parametrize("namespace", ["", "custom", "providers/../other"])
def test_unrecognized_locations_refused(tmp_path: Path, namespace: str) -> None:
    with pytest.raises(DesktopStoreError):
        DesktopStore(tmp_path / "item", namespace)
    with pytest.raises(DesktopStoreError):
        DesktopStore(Path("item"), "providers")
    with pytest.raises(DesktopStoreError):
        DesktopStore(tmp_path / ".." / "item", "providers")


def test_separate_instances_serialize_the_entire_transaction() -> None:
    def increment(_: int) -> None:
        vault = _store()
        with vault.transaction():
            value = vault.read() or {"count": 0}
            vault.write({"count": value["count"] + 1})

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(increment, range(20)))
    assert _store().read() == {"count": 20}


def test_plaintext_switching_is_explicit_and_never_migrates(
    monkeypatch: pytest.MonkeyPatch, ring: MemoryKeyring
) -> None:
    monkeypatch.delenv(_BACKEND)
    _save(key="plaintext-original")
    plaintext = credentials._store_path()
    original = plaintext.read_bytes()
    assert ring.reads == 0
    monkeypatch.setenv(_BACKEND, "keyring")
    assert credentials.get_provider_credential("openrouter") is None
    _save()
    _save("openai", "second-provider")
    monkeypatch.setenv("OPENROUTER_API_KEY", "explicit-process-key")
    assert (
        credentials.get_provider_credential("openrouter")["key"]
        == "explicit-process-key"
    )
    assert credentials.remove_provider_credential("openrouter")
    assert credentials.get_provider_credential("openai")["key"] == "second-provider"
    assert credentials.remove_provider_credential("openai")
    assert not credentials.remove_provider_credential("openai")
    assert not _store().path.exists()
    assert not ring.entries
    assert plaintext.read_bytes() == original
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert credentials.get_provider_credential("openrouter") is None
    monkeypatch.setenv(_BACKEND, "file")
    assert (
        credentials.get_provider_credential("openrouter")["key"] == "plaintext-original"
    )


def test_unknown_backend_cannot_save_plaintext(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(_BACKEND, "keyrig")
    with pytest.raises(ValueError, match="file or keyring"):
        _save()
    assert not credentials._store_path().exists()
    assert not wizard._persist_api_key("openai", "no-fallback")


def test_existing_legacy_records_do_not_return_after_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_BACKEND)
    for name in ("PENGUIN_PROVIDER_CREDENTIALS_STORE", "PENGUIN_PROVIDER_AUTH_STORE"):
        monkeypatch.delenv(name, raising=False)
    path = credentials._legacy_store_path()
    path.parent.mkdir(parents=True)
    record = {"type": "api", "key": "old"}
    path.write_text(json.dumps({"providers": {"openai": record}}), encoding="utf-8")
    with pytest.warns(UserWarning, match="legacy"):
        assert credentials.remove_provider_credential("openai")
    assert credentials.get_provider_credential("openai") is None


@pytest.mark.parametrize(
    "old", [b"broken", b"[]", b'{"version":2,"providers":{}}', b'{"other":{}}']
)
def test_invalid_plaintext_cannot_be_overwritten(
    monkeypatch: pytest.MonkeyPatch, old: bytes
) -> None:
    monkeypatch.delenv(_BACKEND)
    path = credentials._store_path()
    path.write_bytes(old)
    with pytest.raises(ValueError, match="Cannot update"):
        _save()
    assert path.read_bytes() == old


def test_setup_credentials_reach_only_private_builtin_client() -> None:
    assert wizard._persist_api_key("openai", "from-wizard")
    assert not (wizard._user_config_dir() / ".env").exists()
    assert "OPENAI_API_KEY" not in os.environ
    assert wizard.check_provider_ready(
        {"model": {"provider": "openai", "default": "test"}}
    )
    original = ModelConfig(model="test", provider="openai", client_preference="native")
    registry = ProviderRegistry(
        native_adapter_factory=lambda _, config: config,
        litellm_gateway_loader=lambda _: None,
    )
    private, _ = registry.resolve_handler(original)
    assert private.api_key == "from-wizard"
    assert original.api_key is None
    custom, _ = registry.resolve_handler(
        original, base_url="https://gateway.invalid/v1"
    )
    assert custom.api_key is None
