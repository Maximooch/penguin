"""One tool-free request on an isolated client with the active provider route."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import math
import os
from typing import TYPE_CHECKING, Any

from .contracts import FinishReason
from .provider_attempt import invoke_attempt
from .retry import AttemptGroup

if TYPE_CHECKING:
    from penguin.config_context import ConversationSummaryPolicy

__all__ = [
    "SummaryUnavailable",
    "request_summary",
    "route_fingerprint",
]

logger = logging.getLogger(__name__)


class SummaryUnavailable(ValueError):
    """The active provider cannot safely take a separate summary request."""

    def __init__(self, message: str, *, submitted: bool = False):
        super().__init__(message)
        self.submitted = submitted


def _endpoint(client: Any) -> tuple[str, ...]:
    handler = getattr(client, "client_handler", None)
    # Inspect already initialized SDKs only. Some adapters' client properties
    # load credentials and construct a new client on first access.
    state = getattr(handler, "__dict__", {})
    return tuple(
        str(getattr(obj, attr, None) or "").rstrip("/")
        for obj, attr in (
            (client, "_base_url"),
            (getattr(client, "model_config", None), "api_base"),
            (handler, "base_url"),
            (state.get("client"), "base_url"),
            (state.get("async_client"), "base_url"),
            (state.get("sync_client"), "base_url"),
        )
    )


def route_fingerprint(client: Any, *, include_model: bool = True) -> str:
    """Scope process-local reuse to the actual route without storing credentials."""
    model = getattr(client, "model_config", None)
    handler = getattr(client, "client_handler", None)
    state = getattr(handler, "__dict__", {})
    identity = (
        _endpoint(client),
        type(handler).__module__,
        type(handler).__qualname__,
        getattr(model, "provider", None),
        getattr(model, "model", None) if include_model else None,
        getattr(model, "client_preference", None),
        getattr(model, "api_key", None),
        getattr(client, "_extra_headers", None),
        getattr(handler, "extra_headers", None),
        state.get("_client_kwargs"),
        _openai_identity(client),
        getattr(client, "_link_context", None) is not None,
        tuple(
            getattr(state.get(name), "api_key", None)
            for name in ("client", "async_client", "sync_client")
        ),
    )
    return hashlib.sha256(
        json.dumps(identity, sort_keys=True, default=str).encode()
    ).hexdigest()


def _native_supported(active: Any) -> bool:
    """Only isolated foreground calls with a verifiable route are eligible."""
    model = active.model_config
    provider = str(model.provider).casefold()
    if provider == "anthropic":
        return True
    if (
        provider != "openai"
        or model.reasoning_effort == "persistent"
        or os.environ.get("PENGUIN_OPENAI_TASK_LIMIT_USD") is not None
        or os.getenv("PENGUIN_OPENAI_TRANSPORT", "http").strip().lower() != "http"
    ):
        return False
    from .background_task import active_background_task
    from .codex_routing import CURRENT_CODEX_ROUTING

    peek = getattr(active.client_handler, "_peek_oauth_record_for_prepare", None)
    return (
        active_background_task() is None
        and CURRENT_CODEX_ROUTING.get() is None
        and callable(peek)
        and peek() is None
    )


def _openai_identity(client: Any) -> tuple[Any, ...] | None:
    """Compare the resolved SDK endpoint and account, including SDK defaults."""
    model = getattr(client, "model_config", None)
    if (
        getattr(model, "client_preference", "") != "native"
        or getattr(model, "provider", "") != "openai"
    ):
        return None
    try:
        if not _native_supported(client):
            return None
        sdk = client.client_handler.client
        return (
            str(sdk.base_url),
            sdk.api_key,
            getattr(sdk, "organization", None),
            getattr(sdk, "project", None),
        )
    except Exception:
        # Authentication can become unavailable between turns. Never reuse
        # an eligible account's cached reference for an unknown route.
        return None


def _new_client(active: Any, policy: ConversationSummaryPolicy) -> Any:
    from .api_client import APIClient
    from .model_config import ModelConfig

    config = getattr(active, "model_config", None)
    headers = getattr(active, "_extra_headers", None) or {}
    if (
        type(active) is not APIClient
        or not isinstance(config, ModelConfig)
        or config.client_preference not in {"native", "openrouter"}
        or (
            config.client_preference == "native"
            and (
                not _native_supported(active)
                or (config.provider == "openai" and _openai_identity(active) is None)
            )
        )
        or config.use_assistants_api
        or getattr(active, "_link_context", None) is not None
        or any(
            str(name).casefold().startswith(("x-link-", "x-request-", "idempotency-"))
            for name in headers
        )
        or any(
            "link" in address.lower()
            or "localhost:3001" in address
            or "127.0.0.1:3001" in address
            for address in _endpoint(active)
        )
    ):
        raise SummaryUnavailable("This route cannot create an isolated summary")
    candidate = copy.deepcopy(config)
    if policy.model:
        candidate.model = policy.model
    candidate.streaming_enabled = False
    candidate.native_tools = False
    candidate.max_output_tokens = min(
        config.max_output_tokens or policy.max_output_tokens, policy.max_output_tokens
    )
    candidate.debug_upstream = False
    return APIClient(
        model_config=candidate,
        base_url=getattr(active, "_base_url", None),
        extra_headers=dict(headers),
    )


async def _close_client(client: Any) -> None:
    """Close only the newly constructed adapter's SDK clients."""
    handler = getattr(client, "client_handler", None)
    closed = set()
    for name in ("async_client", "sync_client", "client", "_client"):
        sdk = getattr(handler, "__dict__", {}).get(name)
        close = getattr(sdk, "aclose", None) or getattr(sdk, "close", None)
        if id(sdk) in closed or not callable(close):
            continue
        closed.add(id(sdk))
        try:
            result = (
                close()
                if inspect.iscoroutinefunction(close)
                else await asyncio.wait_for(asyncio.to_thread(close), timeout=2)
            )
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=2)
        except Exception:
            logger.warning("Summary client cleanup failed")


async def request_summary(
    active: Any,
    policy: ConversationSummaryPolicy,
    instructions: str,
    payload: str,
    usage: dict[str, int | float],
) -> str:
    """Dispatch once through the provider limiter, collecting even failed usage."""
    if not policy.enabled:
        raise SummaryUnavailable("History summaries are disabled")
    client = _new_client(active, policy)

    def account(values: dict[str, Any]) -> None:
        for key in (
            "input_tokens",
            "output_tokens",
            "reasoning_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "total_tokens",
            "cost",
        ):
            value = values.get(key)
            if type(value) in (int, float) and math.isfinite(value) and value >= 0:
                usage[key] = value if key == "cost" else int(value)

    try:
        if route_fingerprint(client, include_model=False) != route_fingerprint(
            active, include_model=False
        ) or client.model_config.model != (policy.model or active.model_config.model):
            raise SummaryUnavailable("Summary route changed")
        client.set_system_prompt(instructions)
        estimated = client.count_tokens(
            [
                {"role": "system", "content": instructions},
                {"role": "user", "content": payload},
            ]
        )
        if (
            not isinstance(estimated, int)
            or not 0 < estimated <= policy.max_input_tokens
        ):
            raise SummaryUnavailable("Summary input outside the configured budget")
        result = await invoke_attempt(
            api_client=client,
            messages=[{"role": "user", "content": payload}],
            stream=False,
            stream_callback=None,
            extra_kwargs={"max_output_tokens": client.model_config.max_output_tokens},
            group=AttemptGroup(),
            attempt=1,
            usage_callback=account,
        )
        if (
            not result.succeeded
            or result.error
            or result.tool_calls
            or result.pending_tool_call
            or result.tool_call_started
            or result.finish_reason not in {FinishReason.STOP, FinishReason.UNKNOWN}
            or not result.text.strip()
        ):
            raise SummaryUnavailable("Summary did not complete", submitted=True)
        return result.text
    finally:
        await _close_client(client)
