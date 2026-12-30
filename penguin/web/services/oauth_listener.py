"""A loopback-only browser callback listener owned by the serving event loop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from ipaddress import ip_address
from threading import RLock
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

__all__ = ["OAuthListener", "close_callback_listener", "ensure_callback_listener"]

logger = logging.getLogger(__name__)
_Callback = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


def _endpoint(redirect_uri: str) -> tuple[str, int] | None:
    try:
        parsed = urlsplit(redirect_uri)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "http"
        or host not in {"127.0.0.1", "localhost", "::1"}
        or not port
        or parsed.path != "/auth/callback"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    return host, port


class OAuthListener:
    """Serialize start, replacement and shutdown of a local OAuth listener."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._server: asyncio.AbstractServer | None = None
        self._endpoint: tuple[str, int] | None = None

    async def _stop(self) -> None:
        server, self._server = self._server, None
        self._endpoint = None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def close(self) -> None:
        """Release the listener so a later authorization can start afresh."""
        async with self._lock:
            await self._stop()

    async def ensure(self, redirect_uri: str, callback: _Callback) -> bool:
        """Return false when a valid loopback listener cannot be established."""
        endpoint = _endpoint(redirect_uri)
        if endpoint is None:
            return False
        host, port = endpoint
        async with self._lock:
            if (
                self._server is not None
                and self._endpoint == endpoint
                and self._server.is_serving()
            ):
                return True
            await self._stop()
            server = None
            try:
                server = await asyncio.start_server(
                    callback, host=host, port=port, start_serving=False
                )
                # A local hostname can resolve to several addresses. Verify
                # every socket before accepting a connection on any of them.
                if not server.sockets or not all(
                    ip_address(sock.getsockname()[0]).is_loopback
                    and sock.getsockname()[1] == port
                    for sock in server.sockets
                ):
                    logger.warning("Rejected a non-loopback OAuth listener")
                    return False
                await server.start_serving()
                self._server = server
                self._endpoint = endpoint
                return True
            except (OSError, ValueError):
                logger.warning(
                    "OAuth callback listener unavailable on %s:%s", host, port
                )
                return False
            finally:
                if server is not None and self._server is not server:
                    server.close()
                    await server.wait_closed()


_guard = RLock()
_listeners: WeakKeyDictionary[asyncio.AbstractEventLoop, OAuthListener] = (
    WeakKeyDictionary()
)


async def ensure_callback_listener(redirect_uri: str, callback: _Callback) -> bool:
    """Create or reuse the listener on the current runtime loop."""
    loop = asyncio.get_running_loop()
    with _guard:
        listener = _listeners.get(loop)
        if listener is None:
            listener = _listeners[loop] = OAuthListener()
    return await listener.ensure(redirect_uri, callback)


async def close_callback_listener() -> None:
    """Stop the callback listener belonging to the app being shut down."""
    with _guard:
        listener = _listeners.pop(asyncio.get_running_loop(), None)
    if listener is not None:
        await listener.close()
