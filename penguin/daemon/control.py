"""Local-only daemon commands with instance-checked readiness and shutdown."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import time
from collections import deque
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.daemon.gateway import HEALTH_PATH, INSTANCE_HEADER
from penguin.daemon.state import (
    Gateway,
    GatewayBusy,
    Layout,
    gateway_owner,
    normalize_host,
    validate_port,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

__all__ = ["daemon_command", "log_lines", "probe", "start", "status", "stop"]

_MAX_HEALTH_BYTES = 512 * 1024


def daemon_command(workspace: Path, *args: str) -> list[str]:
    """Use the installed interpreter, excluding the workspace from sys.path."""
    return [
        sys.executable,
        "-I",
        "-m",
        "penguin.daemon",
        *args,
        "--workspace",
        str(workspace),
    ]


def probe(owner: Gateway, *, timeout: float = 1.0) -> tuple[str, bool]:
    """Check only the loopback process whose identity matches this lease."""
    connection = http.client.HTTPConnection(
        normalize_host(owner.host), validate_port(owner.port), timeout=timeout
    )
    try:
        connection.request("GET", HEALTH_PATH, headers={"Connection": "close"})
        response = connection.getresponse()
        if response.getheader(INSTANCE_HEADER) != owner.instance_id:
            return "wrong_instance", False
        raw = response.read(_MAX_HEALTH_BYTES + 1)
        if len(raw) > _MAX_HEALTH_BYTES:
            return "invalid_health", False
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("service") != "penguin":
            return "invalid_health", False
        phase = payload.get("status")
        if phase in ("starting", "failed", "stopped"):
            return phase, False
        if (
            response.status == 200
            and payload.get("ready") is True
            and phase in ("healthy", "degraded", "at_capacity")
        ):
            return phase, True
        return "unready", False
    except (OSError, ValueError, http.client.HTTPException):
        return "unreachable", False
    finally:
        connection.close()


def status(layout: Layout) -> dict[str, Any]:
    """Report stale records as stopped and unrelated HTTP listeners as unready."""
    result = {
        "workspace": str(layout.workspace),
        "log": str(layout.log),
        "status": "stopped",
        "ready": False,
    }
    try:
        owner = gateway_owner(layout)
    except GatewayBusy:
        result["status"] = "initializing"
        return result
    if owner is not None:
        result.update(owner.public_status())
        result["status"], result["ready"] = probe(owner)
    return result


def _launch(layout: Layout, host: str, port: int, instance_id: str) -> subprocess.Popen:
    options: dict[str, Any]
    if os.name == "nt":
        options = {
            "creationflags": subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NEW_PROCESS_GROUP
        }
    else:
        options = {"start_new_session": True}
    return subprocess.Popen(
        daemon_command(
            layout.workspace,
            "daemon",
            "run",
            "--host",
            host,
            "--port",
            str(port),
            *layout.project_args,
        ),
        env={
            **os.environ,
            "PENGUIN_DAEMON_HOME": str(layout.directory.parent),
            "PENGUIN_DAEMON_LAUNCH_ID": instance_id,
        },
        cwd=layout.workspace,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **options,
    )


def start(layout: Layout, host: str, port: int, *, timeout: float) -> dict[str, Any]:
    """Detach once and wait for this launch to own a ready, matching endpoint."""
    host, port = normalize_host(host), validate_port(port)
    layout.prepare()
    owner = gateway_owner(layout)
    if owner is not None:
        if (owner.host, owner.port) != (host, port):
            raise GatewayBusy("This workspace already runs at a different address")
        if (owner.project or owner.workspace) != str(layout.project_root):
            raise GatewayBusy("This workspace already runs a different project")
        return status(layout)
    layout.workspace.mkdir(parents=True, exist_ok=True)
    if not layout.project_root.is_dir():
        raise ValueError("The daemon project must be an existing directory")
    instance_id = uuid4().hex
    process = _launch(layout, host, port, instance_id)
    deadline = time.monotonic() + timeout
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            if process.poll() is not None:
                raise RuntimeError(
                    f"Daemon exited during startup ({process.returncode}). "
                    f"See {layout.log}"
                )
            try:
                owner = gateway_owner(layout)
            except GatewayBusy:
                owner = None
            if owner is not None and owner.instance_id == instance_id:
                health, ready = probe(owner, timeout=min(remaining, 1.0))
                if ready:
                    return {
                        **owner.public_status(),
                        "status": health,
                        "ready": True,
                        "log": str(layout.log),
                    }
                if health == "failed":
                    raise RuntimeError(f"Daemon startup failed. See {layout.log}")
            time.sleep(min(0.1, remaining))
        raise TimeoutError(f"Timed out waiting for daemon readiness. See {layout.log}")
    except (KeyboardInterrupt, TimeoutError):
        # The child may still be importing modules and yet to publish a PID.
        # Do not terminate a PID from disk or stop a concurrent winning launch.
        if process.poll() is None and (
            owner is None or owner.instance_id == instance_id
        ):
            layout.request_stop(instance_id)
        raise


def stop(layout: Layout, *, timeout: float) -> bool:
    """Request graceful shutdown once. Stop waiting if a successor takes over."""
    owner = gateway_owner(layout)
    if owner is None:
        return False
    layout.request_stop(owner.instance_id)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            active = gateway_owner(layout)
        except GatewayBusy:
            time.sleep(0.05)
            continue
        if active is None or active.instance_id != owner.instance_id:
            return True
        time.sleep(0.1)
    raise TimeoutError(f"Daemon has not finished shutting down. See {layout.log}")


def log_lines(layout: Layout, *, count: int, follow: bool) -> Iterator[str]:
    """Read the tail, reopening for each poll so Windows can rotate the log."""
    first = True
    identity = None
    position = 0
    while True:
        layout.prepare()
        try:
            with layout.log.open("rb") as handle:
                info = os.fstat(handle.fileno())
                current = (info.st_dev, info.st_ino)
                if identity != current or position > info.st_size:
                    position = 0
                identity = current
                if first:
                    rows = deque(handle, maxlen=count)
                else:
                    handle.seek(position)
                    rows = list(handle)
                position = handle.tell()
            first = False
            for line in rows:
                yield line.decode("utf-8", errors="replace")
        except FileNotFoundError:
            first = False
        if not follow:
            return
        time.sleep(0.25)
