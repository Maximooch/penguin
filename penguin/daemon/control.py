"""Local control plane. Only the lifetime lock holder owns the PID record."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from filelock import FileLock, Timeout
from pydantic import BaseModel, Field, ValidationError

from penguin.utils.errors import PenguinError

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["DaemonError", "Instance", "current", "directory", "logs", "start", "stop"]


class DaemonError(PenguinError):
    """The local gateway could not complete a management request."""


def directory() -> Path:
    """Return the operator's private state directory, outside the project."""
    path = Path(os.getenv("PENGUIN_DAEMON_DIR") or Path.home() / ".penguin" / "daemon")
    return path.expanduser().resolve()


class Instance(BaseModel):
    """Control record for a single supervisor generation."""

    pid: int = Field(gt=0)
    port: int = Field(ge=1, le=65535)
    instance: str = Field(pattern=r"^[0-9a-f]{32}$")
    project: str
    state: Literal["starting", "running", "reloading", "stopping"] = "starting"
    generation: int = 0

    @property
    def url(self) -> str:
        """Return the local URL without reading a host from disk."""
        return f"http://127.0.0.1:{self.port}"

    @property
    def stop_file(self) -> Path:
        """Name the request for this generation only, avoiding PID reuse."""
        return directory() / f"stop-{self.instance}"

    def publish(self) -> None:
        """Atomically publish state while holding the daemon lock."""
        from penguin.system.atomic_storage import atomic_write_text

        atomic_write_text(directory() / "daemon.json", self.model_dump_json())


def current() -> Instance | None:
    """Return the lock owner's record, ignoring stale PID and metadata files."""
    root = directory()
    # During startup the parent polls before the supervisor publishes. Let
    # the supervisor acquire its lifetime lock without competing readers.
    record = root / "daemon.json"
    if not record.is_file():
        return None
    try:
        with FileLock(root / "daemon.lock", timeout=0):
            return None
    except Timeout:
        try:
            return Instance.model_validate_json(record.read_bytes())
        except (FileNotFoundError, ValidationError):
            return None


def start(port: int, *, timeout: float = 60) -> Instance:
    """Detach a supervisor and wait for actual ASGI readiness.

    Args:
        port: Loopback TCP port.
        timeout: Maximum number of seconds to wait.

    Raises:
        DaemonError: An instance already owns the lock, or startup failed.
    """
    if current():
        raise DaemonError("Penguin is already running. Use 'penguin daemon status'.")
    root = directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    identifier = uuid4().hex
    command = [
        sys.executable,
        "-P",
        "-u",
        "-m",
        "penguin.daemon",
        str(port),
        identifier,
    ]
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    log = root / "daemon.log"
    with log.open("ab") as output:
        process = subprocess.Popen(
            command,
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
            creationflags=flags,
        )
    deadline = time.monotonic() + timeout
    while process.poll() is None and time.monotonic() < deadline:
        info = current()
        if info and info.instance == identifier and info.state == "running":
            return info
        time.sleep(0.1)
    if process.poll() is None:
        (root / f"stop-{identifier}").touch()
        raise DaemonError(f"Timed out waiting for Penguin. Check {log}")
    raise DaemonError(f"Penguin exited during startup. Check {log}")


def stop(*, timeout: float = 30) -> bool:
    """Ask the current owner to drain and release the lock. Never signal a PID."""
    info = current()
    if info is None:
        return False
    info.stop_file.touch()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        active = current()
        if active is None or active.instance != info.instance:
            return True
        time.sleep(0.1)
    raise DaemonError("Penguin is still draining. Check 'penguin daemon logs'.")


def logs(lines: int, *, follow: bool = False) -> Iterator[str]:
    """Yield recent log lines and optionally follow the active supervisor."""
    log = directory() / "daemon.log"
    if not log.is_file():
        return
    with log.open(encoding="utf-8", errors="replace") as source:
        yield from deque(source, maxlen=lines)
        while follow:
            line = source.readline()
            if line:
                yield line
            elif not current():
                return
            else:
                time.sleep(0.25)
