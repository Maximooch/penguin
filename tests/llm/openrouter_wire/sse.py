"""Construct synthetic chat completion events in exactly their on-wire form."""

from __future__ import annotations

import json
from typing import Any

import httpx

USAGE = {
    "prompt_tokens": 17,
    "completion_tokens": 5,
    "total_tokens": 22,
    "completion_tokens_details": {"reasoning_tokens": 4},
}


def chunk(*, finish: str | None = None, **delta: Any) -> dict[str, Any]:
    """Build an OpenAI-compatible chat chunk."""
    return {
        "id": "gen-synthetic-001",
        "object": "chat.completion.chunk",
        "model": "synthetic/model",
        "created": 1,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def tool_fragment(
    index: int, args: str, *, call_id: str = "", name: str = ""
) -> dict[str, Any]:
    """Represent either the start or continuation of a streamed tool call."""
    payload: dict[str, Any] = {"index": index, "function": {"arguments": args}}
    if call_id:
        payload.update(id=call_id, type="function")
    if name:
        payload["function"]["name"] = name
    return chunk(tool_calls=[payload])


def error(code: int | str, message: str, **metadata: Any) -> dict[str, Any]:
    """Build the same provider error body for HTTP and post-200 failures."""
    return {"error": {"code": code, "message": message, "metadata": metadata}}


def events(*chunks: dict[str, Any] | str, done: bool = True) -> bytes:
    """Encode JSON deltas, raw SSE directives and an optional terminal marker."""
    lines = [c if isinstance(c, str) else f"data: {json.dumps(c)}" for c in chunks]
    if done:
        lines.append("data: [DONE]")
    return "".join(f"{line}\n\n" for line in lines).encode()


def answer(content: str = "Recovered") -> httpx.Response:
    """Construct a non-streaming success response with normal token usage."""
    return httpx.Response(
        200,
        json={
            **chunk(finish="stop"),
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": content},
                }
            ],
            "usage": USAGE,
        },
    )
