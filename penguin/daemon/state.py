"""One operating-system lock and one instance-specific control file per workspace."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import math
import os
import stat
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = [
    "DEFAULT_PORT",
    "Gateway",
    "GatewayBusy",
    "Layout",
    "claim",
    "exclusive",
    "gateway_owner",
    "indirect",
    "normalize_host",
    "resolve_workspace",
    "validate_port",
    "workspace_environment",
]

DEFAULT_PORT = 18789
logger = logging.getLogger(__name__)


def indirect(path: Path) -> bool:
    """Check links without importing the runtime or reading workspace config."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (
        stat.S_ISLNK(info.st_mode)
        or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)
        or bool(
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
    )


def _valid_instance(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and value.isascii()
        and value.isalnum()
    )


class GatewayBusy(RuntimeError):
    """Another process holds the requested workspace lease."""


def normalize_host(host: str) -> str:
    """Bind only to loopback literals. Never resolve a user-supplied hostname."""
    if host.lower() == "localhost":
        return "127.0.0.1"
    if host not in {"127.0.0.1", "::1"}:
        raise ValueError("The Penguin daemon accepts only loopback addresses")
    return host


def validate_port(port: int) -> int:
    """Return an explicit, reusable TCP port."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Daemon port must be between 1 and 65535")
    return port


def resolve_workspace(value: str | None) -> Path:
    """Resolve an explicit workspace before importing components that cache it."""
    configured = value or os.environ.get("PENGUIN_WORKSPACE")
    if configured:
        return Path(configured).expanduser().resolve()
    from penguin.config import get_workspace_root

    return get_workspace_root().resolve()


@dataclass(frozen=True)
class Layout:
    """Keep control records outside directories writable by workspace tools."""

    workspace: Path
    directory: Path
    project: Path | None = None

    @classmethod
    def for_workspace(cls, workspace: Path, *, project: Path | None = None) -> Layout:
        """Key ownership only by workspace, even when tools use a separate root."""
        root = os.environ.get("PENGUIN_DAEMON_HOME") or os.environ.get(
            "PENGUIN_DAEMON_DIR"
        )
        base = Path(root).expanduser() if root else Path.home() / ".penguin" / "runtime"
        workspace = workspace.resolve()
        key = hashlib.sha256(os.fsencode(os.path.normcase(workspace))).hexdigest()[:24]
        return cls(
            workspace, base.resolve() / key, project.resolve() if project else None
        )

    @property
    def project_root(self) -> Path:
        """Return the trusted working directory selected at launch."""
        return self.project or self.workspace

    @property
    def project_args(self) -> list[str]:
        """Preserve an explicit project across detached and service launches."""
        return (
            ["--project", str(self.project_root)]
            if self.project_root != self.workspace
            else []
        )

    @property
    def lock(self) -> Path:
        return self.directory / "gateway.lock"

    @property
    def pid(self) -> Path:
        return self.directory / "gateway.pid"

    @property
    def log(self) -> Path:
        return self.directory / "gateway.log"

    @property
    def stop(self) -> Path:
        return self.directory / "gateway.stop"

    def prepare(self) -> None:
        """Create a private state directory and reject unsafe existing artifacts."""
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if indirect(self.directory) or not self.directory.is_dir():
            raise OSError("Invalid daemon state directory")
        if os.name != "nt":
            info = self.directory.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise OSError("Daemon state directory must be private to its owner")
        for path in (self.lock, self.pid, self.log, self.stop):
            if indirect(path) or (path.exists() and not path.is_file()):
                raise OSError("Unsafe daemon state file")

    def request_stop(self, instance_id: str) -> None:
        """A PID alone is never sufficient authority to terminate a process."""
        from penguin.system.atomic_storage import atomic_write_text

        self.prepare()
        atomic_write_text(self.stop, instance_id)

    def stop_requested(self, instance_id: str) -> bool:
        try:
            with self.stop.open("rb") as handle:
                return handle.read(33) == instance_id.encode("ascii")
        except FileNotFoundError:
            return False


@contextmanager
def workspace_environment(layout: Layout, **settings: str) -> Iterator[None]:
    """Pin roots before importing the runtime and restore the caller's settings."""
    settings.update(
        PENGUIN_WORKSPACE=str(layout.workspace),
        PENGUIN_CWD=str(layout.project_root),
        PENGUIN_PROJECT_ROOT=str(layout.project_root),
    )
    previous = {key: os.environ.get(key) for key in settings}
    os.environ.update(settings)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@dataclass(frozen=True)
class Gateway:
    """Durable identity for the process that actually holds the workspace lock."""

    pid: int
    instance_id: str
    workspace: str
    host: str
    port: int
    started_at: float
    generation: int = 1
    project: str | None = None

    @property
    def url(self) -> str:
        """Return a URL suitable for both IPv4 and bracketed IPv6 hosts."""
        host = normalize_host(self.host)
        return f"http://{'[::1]' if host == '::1' else host}:{validate_port(self.port)}"

    def publish(self, layout: Layout) -> None:
        """Atomically publish the current worker while holding the workspace lock."""
        from penguin.system.atomic_storage import atomic_write_text

        atomic_write_text(layout.pid, json.dumps(asdict(self)))

    def public_status(self) -> dict[str, Any]:
        """Return status fields suitable for CLI output."""
        return {
            "pid": self.pid,
            "workspace": self.workspace,
            "host": self.host,
            "port": self.port,
            "project": self.project or self.workspace,
            "url": self.url,
            "generation": self.generation,
            "uptime_seconds": max(0, int(time.time() - self.started_at)),
        }


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    """Claim a non-blocking lock released by the OS on any process exit."""
    if indirect(path):
        raise OSError("Unsafe daemon lock")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise GatewayBusy("Workspace is already in use") from exc
            raise
        yield


def gateway_owner(layout: Layout) -> Gateway | None:
    """Check the lock before consulting a PID record left by a possible crash."""
    if not layout.lock.exists():
        return None
    layout.prepare()
    try:
        with exclusive(layout.lock):
            return None
    except GatewayBusy:
        pass
    try:
        with layout.pid.open("rb") as handle:
            record = Gateway(**json.loads(handle.read(64 * 1024)))
        if (
            record.workspace != str(layout.workspace)
            or type(record.pid) is not int
            or record.pid <= 0
            or type(record.generation) is not int
            or record.generation < 1
            or (record.project is not None and not isinstance(record.project, str))
            or not _valid_instance(record.instance_id)
            or not isinstance(record.started_at, (int, float))
            or not math.isfinite(record.started_at)
            or record.started_at <= 0
            or not isinstance(record.host, str)
            or normalize_host(record.host) != record.host
        ):
            raise ValueError("Mismatched daemon owner")
        validate_port(record.port)
        return record
    except (FileNotFoundError, ValueError, TypeError, OverflowError) as exc:
        raise GatewayBusy(
            "Daemon is initializing or has an invalid PID record"
        ) from exc


@contextmanager
def claim(layout: Layout, host: str, port: int) -> Iterator[Gateway]:
    """Publish ownership only while holding the workspace lock."""
    layout.prepare()
    instance = os.environ.pop("PENGUIN_DAEMON_LAUNCH_ID", "") or uuid4().hex
    if not _valid_instance(instance):
        raise ValueError("Invalid daemon launch identity")
    owner = Gateway(
        pid=os.getpid(),
        instance_id=instance,
        workspace=str(layout.workspace),
        host=normalize_host(host),
        port=validate_port(port),
        started_at=time.time(),
        project=str(layout.project_root),
    )
    with exclusive(layout.lock):
        owner.publish(layout)
        try:
            yield owner
        finally:
            try:
                layout.pid.unlink(missing_ok=True)
                if layout.stop_requested(owner.instance_id):
                    layout.stop.unlink(missing_ok=True)
            except OSError:
                # The lock is authoritative, including when a Windows reader
                # briefly prevents cleanup. A future boot ignores stale records.
                logger.warning("Could not remove stale daemon records", exc_info=True)
