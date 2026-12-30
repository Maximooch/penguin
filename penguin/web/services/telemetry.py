"""Resource bounds for long-lived telemetry streams."""

from __future__ import annotations

import asyncio
import math
from typing import TYPE_CHECKING, Any

from penguin.web.services.event_stream import until_disconnect

if TYPE_CHECKING:
    from starlette.websockets import WebSocket

    from penguin.core import PenguinCore

__all__ = ["filter_snapshot", "stream_telemetry", "telemetry_interval"]


def telemetry_interval(value: str | None) -> float:
    """Accept a finite client preference without permitting a tight poll loop."""
    try:
        interval = float(value) if value is not None else 2.0
    except (ValueError, OverflowError):
        return 2.0
    if not math.isfinite(interval):
        return 2.0
    return max(0.5, min(interval, 60.0))


def filter_snapshot(snapshot: dict[str, Any], agent_id: str) -> dict[str, Any]:
    """Copy only the filtered branches. Never mutate a shared snapshot."""
    result = dict(snapshot)
    agents = snapshot.get("agents")
    if isinstance(agents, dict):
        result["agents"] = {agent_id: agents[agent_id]} if agent_id in agents else {}
    tokens = snapshot.get("tokens")
    if isinstance(tokens, dict) and isinstance(tokens.get("per_agent"), dict):
        counts = tokens["per_agent"]
        selected = {agent_id: counts[agent_id]} if agent_id in counts else {}
        result["tokens"] = {**tokens, "per_agent": selected}
    return result


async def stream_telemetry(socket: WebSocket, core: PenguinCore) -> None:
    """Discard the next timer or in-flight collection as soon as the peer leaves."""
    agent = socket.query_params.get("agent_id")
    interval = telemetry_interval(socket.query_params.get("interval"))

    async def send() -> None:
        while True:
            snapshot = await core.get_telemetry_summary()
            await socket.send_json(
                filter_snapshot(snapshot, agent) if agent else snapshot
            )
            await asyncio.sleep(interval)

    await until_disconnect(socket, send())
