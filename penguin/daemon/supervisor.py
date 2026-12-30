"""Keep one workspace owner across generation-by-generation worker reloads."""

from __future__ import annotations

import logging
import multiprocessing
import os
import signal
import socket
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from multiprocessing.synchronize import Event

    from penguin.daemon.state import Gateway, Layout

__all__ = ["supervise"]

logger = logging.getLogger(__name__)


def _worker(
    layout: Layout,
    owner: Gateway,
    listener: socket.socket,
    shutdown: Event,
    reload_requested: Event,
) -> None:
    """Run exactly one web lifespan, exiting before the next generation starts."""
    from penguin.daemon.gateway import GatewayController
    from penguin.web.server import start_server

    controller = GatewayController(layout, owner, shutdown=shutdown)
    start_server(
        owner.host,
        owner.port,
        configure_gateway=controller.configure,
        listener=listener,
    )
    if controller.failed:
        raise SystemExit(1)
    if controller.reload_requested:
        reload_requested.set()


def _bind(host: str, port: int) -> socket.socket:
    """Keep the loopback port reserved before publishing any credentials."""
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        return sock
    except BaseException:
        sock.close()
        raise


def _drain(child: multiprocessing.Process, shutdown: Event) -> None:
    """Escalate a stuck shutdown only through the child handle we own."""
    if child.is_alive():
        shutdown.set()
        child.join(timeout=30)
    if child.is_alive():
        logger.warning("Worker failed to drain, terminating owned child")
        child.terminate()
        child.join(timeout=3)
    if child.is_alive():
        child.kill()
        child.join()


def supervise(layout: Layout, owner: Gateway) -> int:
    """Replace a worker only on a clean config reload. Leave crashes to the OS."""
    context = multiprocessing.get_context("spawn")
    stopping = False

    def request_stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    def should_stop() -> bool:
        return stopping or layout.stop_requested(owner.instance_id)

    previous = {
        sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    listener = None
    try:
        while not should_stop():
            if listener is None:
                listener = _bind(owner.host, owner.port)
            shutdown, reload_requested = context.Event(), context.Event()
            child = context.Process(
                target=_worker,
                args=(layout, owner, listener, shutdown, reload_requested),
            )
            child.start()
            try:
                # On Windows the next ProactorEventLoop needs its own socket.
                if os.name == "nt":
                    listener.close()
                    listener = None
                while child.is_alive() and not should_stop():
                    child.join(timeout=0.1)
            finally:
                _drain(child, shutdown)
                exit_code = child.exitcode
                child.close()
            if should_stop():
                return 0
            if exit_code or not reload_requested.is_set():
                raise RuntimeError(
                    f"Gateway worker stopped unexpectedly (exit {exit_code})"
                )
            owner = replace(owner, generation=owner.generation + 1)
            owner.publish(layout)
        return 0
    finally:
        if listener is not None:
            listener.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
