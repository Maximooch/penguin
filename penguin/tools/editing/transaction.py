"""Stage complete file images and publish them with guarded, per-file rollback."""

from __future__ import annotations

import logging
import os
import secrets
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from penguin.system.atomic_storage import replace_file, store_lock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

__all__ = [
    "EditCommitError",
    "FileChange",
    "FileSnapshot",
    "StaleEditError",
    "commit_changes",
]

logger = logging.getLogger(__name__)


class StaleEditError(OSError):
    """The selected path or the file read during preflight has changed."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"File changed since it was read: {path}. Read it again.")


class EditCommitError(OSError):
    """An edit failed and any files that could not be restored are listed."""

    def __init__(
        self, cause: Exception, *, published: int, unrestored: tuple[Path, ...]
    ) -> None:
        message = str(cause)
        if unrestored:
            message += ". Could not safely roll back: " + ", ".join(
                map(str, unrestored)
            )
        super().__init__(message)
        self.stale = isinstance(cause, StaleEditError)
        self.rolled_back = bool(published and not unrestored)
        self.unrestored = unrestored


@dataclass(frozen=True, slots=True)
class _Version:
    device: int
    inode: int
    mtime_ns: int
    size: int
    mode: int

    @classmethod
    def of(cls, info: os.stat_result) -> _Version:
        # On Windows stat() invents execute bits for .exe/.bat/.cmd names,
        # whereas fstat() and the sibling staging file omit those bits.
        mode = info.st_mode & ~0o111 if os.name == "nt" else info.st_mode
        return cls(info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, mode)


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    """An immutable preimage. Missing files and empty files are distinct."""

    path: Path
    data: bytes | None = field(repr=False)
    version: _Version | None

    @classmethod
    def read(cls, path: Path) -> FileSnapshot:
        """Read a stable regular file without following a redirected target."""
        if path.resolve() != path:
            raise StaleEditError(path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return cls(path, None, None)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{path} is not a file")
        version = _Version.of(info)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as source:
            if _Version.of(os.fstat(source.fileno())) != version:
                raise StaleEditError(path)
            data = source.read()
            if _Version.of(os.fstat(source.fileno())) != version:
                raise StaleEditError(path)
        if len(data) != version.size or _Version.of(path.lstat()) != version:
            raise StaleEditError(path)
        return cls(path, data, version)

    def verify(self) -> None:
        """Compare metadata and all bytes, including same-size and same-time edits."""
        if self.data is None:
            # A create-only operation has no authority to read content that
            # appeared since preflight, even while checking for a conflict.
            if self.path.resolve() != self.path:
                raise StaleEditError(self.path)
            try:
                self.path.lstat()
            except FileNotFoundError:
                return
            raise StaleEditError(self.path)
        if self != FileSnapshot.read(self.path):
            raise StaleEditError(self.path)

    def text(self) -> str:
        """Decode with the universal newline handling used by the edit parser."""
        return (
            (self.data or b"").decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        )

    def encode(self, text: str) -> bytes:
        """Retain an existing file's dominant newline convention."""
        original = self.data or b""
        crlf = original.count(b"\r\n")
        if crlf and 2 * crlf >= original.count(b"\n"):
            text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        return text.encode("utf-8")


@dataclass(frozen=True, slots=True)
class FileChange:
    """A single planned replacement, creation, or deletion."""

    before: FileSnapshot
    data: bytes | None = field(repr=False)
    mode: int | None = None
    mtime_ns: int | None = None


@dataclass(frozen=True, slots=True)
class _Staged:
    before: FileSnapshot
    after: FileSnapshot
    temporary: Path | None

    def publish(self, validate: Callable[[Path], None] | None) -> None:
        target = self.before.path

        def check() -> None:
            if validate is not None:
                validate(target)
            if self.temporary is not None:
                # A sibling can be changed independently of the selected file.
                FileSnapshot(
                    self.temporary, self.after.data, self.after.version
                ).verify()
            self.before.verify()

        if self.temporary is None:
            check()
            target.unlink()
        elif self.before.data is None:
            # Never overwrite a file created after the final existence check.
            check()
            try:
                if os.name == "nt":
                    os.rename(self.temporary, target)
                else:
                    os.link(self.temporary, target)
            except FileExistsError as exc:
                raise StaleEditError(target) from exc
        else:
            replace_file(self.temporary, target, before_replace=check)

    def restore(self) -> None:
        # The exact postimage we installed is now the required preimage.
        version = self.before.version
        undo = FileChange(
            self.after,
            self.before.data,
            mode=version.mode if version else None,
            mtime_ns=version.mtime_ns if version else None,
        )
        with _stage(undo) as prior:
            prior.publish(None)


@contextmanager
def _stage(change: FileChange) -> Iterator[_Staged]:
    """Flush the complete replacement to a unique sibling before publication."""
    before, data = change.before, change.data
    target = before.path
    if target.resolve() != target:
        raise StaleEditError(target)
    if data is None:
        yield _Staged(before, FileSnapshot(target, None, None), None)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.parent / f".penguin-edit-{secrets.token_hex(12)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    mode = change.mode or (before.version.mode if before.version else None)
    descriptor = os.open(temporary, flags, 0o600 if mode else 0o666)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            if mode and hasattr(os, "fchmod"):
                os.fchmod(output.fileno(), mode & 0o777)
            os.fsync(output.fileno())
        if change.mtime_ns is not None:
            os.utime(temporary, ns=(change.mtime_ns, change.mtime_ns))
        version = _Version.of(temporary.stat())
        if version.size != len(data):
            raise OSError(f"Incomplete staged write for {target}")
        yield _Staged(before, FileSnapshot(target, data, version), temporary)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove edit staging file %s", temporary)


def commit_changes(
    changes: Sequence[FileChange],
    *,
    validate: Callable[[Path], None] | None = None,
) -> None:
    """Preflight and stage every file before the first atomic publication.

    Cooperating threads acquire the same locks in canonical order. Other
    editors need not cooperate, so check again before every replace, unlink
    and rollback. Each file is atomic. There is no cross-file filesystem CAS.
    """
    paths = {change.before.path for change in changes}
    if len(paths) != len(changes):
        raise ValueError("Each target must have one planned final image")
    published: list[_Staged] = []
    with ExitStack() as stack:
        for path in sorted(paths):
            stack.enter_context(store_lock(path))
        try:
            for change in changes:
                before = change.before
                if validate is not None:
                    validate(before.path)
                before.verify()
                if before.version and (
                    not before.version.mode & 0o222
                    or not os.access(before.path, os.W_OK)
                ):
                    raise PermissionError(f"Target is read-only: {before.path}")
            staged = [stack.enter_context(_stage(change)) for change in changes]
            for item in staged:
                item.publish(validate)
                published.append(item)
        except BaseException as exc:
            unrestored = []
            for item in reversed(published):
                try:
                    item.restore()
                except (OSError, ValueError, RuntimeError):
                    unrestored.append(item.before.path)
                    logger.exception("Failed to restore %s", item.before.path)
            if not isinstance(exc, (OSError, ValueError, RuntimeError)):
                raise
            raise EditCommitError(
                exc, published=len(published), unrestored=tuple(unrestored)
            ) from exc
