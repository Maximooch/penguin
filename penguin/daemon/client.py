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

from penguin.daemon.control import probe
from penguin.daemon.state import (
    Gateway,
    GatewayBusy,
    Layout,
    gateway_owner,
    resolve_workspace,
)
from penguin.local_auth import read_local_auth_token
from penguin.utils.errors import PenguinError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = ["DaemonError", "connect_info", "deliveries", "rpc"]


class DaemonError(PenguinError):
    """The local gateway could not complete a client request."""


def _owner() -> Gateway | None:
    """Resolve only the selected workspace's locked process record."""
    layout = Layout.for_workspace(resolve_workspace(None))
    try:
        owner = gateway_owner(layout)
        if owner and layout.stop_requested(owner.instance_id):
            return None
        return owner
    except (OSError, GatewayBusy) as exc:
        raise DaemonError("Cannot verify the workspace daemon owner") from exc


def connect_info() -> tuple[Gateway, str]:
    """Resolve a live lock owner before sending credentials to a local port."""
    info = _owner()
    if not info or not probe(info)[1]:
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
) -> AsyncIterator[tuple[Gateway, Any, Any]]:
    """Authenticate a loopback socket and correlate its first reply."""
    info, token = await asyncio.to_thread(connect_info)
    if owner is not None and info.instance_id != owner:
        raise DaemonError("Daemon instance changed. Start a new listener.")
    uri = info.url.replace("http://", "ws://", 1) + "/api/v1/gateway/rpc"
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


async def _wait_for_reload(previous: Gateway) -> bool:
    """Follow a replacement worker only while the same supervisor holds the lock."""
    async with asyncio.timeout(60):
        while True:
            active = await asyncio.to_thread(_owner)
            if not active or active.instance_id != previous.instance_id:
                return False
            if (
                active.generation > previous.generation
                and (await asyncio.to_thread(probe, active))[1]
            ):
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
            owner = info.instance_id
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
