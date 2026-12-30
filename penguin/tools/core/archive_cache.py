"""Private, authenticated publication of the optional local archive sidecar."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from penguin.auth_storage import auth_directory, check_auth_file
from penguin.system.atomic_storage import interprocess_lock, replace_file, store_lock
from penguin.tools.core.file_reads import open_no_follow, pin_source_directory

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["MAX_INDEX_BYTES", "ArchiveCache"]

MAX_INDEX_BYTES = 64 * 1024 * 1024
_TAG_BYTES = 32
_DOMAIN = b"penguin-archive-v1\0"


def _check_if_present(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    check_auth_file(info)
    return True


def _read_private(path: Path, maximum: int) -> bytes:
    """Validate the opened object and bound reads even under concurrent writes."""
    with open_no_follow(path) as fd:
        info = os.fstat(fd)
        check_auth_file(info)
        if not 0 < info.st_size <= maximum:
            raise ValueError("Invalid archive cache size")
        data = bytearray()
        while len(data) <= info.st_size:
            block = os.read(fd, info.st_size + 1 - len(data))
            if not block:
                break
            data.extend(block)
    if len(data) != info.st_size:
        raise ValueError("Archive cache changed during read")
    return bytes(data)


def _publish(path: Path, content: bytes) -> None:
    """Write a private sibling and replace only a checked destination."""
    stage = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=path.parent, prefix=".archive-", delete=False
        ) as output:
            stage = Path(output.name)
            check_auth_file(os.fstat(output.fileno()))
            output.write(content)
            output.flush()
            os.fsync(output.fileno())

        def validate() -> None:
            auth_directory(path.parent, create=False)
            _check_if_present(path)

        replace_file(stage, path, before_replace=validate)
    finally:
        if stage:
            stage.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class ArchiveCache:
    """One workspace index, separate from the writable project and transcripts."""

    database: Path

    @classmethod
    def for_root(cls, root: Path) -> ArchiveCache:
        """Compute the cache location without creating anything on search."""
        identity = hashlib.sha256(os.fsencode(os.path.normcase(str(root)))).hexdigest()
        directory = Path.home() / ".config" / "penguin" / "archive-index"
        return cls(directory / f"{identity}.sqlite3")

    @property
    def key(self) -> Path:
        return self.database.with_suffix(".key")

    @property
    def signature(self) -> Path:
        return self.database.with_suffix(".mac")

    def _tag(self, key: bytes, content: bytes) -> bytes:
        if len(key) != _TAG_BYTES:
            raise ValueError("Invalid archive cache key")
        tag = hmac.new(key, _DOMAIN + self.database.name.encode("ascii"), "sha256")
        tag.update(content)
        return tag.digest()

    def load(self) -> bytes:
        """Verify the exact immutable snapshot passed to SQLite in memory."""
        auth_directory(self.database.parent, create=False)
        key = _read_private(self.key, _TAG_BYTES)
        expected = _read_private(self.signature, _TAG_BYTES)
        content = _read_private(self.database, MAX_INDEX_BYTES)
        if not hmac.compare_digest(self._tag(key, content), expected):
            raise ValueError("Archive cache authentication failed")
        return content

    @contextmanager
    def _write_scope(self, *, create: bool) -> Iterator[None]:
        directory = self.database.parent
        auth_directory(directory, create=create)
        guard = self.database.with_suffix(".lock")
        with store_lock(directory), pin_source_directory(directory):
            _check_if_present(guard)
            with interprocess_lock(guard):
                for path in (self.key, self.signature, self.database):
                    _check_if_present(path)
                yield

    def publish(self, content: bytes) -> None:
        """Only an explicit refresh creates cache files or signing material."""
        if not content or len(content) > MAX_INDEX_BYTES:
            raise ValueError("Archive index exceeds its size budget")
        with self._write_scope(create=True):
            if not _check_if_present(self.key):
                _publish(self.key, secrets.token_bytes(_TAG_BYTES))
            tag = self._tag(_read_private(self.key, _TAG_BYTES), content)
            _publish(self.database, content)
            # Concurrent readers or interrupted writes always fall back to JSON
            # until the matching signature has also been published.
            _publish(self.signature, tag)

    def clear(self) -> bool:
        """Forget this derived index without deleting any archived sessions."""
        try:
            auth_directory(self.database.parent, create=False)
        except FileNotFoundError:
            return False
        with self._write_scope(create=False):
            removed = False
            for path in (self.signature, self.database, self.key):
                if _check_if_present(path):
                    path.unlink()
                    removed = True
            return removed
