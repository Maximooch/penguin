"""Recover billing metadata for one deliberately interrupted OpenRouter stream.

Only the generation endpoint can answer this lookup. A missing receipt leaves
usage unknown and must never trigger another model submission or tool callback.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "generation_id_from_chunk",
    "generation_id_from_headers",
    "generation_usage",
    "recover_usage",
]

logger = logging.getLogger(__name__)
_MAX_RECEIPT_BYTES = 64 * 1024
_LOOKUP_TIMEOUT_SECONDS = 0.25
_RETRY_DELAY_SECONDS = 0.05
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,255}")


def _generation_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if _ID.fullmatch(value) else None


def generation_id_from_headers(headers: Any) -> str | None:
    """Read IDs in priority order, even with ordinary case-sensitive dicts."""
    getter = getattr(headers, "get", None)
    if callable(getter):
        for key in (
            "x-openrouter-generation-id",
            "openrouter-generation-id",
            "x-generation-id",
            "generation-id",
        ):
            for name in (key, key.upper(), key.title()):
                value = _generation_id(getter(name))
                if value:
                    return value
    return None


def generation_id_from_chunk(payload: Mapping[str, Any]) -> str | None:
    """Ignore ordinary completion IDs and only remember generation references."""
    metadata = payload.get("metadata")
    for raw in (
        payload.get("generation_id"),
        payload.get("generationID"),
        payload.get("id"),
        metadata.get("generation_id") if isinstance(metadata, dict) else None,
    ):
        value = _generation_id(raw)
        if value and value.startswith("gen-"):
            return value
    return None


def _tokens(value: Any) -> int:
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and len(value) <= 18
    ):
        return int(value)
    return value if type(value) is int and 0 <= value < 10**18 else 0


def _cost(value: Any) -> float | None:
    if type(value) not in (int, float, str):
        return None
    try:
        amount = float(value)
    except (ValueError, OverflowError):
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def generation_usage(payload: Any, *, generation_id: str) -> dict[str, Any]:
    """Translate one matching receipt into the shared Chat Completions shape."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or data.get("id", generation_id) != generation_id:
        return {}
    prompt = _tokens(data.get("tokens_prompt") or data.get("native_tokens_prompt"))
    completion = _tokens(
        data.get("tokens_completion") or data.get("native_tokens_completion")
    )
    reasoning = _tokens(data.get("native_tokens_reasoning"))
    cached = _tokens(data.get("native_tokens_cached"))
    total = _tokens(data.get("total_tokens")) or prompt + completion
    cost = _cost(data.get("usage"))
    if cost is None:
        cost = _cost(data.get("total_cost"))
    if not any((prompt, completion, reasoning, cached, total)) and cost is None:
        return {}
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "reasoning_tokens": reasoning,
        "input_cache_read_tokens": cached,
        "input_cache_write_tokens": 0,
        "total_tokens": total,
        "cost": cost,
    }


async def _read_receipt(
    client: httpx.AsyncClient,
    endpoint: str,
    headers: dict[str, str],
    generation_id: str,
) -> dict[str, Any]:
    async with client.stream(
        "GET",
        endpoint,
        headers=headers,
        params={"id": generation_id},
        timeout=httpx.Timeout(0.25, connect=0.1, read=0.2, write=0.1),
        follow_redirects=False,
    ) as response:
        if response.status_code != 200:
            return {}
        body = bytearray()
        async for chunk in response.aiter_bytes():
            if len(body) + len(chunk) > _MAX_RECEIPT_BYTES:
                return {}
            body.extend(chunk)
        return generation_usage(json.loads(body), generation_id=generation_id)


async def recover_usage(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    headers: Mapping[str, str],
    generation_id: str | None,
) -> dict[str, Any]:
    """Try twice for a late receipt, including a deadline for trickling bodies."""
    generation = _generation_id(generation_id)
    authorization = headers.get("Authorization")
    if (
        not generation
        or not isinstance(authorization, str)
        or not authorization.strip()
    ):
        return {}
    lookup_headers = {"Authorization": authorization.strip()}
    for name in ("HTTP-Referer", "X-Title"):
        value = headers.get(name)
        if isinstance(value, str) and value.strip():
            lookup_headers[name] = value.strip()
    endpoint = f"{base_url.rstrip('/')}/generation"
    for attempt in (1, 2):
        try:
            usage = await asyncio.wait_for(
                _read_receipt(client, endpoint, lookup_headers, generation),
                timeout=_LOOKUP_TIMEOUT_SECONDS,
            )
        except Exception as error:
            # Even custom transports must not invalidate an accepted tool call.
            logger.debug(
                "OpenRouter receipt unavailable on attempt %s, type=%s",
                attempt,
                type(error).__name__,
            )
        else:
            if usage:
                return usage
        if attempt == 1:
            await asyncio.sleep(_RETRY_DELAY_SECONDS)
    return {}
