"""A real, temporary loopback-only Uvicorn listener for transport contracts."""

from __future__ import annotations

import asyncio
import socket
from contextlib import asynccontextmanager, contextmanager
from inspect import signature
from typing import TYPE_CHECKING, Any

import uvicorn
import websockets

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from fastapi import FastAPI

__all__ = ["loopback", "open_socket"]


class _Listener(uvicorn.Server):
    """Keep process signal handlers untouched across supported Uvicorn releases."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

    def install_signal_handlers(self) -> None:
        return


@asynccontextmanager
async def loopback(app: FastAPI) -> AsyncIterator[str]:
    """Hold the OS-selected port until the app shuts down, without a rebind race."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        assert port != 9000 and not 5000 <= port <= 5999
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_config=None,
            proxy_headers=False,
            access_log=False,
            lifespan="off",
        )
        server = _Listener(config)
        job = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if job.done():
                        job.result()
                        raise AssertionError(
                            "Listener stopped before accepting requests"
                        )
                    await asyncio.sleep(0.01)
            yield f"{host}:{port}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(job, 5)


def open_socket(
    address: str,
    path: str,
    headers: dict[str, str],
    *,
    subprotocols: list[str] | None = None,
) -> Any:
    """Use a direct local connection for both supported websockets APIs."""
    parameters = signature(websockets.connect).parameters
    parameter = (
        "additional_headers" if "additional_headers" in parameters else "extra_headers"
    )
    options: dict[str, Any] = {parameter: headers}
    if subprotocols is not None:
        options["subprotocols"] = subprotocols
    if "proxy" in parameters:
        options["proxy"] = None
    return websockets.connect(
        f"ws://{address}{path}", open_timeout=5, close_timeout=2, **options
    )
