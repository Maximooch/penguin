"""Single-request JSON worker for a network-disabled Penguin image."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from contextlib import redirect_stdout
from importlib.metadata import entry_points
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing import BinaryIO

__all__ = ["MAX_FRAME", "main"]

MAX_FRAME = 1024 * 1024


def _receive(reader: BinaryIO) -> dict[str, Any]:
    frame = reader.readline(MAX_FRAME + 1)
    if len(frame) > MAX_FRAME or not frame.endswith(b"\n"):
        raise ValueError("Missing or oversized request")
    value = json.loads(frame)
    if not isinstance(value, dict):
        raise ValueError("Invalid worker request")
    return value


def _send(writer: BinaryIO, value: dict[str, Any]) -> None:
    frame = json.dumps(value, allow_nan=False).encode() + b"\n"
    if len(frame) > MAX_FRAME:
        raise ValueError("Response too large")
    writer.write(frame)
    writer.flush()


async def _run(
    request: dict[str, Any], reader: BinaryIO, writer: BinaryIO
) -> dict[str, Any]:
    """Resolve only image-installed workers selected by the trusted launcher."""
    worker = request["worker"]
    if request["version"] != 1 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", worker):
        raise ValueError("Invalid worker")
    if worker == "basic":
        # Request exactly one text-only call. The host supplies its own original
        # prompt and API client. No credential, provider URL or prompt can be
        # requested by the worker.
        _send(writer, {"op": "infer"})
        reply = _receive(reader)
        answer = reply.get("text")
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("No model response")
        return {
            "status": "completed",
            "assistant_response": answer,
            "action_results": [],
        }
    matches = list(entry_points(group="penguin.container_agents", name=worker))
    if len(matches) != 1:
        raise ValueError("Worker is unavailable")
    handler = matches[0].load()
    result = await handler(request["prompt"], request["context"], Path("/workspace"))
    if not isinstance(result, dict) or result.get("status") not in {
        "completed",
        "error",
    }:
        raise ValueError("Invalid worker result")
    return result


def main() -> int:
    """Read one bounded request and finish with one result or a safe failure."""
    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    try:
        with redirect_stdout(sys.stderr):
            result = asyncio.run(_run(_receive(reader), reader, writer))
        _send(writer, {"op": "result", "result": result})
    except Exception:
        _send(writer, {"op": "failed"})
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
