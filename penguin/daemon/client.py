"""Loopback-only JSON-RPC client using Penguin's protected startup token cache."""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import websockets
from websockets.exceptions import ConnectionClosed

from penguin.daemon.control import DaemonError, Instance, current
from penguin.local_auth import read_local_auth_token

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = ["connect_info", "deliveries", "rpc"]


def connect_info() -> tuple[Instance, str]:
    """Resolve a live lock owner before sending credentials to a local port."""
    info = current()
    if not info or info.state != "running":
        raise DaemonError("Penguin is not ready. Use 'penguin daemon start'.")
    key = os.getenv("PENGUIN_API_KEY") or next(
        (k.strip() for k in os.getenv("PENGUIN_API_KEYS", "").split(",") if k.strip()),
        None,
    )
    token = key or read_local_auth_token(info.url)
    if not token:
        raise DaemonError("Set PENGUIN_API_KEY to a configured daemon key.")
    return info, token


@asynccontextmanager
async def _exchange(
    method: str, params: dict[str, Any] | None = None, *, owner: str | None = None
) -> AsyncIterator[tuple[Instance, Any, Any]]:
    """Authenticate a loopback socket and correlate its first reply."""
    info, token = connect_info()
    if owner is not None and info.instance != owner:
        raise DaemonError("Daemon instance changed. Start a new listener.")
    uri = f"ws://127.0.0.1:{info.port}/api/v1/gateway/rpc"
    options: dict[str, Any] = {"open_timeout": 10, "max_size": 16 * 1024 * 1024}
    signature = inspect.signature(websockets.connect).parameters
    header = (
        "additional_headers" if "additional_headers" in signature else "extra_headers"
    )
    options[header] = {"X-API-Key": token}
    if "proxy" in signature:
        options["proxy"] = None
    identifier = uuid4().hex
    try:
        async with websockets.connect(uri, **options) as socket:
            await socket.send(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": identifier,
                        "method": method,
                        "params": params or {},
                    }
                )
            )
            reply = json.loads(await socket.recv())
            if not isinstance(reply, dict) or reply.get("id") != identifier:
                raise DaemonError("Mismatched gateway reply")
            if "error" in reply:
                error = reply["error"]
                if isinstance(error, dict) and isinstance(error.get("message"), str):
                    raise DaemonError(error["message"])
                raise DaemonError("Invalid gateway error")
            if "result" not in reply:
                raise DaemonError("Missing gateway result")
            yield info, socket, reply["result"]
    except (OSError, websockets.WebSocketException, ValueError) as exc:
        raise DaemonError(
            "Gateway connection failed. Check daemon status and API key."
        ) from exc


async def rpc(method: str, params: dict[str, Any] | None = None) -> Any:
    """Issue one request without automatic retries or proxying."""
    async with _exchange(method, params) as (_, _, result):
        return result


async def _wait_for_reload(previous: Instance) -> bool:
    """Follow a replacement worker only while the same supervisor holds the lock."""
    async with asyncio.timeout(60):
        while True:
            active = current()
            if (
                not active
                or active.instance != previous.instance
                or active.state == "stopping"
            ):
                return False
            if active.state == "running" and active.generation > previous.generation:
                return True
            await asyncio.sleep(0.2)


def _delivery(frame: str | bytes) -> dict[str, Any]:
    """Accept only notifications on the dedicated job delivery socket."""
    item = json.loads(frame)
    if (
        not isinstance(item, dict)
        or item.get("method") != "delivery"
        or not isinstance(item.get("params"), dict)
        or not isinstance(item["params"].get("text"), str)
    ):
        raise DaemonError("Invalid gateway delivery")
    return item["params"]


async def deliveries() -> AsyncIterator[dict[str, Any]]:
    """Stream scheduled results explicitly addressed to the CLI channel."""
    owner = None
    while True:
        async with _exchange("deliveries.subscribe", owner=owner) as (
            info,
            socket,
            ack,
        ):
            if ack != {"subscribed": True}:
                raise DaemonError("Gateway refused the delivery subscription")
            owner = info.instance
            try:
                async for frame in socket:
                    yield _delivery(frame)
            except ConnectionClosed as exc:
                # Uvicorn uses close code 1012 when a worker is draining.
                if not exc.rcvd or exc.rcvd.code != 1012:
                    raise
            else:
                return
        try:
            if not await _wait_for_reload(info):
                return
        except TimeoutError as exc:
            raise DaemonError("Timed out waiting for the daemon to reload.") from exc
