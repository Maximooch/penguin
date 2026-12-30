"""Opt-in Link authorization for one pre-dispatch Chat Completions handoff.

The Link service must supply the reservation and settlement implementation.
There is intentionally no environment, request or project configuration loader.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from ...contracts import FinishReason, stable_payload_hash
from ...tool_call_accumulator import ToolCallAccumulator
from .chat_completions_protocol import parse_chat_completions_body

if TYPE_CHECKING:
    from ...contracts import LLMUsage
    from .context import LinkInferenceContext

__all__ = [
    "FallbackAuthority",
    "FallbackGrant",
    "FallbackIntent",
    "FallbackReceipt",
    "OpenRouterFallback",
]

_URL = "https://openrouter.ai/api/v1/chat/completions"
_AUTHORITY_TIMEOUT = 10.0


@dataclass(frozen=True)
class FallbackIntent:
    """Identity and exact disclosure to authorize. Never contains conversation text."""

    context: LinkInferenceContext = field(repr=False)
    invocation_id: str
    original_hash: str
    outbound_hash: str
    max_output_tokens: int
    destination: str = field(default=_URL, init=False)


@dataclass(frozen=True)
class FallbackGrant:
    """A single reservation owned by Link, with its own OpenRouter credential."""

    intent: FallbackIntent
    api_key: str = field(repr=False)
    expires_at: float


@dataclass(frozen=True)
class FallbackReceipt:
    """Minimum facts for Link to verify the charge against the reserved account."""

    response_id: str
    input_tokens: int
    output_tokens: int


class FallbackAuthority(Protocol):
    """Trusted server integration. Both operations must be durable and idempotent."""

    async def reserve(self, intent: FallbackIntent) -> FallbackGrant | None:
        """Atomically exclude primary acceptance, permit sharing and reserve spend."""
        ...

    async def settle(
        self, intent: FallbackIntent, receipt: FallbackReceipt | None
    ) -> bool:
        """Confirm settlement. None means hold for reconciliation, never replay."""
        ...


@dataclass(frozen=True)
class _Completion:
    text: str = field(repr=False)
    reasoning: str = field(repr=False)
    calls: list[dict[str, Any]] = field(repr=False)
    usage: LLMUsage
    finish: FinishReason
    response_id: str


def _receipt(payload: dict[str, Any], maximum: int) -> FallbackReceipt:
    response_id = payload.get("id")
    usage = payload.get("usage")
    if (
        not isinstance(response_id, str)
        or not re.fullmatch(r"[A-Za-z0-9._:-]{1,192}", response_id)
        or not isinstance(usage, dict)
    ):
        raise ValueError("Missing provider receipt")
    inputs = usage.get("prompt_tokens")
    outputs = usage.get("completion_tokens")
    if (
        type(inputs) is not int
        or inputs < 0
        or type(outputs) is not int
        or not 0 <= outputs <= maximum
    ):
        raise ValueError("Invalid provider token counts")
    return FallbackReceipt(response_id, inputs, outputs)


def _completion(payload: dict[str, Any], receipt: FallbackReceipt) -> _Completion:
    choices = payload.get("choices")
    if payload.get("error") or not isinstance(choices, list) or len(choices) != 1:
        raise ValueError("Invalid provider response")
    choice = choices[0]
    message = choice.get("message")
    if choice.get("error") or not isinstance(message, dict):
        raise ValueError("Invalid provider choice")
    text, reasoning, _, usage, finish, _ = parse_chat_completions_body(payload)
    raw = message.get("tool_calls") or []
    if (
        finish not in {FinishReason.STOP, FinishReason.TOOL_CALLS}
        or not isinstance(raw, list)
        or bool(raw) != (finish is FinishReason.TOOL_CALLS)
        or not (raw or text.strip())
    ):
        raise ValueError("Incomplete fallback response")
    tools = ToolCallAccumulator()
    tools.add_complete_batch(
        [
            {
                "call_id": call["id"],
                "name": call["function"]["name"],
                "arguments": call["function"]["arguments"],
            }
            for call in raw
            if call.get("type", "function") == "function"
        ]
    )
    calls = tools.drain()
    if len(calls) != len(raw):
        raise ValueError("Unsupported fallback tool type")
    usage.provider_data = {}
    return _Completion(text, reasoning, calls, usage, finish, receipt.response_id)


@dataclass(frozen=True)
class OpenRouterFallback:
    """Only a trusted Link server integration can construct this opt-in."""

    authority: FallbackAuthority = field(repr=False)
    transport: httpx.AsyncBaseTransport | None = field(default=None, repr=False)

    async def complete(
        self,
        *,
        context: LinkInferenceContext,
        invocation_id: str,
        original_hash: str,
        body: dict[str, Any],
        service_token: str,
    ) -> _Completion:
        """Serialize once, obtain exact authorization, dispatch once and settle."""
        # Freeze values before crossing the first await. The primary can have
        # failed after a caller mutated a shared history or tool schema.
        data = json.loads(json.dumps(body, allow_nan=False))
        maximum = data.get("max_completion_tokens")
        if (
            stable_payload_hash(data) != original_hash
            or data.get("model") != context.requested_model_id
            or type(maximum) is not int
            or maximum <= 0
        ):
            raise ValueError("Link request changed before reservation")
        del data["max_completion_tokens"]
        data.pop("stream_options", None)
        data.update(stream=False, max_tokens=maximum)
        # Messages may also carry local metadata, which this route cannot receive.
        for message in data["messages"]:
            for key in list(message):
                if key not in {"role", "content", "tool_calls", "tool_call_id", "name"}:
                    del message[key]
        outbound = json.dumps(data, ensure_ascii=False)
        if service_token in outbound:
            raise ValueError("Link credential appeared in the handoff body")
        intent = FallbackIntent(
            context, invocation_id, original_hash, stable_payload_hash(data), maximum
        )
        grant = await asyncio.wait_for(
            self.authority.reserve(intent), timeout=_AUTHORITY_TIMEOUT
        )
        if (
            not isinstance(grant, FallbackGrant)
            or grant.intent != intent
            or not re.fullmatch(r"sk-or-v1-[a-f0-9]{64}", grant.api_key)
            or grant.api_key == service_token
            or grant.api_key in outbound
            or not math.isfinite(grant.expires_at)
            or grant.expires_at <= time.time()
        ):
            raise ValueError("No matching Link fallback authorization")

        receipt = None
        try:
            async with httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                transport=self.transport,
                timeout=None,
            ) as client:
                response = await asyncio.wait_for(
                    client.post(
                        _URL,
                        json=data,
                        headers={"Authorization": f"Bearer {grant.api_key}"},
                    ),
                    timeout=grant.expires_at - time.time(),
                )
                response.raise_for_status()
                payload = response.json()
                if grant.api_key in json.dumps(payload, ensure_ascii=False):
                    raise ValueError("Invalid fallback receipt")
                receipt = _receipt(payload, maximum)
                result = _completion(payload, receipt)
        finally:
            # Never suppress the caller's cancellation if reconciliation fails.
            try:
                confirmed = await asyncio.wait_for(
                    self.authority.settle(intent, receipt), timeout=_AUTHORITY_TIMEOUT
                )
            except Exception:
                confirmed = False
        if confirmed is not True:
            raise ValueError("Link fallback settlement is unconfirmed")
        return result
