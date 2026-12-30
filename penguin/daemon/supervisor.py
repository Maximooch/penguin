"""Hold the daemon lock across graceful worker replacements."""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import os
import secrets
import signal
import socket
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from filelock import FileLock, Timeout

from penguin.daemon.control import DaemonError, Instance, directory

if TYPE_CHECKING:
    from multiprocessing.synchronize import Event

__all__ = ["serve"]

logger = logging.getLogger(__name__)


def _worker(sock: socket.socket, ready: Event, stop: Event, reload: Event) -> None:
    """Build the existing FastAPI application in a fresh interpreter."""
    import httpx
    import uvicorn

    from penguin.local_auth import write_local_auth_token
    from penguin.web.app import create_app
    from penguin.web.middleware.auth import get_startup_auth_token

    app = create_app(gateway=True)
    host, port = sock.getsockname()
    token = get_startup_auth_token(app.state.auth_config)
    if token:
        write_local_auth_token(token, host=host, port=port)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            workers=1,
            access_log=False,
            proxy_headers=False,
            timeout_graceful_shutdown=10,
        )
    )

    async def supervise() -> None:
        """Report actual listener readiness and honour shutdown or config edits."""
        parent = multiprocessing.parent_process()
        while not server.should_exit:
            if stop.is_set() or (parent is not None and not parent.is_alive()):
                server.should_exit = True
                return
            if server.started:
                if not ready.is_set():
                    try:
                        async with httpx.AsyncClient(
                            trust_env=False, timeout=5
                        ) as probe:
                            response = await probe.get(
                                f"http://{host}:{port}/api/v1/health"
                            )
                            response.raise_for_status()
                    except httpx.HTTPError:
                        logger.exception("Gateway failed its startup probe")
                        server.should_exit = True
                        return
                    ready.set()
                if app.state.gateway.can_reload():
                    logger.info("Reloading Penguin after configuration change")
                    reload.set()
                    server.should_exit = True
                    return
            await asyncio.sleep(0.2)

    async def run() -> None:
        """Keep the server and control task in the same event loop."""
        async with asyncio.TaskGroup() as group:
            task = group.create_task(supervise())
            try:
                await server.serve(sockets=[sock])
            finally:
                task.cancel()
        if not server.started:
            raise SystemExit(3)

    asyncio.run(run())


def _bind(port: int) -> socket.socket:
    """Reserve loopback before publishing any authentication credentials."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
        return sock
    except BaseException:
        sock.close()
        raise


def _supervise(sock: socket.socket, info: Instance) -> None:
    """Start one worker at a time and drain it before a reload or shutdown."""
    context = multiprocessing.get_context("spawn")
    shutdown = False

    def request_stop(*_: object) -> None:
        nonlocal shutdown
        shutdown = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    while not shutdown and not info.stop_file.exists():
        ready, stop, reload = context.Event(), context.Event(), context.Event()
        # A Windows socket can only be associated with a single IO completion
        # port. Each new ProactorEventLoop needs a newly bound listener.
        if os.name == "nt" and info.generation:
            sock = _bind(info.port)
        child = context.Process(target=_worker, args=(sock, ready, stop, reload))
        try:
            child.start()
        finally:
            if os.name == "nt":
                sock.close()
        info.generation += 1
        try:
            while child.is_alive():
                if shutdown or info.stop_file.exists():
                    shutdown = True
                    info.state = "stopping"
                    info.publish()
                    break
                if reload.is_set() and info.state == "running":
                    info.state = "reloading"
                    info.publish()
                elif ready.is_set() and not reload.is_set() and info.state != "running":
                    info.state = "running"
                    info.publish()
                    logger.info(
                        "Penguin ready on %s (generation %d)", info.url, info.generation
                    )
                child.join(timeout=0.1)
        finally:
            stop.set()
            child.join(timeout=20)
            if child.is_alive():
                logger.warning("Worker failed to drain, terminating owned child")
                child.terminate()
                child.join(timeout=3)
            if child.is_alive():
                child.kill()
                child.join()
            exit_code = child.exitcode
            child.close()
        if shutdown or info.stop_file.exists():
            return
        if exit_code or not reload.is_set():
            raise DaemonError(f"Gateway worker stopped unexpectedly (exit {exit_code})")


def serve(port: int, identifier: str | None = None) -> None:
    """Run a foreground supervisor for the background CLI or a user service.

    Args:
        port: Loopback listener port. Zero selects an ephemeral test port.
        identifier: Optional launch nonce from the waiting CLI.

    Raises:
        DaemonError: Another daemon holds the lock or a worker failed.
        OSError: Binding the loopback socket or writing state failed.
    """
    root = directory()
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    # A status reader may be checking a stale record left by a crashed worker.
    # Wait briefly for that probe, but never run two supervisors together.
    lock = FileLock(root / "daemon.lock", timeout=0.5)
    try:
        lock.acquire()
    except Timeout as exc:
        raise DaemonError("Another Penguin daemon owns this state directory.") from exc
    try:
        # Authentication is mandatory here, including when a development
        # penguin-web process has explicitly opted out. Keep cookies on reload.
        os.environ["PENGUIN_AUTH_ENABLED"] = "true"
        os.environ.setdefault("PENGUIN_AUTH_STARTUP_TOKEN", secrets.token_urlsafe(24))
        os.environ.setdefault("PENGUIN_SESSION_SECRET", secrets.token_urlsafe(32))
        os.environ.setdefault("PENGUIN_NO_SETUP", "1")
        with _bind(port) as sock:
            info = Instance(
                pid=os.getpid(),
                port=sock.getsockname()[1],
                instance=identifier or uuid4().hex,
                project=str(Path.cwd()),
            )
            (root / "daemon.pid").write_text(str(info.pid), encoding="ascii")
            info.publish()
            try:
                _supervise(sock, info)
            finally:
                info.stop_file.unlink(missing_ok=True)
    finally:
        (root / "daemon.json").unlink(missing_ok=True)
        (root / "daemon.pid").unlink(missing_ok=True)
        lock.release()
