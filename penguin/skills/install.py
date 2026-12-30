"""Local-only publication and reversible removal of reviewed static skills."""

from __future__ import annotations

import io
import os
import tempfile
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from penguin.auth_storage import auth_directory, check_auth_file
from penguin.skills.bundle import (
    Bundle,
    BundleError,
    archive_bundle,
    directory_bundle,
    local_bundle,
    safe_name,
    validate_bundle,
)
from penguin.skills.paths import STAGING_NAME
from penguin.system.atomic_storage import interprocess_lock, store_lock

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["install", "remove"]


@contextmanager
def _storage(*, create: bool) -> Iterator[tuple[Path, Path]]:
    home = Path.home() / ".penguin"
    if home.drive.startswith("\\\\"):
        raise BundleError("The skill store must be local")
    root, staging = home / "skills", home / STAGING_NAME
    auth_directory(root, create=create)
    auth_directory(staging, create=True)
    lock = staging / "install.lock"
    with store_lock(staging):
        if os.path.lexists(lock):
            check_auth_file(lock.lstat())
        with interprocess_lock(lock):
            auth_directory(root, create=False)
            auth_directory(staging, create=False)
            yield root, staging


def _write(path: Path, data: bytes) -> None:
    """Publish only ordinary private files without executable bits."""
    auth_directory(path.parent, create=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        check_auth_file(os.fstat(stream.fileno()))
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def install(bundle: Bundle) -> Path:
    """Atomically publish the reviewed bytes. Never replace an existing skill."""
    validate_bundle(bundle)
    with _storage(create=True) as (root, staging):
        target = root / bundle.name
        if os.path.lexists(target):
            raise BundleError("Skill already exists. Remove it explicitly first.")
        with tempfile.TemporaryDirectory(dir=staging) as folder:
            ready = Path(folder) / bundle.name
            for filename, content in bundle.files:
                _write(ready / filename, content)
            if directory_bundle(ready, exact=True).files != bundle.files:
                raise BundleError("Staged skill failed verification")
            auth_directory(root, create=False)
            if os.path.lexists(target):
                raise BundleError("Another skill now occupies this name")
            ready.rename(target)
    return target


def _backup(root: Path, bundle: Bundle) -> Path:
    """Store only a ZIP outside the discovery tree, verified before retirement."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename, content in bundle.files:
            archive.writestr(filename, content)
    contents = data.getvalue()
    if archive_bundle(contents).files != bundle.files:
        raise BundleError("Backup failed verification")
    directory = root.parent / "removed-skills"
    target = directory / f"{bundle.name}-{uuid.uuid4().hex}.zip"
    _write(target, contents)
    if local_bundle(target).files != bundle.files:
        raise BundleError("Written backup failed verification")
    return target


def _retire(directory: Path, bundle: Bundle) -> None:
    """Unlink only archived files. A new file is never recursively discarded."""
    parents = {directory}
    for name, _ in bundle.files:
        path = directory / name
        auth_directory(path.parent, create=False)
        path.unlink()
        parent = path.parent
        while parent != directory:
            parents.add(parent)
            parent = parent.parent
    for folder in sorted(parents, key=lambda item: len(item.parts), reverse=True):
        folder.rmdir()


def remove(name: str) -> Path:
    """Archive and retire a single ordinary, unmodified user skill by name."""
    safe_name(name)
    with _storage(create=False) as (root, staging):
        current = root / name
        auth_directory(current, create=False)
        bundle = directory_bundle(current, exact=True)
        if bundle.name != name:
            raise BundleError("Skill manifest and directory names differ")
        backup = _backup(root, bundle)
        retired = staging / uuid.uuid4().hex
        current.rename(retired)
        try:
            if directory_bundle(retired, exact=True).files != bundle.files:
                raise BundleError("Skill changed during removal")
        except (OSError, ValueError):
            if not os.path.lexists(current):
                retired.rename(current)
            raise
        try:
            _retire(retired, bundle)
        except OSError as exc:
            raise BundleError(
                f"Skill removed. Check remaining files in {retired}. "
                f"Backup at {backup}."
            ) from exc
        return backup
