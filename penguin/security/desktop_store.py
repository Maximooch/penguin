"""Small authenticated vaults backed by an explicitly selected native keyring."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Any, Protocol

from penguin.auth_storage import auth_directory, check_auth_file
from penguin.system.atomic_storage import (
    atomic_write_text,
    interprocess_lock,
    store_lock,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from cryptography.fernet import Fernet

__all__ = ["DesktopStore", "DesktopStoreError"]

_MAX_BYTES = 4 * 1024 * 1024
_ACCOUNT = "penguin-v1"


class DesktopStoreError(RuntimeError):
    """A desktop credential operation failed without disclosing its inputs."""


class _Keyring(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...
    def set_password(self, service: str, username: str, password: str) -> None: ...
    def delete_password(self, service: str, username: str) -> None: ...


def _native_keyring() -> _Keyring:
    """Choose an OS implementation directly. Never dispatch through plugins."""
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring as Backend
    elif sys.platform == "darwin":
        from keyring.backends.macOS import Keyring as Backend
    elif sys.platform.startswith("linux"):
        from keyring.backends.SecretService import Keyring as Backend
    else:
        raise DesktopStoreError("Unsupported desktop credential platform.")
    if Backend.priority <= 0:
        raise DesktopStoreError("Native keyring unavailable.")
    return Backend()


def _existing_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    check_auth_file(info)
    return True


class DesktopStore:
    """Store one JSON object under a path- and purpose-specific native key.

    The native entry holds only a small key so long OAuth records fit on
    Windows. The caller supplies the logical path. The encrypted file has an
    additional .vault suffix and never overlaps an existing plaintext store.
    """

    def __init__(self, path: Path, namespace: str) -> None:
        if (
            namespace not in {"providers", "mcp-oauth"}
            or not path.is_absolute()
            or ".." in path.parts
            or not path.name
        ):
            raise DesktopStoreError("Invalid desktop credential location.")
        self.path = path.with_name(path.name + ".vault")
        self._guard = self.path.with_name(self.path.name + ".lock")
        identity = os.fsencode(os.path.normcase(str(self.path)))
        # Some platforms key entries by service alone.
        self._service = f"Penguin/{namespace}/{hashlib.sha256(identity).hexdigest()}"
        self._lock = store_lock(self.path)
        self._in_transaction = False

    def check_available(self) -> None:
        """Check native access without creating keys, files or directories."""
        try:
            from cryptography.fernet import Fernet

            try:
                auth_directory(self.path.parent, create=False)
                existing = _existing_file(self.path)
            except FileNotFoundError:
                existing = False
            key = _native_keyring().get_password(self._service, _ACCOUNT)
            if key is not None:
                Fernet(key)
            elif existing:
                raise DesktopStoreError("Desktop credential key missing.")
        except Exception:
            raise DesktopStoreError(
                "Cannot access the desktop vault. Check the keyring extra and "
                "unlock the native credential store."
            ) from None

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Serialize updates across threads and processes, allowing nested calls."""
        with self._lock:
            if self._in_transaction:
                yield
                return
            with ExitStack() as stack:
                try:
                    auth_directory(self.path.parent, create=True)
                    _existing_file(self._guard)
                    stack.enter_context(interprocess_lock(self._guard))
                    _existing_file(self.path)
                except (ValueError, OSError):
                    raise DesktopStoreError(
                        "Cannot lock desktop credentials."
                    ) from None
                self._in_transaction = True
                try:
                    yield
                finally:
                    self._in_transaction = False

    def _cipher(self, *, create: bool) -> Fernet:
        from cryptography.fernet import Fernet

        backend = _native_keyring()
        key = backend.get_password(self._service, _ACCOUNT)
        if key is None and create:
            key = Fernet.generate_key().decode("ascii")
            backend.set_password(self._service, _ACCOUNT, key)
            if backend.get_password(self._service, _ACCOUNT) != key:
                raise DesktopStoreError("Native keyring did not save the vault key.")
        if key is None:
            raise DesktopStoreError("Desktop credential key missing.")
        return Fernet(key)

    def read(self) -> dict[str, Any] | None:
        """Return a verified object or None for an absent vault."""
        try:
            auth_directory(self.path.parent, create=False)
            if not _existing_file(self.path):
                return None
        except FileNotFoundError:
            return None
        except OSError:
            raise DesktopStoreError("Unsafe desktop credential path.") from None

        with self.transaction():
            try:
                if not _existing_file(self.path):
                    return None
                flags = (
                    os.O_RDONLY
                    | getattr(os, "O_NONBLOCK", 0)
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_BINARY", 0)
                )
                expected = self.path.lstat()
                with os.fdopen(os.open(self.path, flags), "rb") as stream:
                    actual = os.fstat(stream.fileno())
                    check_auth_file(actual)
                    if not os.path.samestat(expected, actual):
                        raise DesktopStoreError("Desktop vault changed during read.")
                    token = stream.read(_MAX_BYTES + 1)
                if len(token) > _MAX_BYTES:
                    raise DesktopStoreError("Desktop vault exceeds the size limit.")
                data = json.loads(self._cipher(create=False).decrypt(token))
                if (
                    not isinstance(data, dict)
                    or data.get("owner") != self._service
                    or not isinstance(data.get("record"), dict)
                ):
                    raise DesktopStoreError("Invalid vault record.")
                return data["record"]
            except Exception:
                raise DesktopStoreError("Cannot read desktop credentials.") from None

    def write(self, payload: dict[str, Any]) -> None:
        """Replace the whole record only after checking any existing vault."""
        with self.transaction():
            try:
                if not isinstance(payload, dict):
                    raise TypeError("Expected an object")
                record = json.dumps(
                    {"owner": self._service, "record": payload}, allow_nan=False
                ).encode("utf-8")
                if len(record) > _MAX_BYTES:
                    raise DesktopStoreError("Desktop vault exceeds the size limit.")
                missing = self.read() is None
                token = self._cipher(create=missing).encrypt(record)
                if len(token) > _MAX_BYTES:
                    raise DesktopStoreError("Desktop vault exceeds the size limit.")
                atomic_write_text(self.path, token.decode("ascii"))
            except Exception:
                raise DesktopStoreError("Cannot save desktop credentials.") from None

    def delete(self) -> None:
        """Remove the authenticated record and forget its dedicated native key."""
        with self.transaction():
            try:
                if self.read() is not None:
                    self.path.unlink()
                backend = _native_keyring()
                if backend.get_password(self._service, _ACCOUNT) is not None:
                    backend.delete_password(self._service, _ACCOUNT)
            except Exception:
                raise DesktopStoreError("Cannot remove desktop credentials.") from None
