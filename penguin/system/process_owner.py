"""Positive local process identity for durable runtime records."""

from __future__ import annotations

import os
import socket
import sys
from typing import Any

__all__ = ["local_process_owner", "owner_has_exited"]


def _scope() -> str | None:
    host = socket.gethostname()
    if sys.platform.startswith("linux"):
        try:
            return f"{host}/{os.readlink('/proc/self/ns/pid')}"
        except OSError:
            return None
    return host


def local_process_owner() -> dict[str, Any]:
    """Capture server-owned identity. Never accept claim metadata from the caller."""
    return {"scope": _scope(), "pid": os.getpid()}


def owner_has_exited(owner: Any) -> bool:
    """Only settle an absent local PID. Inaccessible or reused PIDs are ambiguous."""
    if (
        not isinstance(owner, dict)
        or not owner.get("scope")
        or owner["scope"] != _scope()
    ):
        return False
    pid = owner.get("pid")
    if type(pid) is not int or not 0 < pid <= 2**31 - 1 or pid == os.getpid():
        return False
    if os.name == "nt":
        import psutil

        try:
            return not psutil.pid_exists(pid)
        except (psutil.Error, OSError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False
