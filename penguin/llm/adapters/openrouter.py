"""OpenRouter Chat Completions with shared direct HTTP and SDK semantics."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import os
import time
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, NoReturn
from uuid import uuid4

import httpx
import tiktoken
from openai import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    AsyncOpenAI,
    Timeout as SDKTimeout,
)
from PIL import Image as PILImage

from penguin.llm.api_client import ConnectionPoolConfig, ConnectionPoolManager
from penguin.llm.contracts import (
    ErrorCategory,
    FinishReason,
    LLMError,
    LLMPreparedRequest,
    LLMProviderCapabilities,
    LLMProviderError,
    LLMRequestLifecycle,
    ProviderRequestStatus,
)
from penguin.llm.openrouter_errors import openrouter_error
from penguin.llm.openrouter_reasoning import ReasoningDetails
from penguin.llm.provider_transform import build_llm_error, normalize_finish_reason
from penguin.utils.callbacks import adapt_stream_callback

from ..request_state import RequestStateOwner, scoped_request
from ..stream_end import StreamEnd, classify_stream_end, stream_output_state

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from ..model_config import ModelConfig

try:
    # SDK versions that default to httpx2 can raise its transport errors while
    # streaming. Explicitly injected httpx clients still raise httpx errors.
    import httpx2 as sdk_httpx
except ImportError:
    import httpx as sdk_httpx

__all__ = ["OpenRouterGateway"]

logger = logging.getLogger(__name__)
_DONE = object()

_PLACEHOLDER_OPENROUTER_KEYS = {"sk-test", "sk-or-test", "sk-or-catalog"}


class OpenRouterGateway(RequestStateOwner):
    """
    A gateway to interact with the OpenRouter API using the OpenAI SDK compatibility.
    Supports configurable base_url for Link proxy integration:
    - Default: https://openrouter.ai/api/v1 (direct OpenRouter)
    - Link proxy: http://localhost:3001/api/v1 (local dev)
    - Production: https://linkplatform.ai/api/v1
    Extra headers (X-Link-*) can be injected for billing attribution.

    Handles chat completions (streaming and non-streaming) and token counting.
    """

    def __init__(
        self,
        model_config: ModelConfig,
        site_url: str | None = None,
        site_title: str | None = None,
        base_url: str | None = None,
        extra_headers: dict[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        **kwargs: Any,
    ) -> None:
        """
        Initializes the OpenRouterGateway.

        Args:
            model_config: Configuration object for the model.
            site_url: Optional site URL for OpenRouter leaderboards ('HTTP-Referer').
            site_title: Optional site title for OpenRouter leaderboards ('X-Title').
            base_url: Optional base URL override. Defaults to OpenRouter.
                      Set to Link proxy URL for billing integration.
            extra_headers: Optional additional headers to include in requests.
                           Used for X-Link-* headers for billing attribution.
            http_client: Optional caller-owned client for both transports.
            **kwargs: Additional keyword arguments.
        """
        self.model_config = model_config
        self._http_client = http_client
        self.logger = logging.getLogger(__name__)
        self.site_url = site_url or os.getenv(
            "OPENROUTER_SITE_URL", "https://penguinagents.com"
        )
        self.site_title = site_title or os.getenv("OPENROUTER_SITE_TITLE", "Penguin")

        # Simple telemetry counters
        self._telemetry: dict[str, Any] = {
            "interrupts": 0,
            "streamed_bytes": 0,
        }

        # --- Determine Base URL (before API key check) ---
        # Priority: explicit param > model_config > OpenRouter env override >
        # default OpenRouter. Do not inherit OPENAI_BASE_URL here: that can
        # point at native OpenAI/Codex or Link endpoints and break OpenRouter
        # authentication/header semantics.
        self.base_url = (
            base_url
            or model_config.api_base
            or os.getenv("OPENROUTER_BASE_URL")
            or os.getenv("PENGUIN_OPENROUTER_BASE_URL")
            or "https://openrouter.ai/api/v1"
        )

        # Check if we're using Link proxy (localhost:3001 or contains 'link')
        is_link_proxy = (
            "localhost:3001" in self.base_url
            or "127.0.0.1:3001" in self.base_url
            or "link" in self.base_url.lower()
        )

        if self.base_url != "https://openrouter.ai/api/v1":
            self.logger.info(f"Using custom base URL: {self.base_url}")

        # --- API Key Handling ---
        api_key = model_config.api_key or os.getenv("OPENROUTER_API_KEY")
        if (
            isinstance(api_key, str)
            and api_key.strip().lower() in _PLACEHOLDER_OPENROUTER_KEYS
        ):
            self.logger.warning(
                "Ignoring placeholder OpenRouter API key from runtime configuration"
            )
            api_key = None
        if not api_key and not is_link_proxy:
            # Only require API key for direct OpenRouter access
            self.logger.error(
                "OpenRouter API key missing from config and OPENROUTER_API_KEY"
            )
            raise ValueError("Missing OpenRouter API Key.")

        # For Link proxy without API key, use a placeholder (Link handles auth)
        if not api_key and is_link_proxy:
            api_key = "link-proxy-placeholder"

        # --- Initialize OpenAI Client for OpenRouter ---
        try:
            self.client = AsyncOpenAI(
                base_url=self.base_url,
                api_key=api_key,
                http_client=http_client,
                timeout=SDKTimeout(**ConnectionPoolConfig().to_timeout().as_dict()),
                max_retries=0,
            )
            self.logger.info(
                "OpenRouterGateway initialized for %s at %s",
                model_config.model,
                self.base_url,
            )
            self.logger.info(
                f"Site URL: {self.site_url}, Site Title: {self.site_title}"
            )

        except Exception as e:
            self.logger.error(
                f"Failed to initialize AsyncOpenAI client for OpenRouter: {e}",
                exc_info=True,
            )
            raise ValueError(f"Could not initialize OpenRouter client: {e}") from e

        # --- Prepare Headers ---
        self.extra_headers: dict[str, str] = {}

        # Add site headers for OpenRouter leaderboards
        if self.site_url:
            self.extra_headers["HTTP-Referer"] = self.site_url
        if self.site_title:
            self.extra_headers["X-Title"] = self.site_title

        # Merge in any additional headers (e.g., X-Link-* for billing)
        if extra_headers:
            self.extra_headers.update(extra_headers)
            self.logger.info(f"Added {len(extra_headers)} extra headers for requests")

        if self.extra_headers:
            self.logger.debug(
                f"Request headers configured: {list(self.extra_headers.keys())}"
            )

    @property
    def provider(self) -> str:
        """Return the provider identifier for the shared runtime contract."""

        return "openrouter"

    def _stream_timeout_seconds(self, env_name: str) -> float | None:
        """Return an explicitly configured positive streaming timeout.

        A missing or invalid setting intentionally leaves the stream unbounded.
        Long-running agent work must not acquire a Penguin-local provider timeout
        merely because an operator did not configure one.
        """
        raw_value = os.getenv(env_name)
        if not isinstance(raw_value, str) or not raw_value.strip():
            return None
        try:
            parsed = float(raw_value.strip())
        except Exception:
            self.logger.warning(
                "Invalid %s=%r; disabling OpenRouter stream watchdog",
                env_name,
                raw_value,
            )
            return None
        if not math.isfinite(parsed) or parsed <= 0:
            self.logger.warning(
                "Non-finite or non-positive %s=%r; "
                "disabling OpenRouter stream watchdog",
                env_name,
                raw_value,
            )
            return None
        return parsed

    def _stream_chunk_timeout_seconds(self) -> float | None:
        """Return the explicitly configured maximum wait for one stream chunk."""
        return self._stream_timeout_seconds(
            "PENGUIN_OPENROUTER_STREAM_CHUNK_TIMEOUT_SECONDS"
        )

    def _stream_total_timeout_seconds(self) -> float | None:
        """Return the explicitly configured maximum duration for one stream."""
        return self._stream_timeout_seconds(
            "PENGUIN_OPENROUTER_STREAM_TOTAL_TIMEOUT_SECONDS"
        )

    async def _next_stream_item(
        self,
        iterator: AsyncIterator[Any],
        *,
        wait_timeout: float | None,
        total_timeout: float | None,
        started_at: float,
        phase: str,
    ) -> Any:
        """Wait for the next stream item, applying only configured guards."""
        configured_timeouts: list[float] = []
        if wait_timeout is not None:
            configured_timeouts.append(wait_timeout)

        if total_timeout is not None:
            elapsed = asyncio.get_running_loop().time() - started_at
            remaining_total = max(total_timeout - elapsed, 0.0)
            if remaining_total <= 0:
                raise TimeoutError(
                    f"{phase} exceeded total timeout after {total_timeout:.1f}s"
                )
            configured_timeouts.append(remaining_total)

        if not configured_timeouts:
            return await iterator.__anext__()

        return await asyncio.wait_for(
            iterator.__anext__(),
            timeout=min(configured_timeouts),
        )

    def _to_dict(self, value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if hasattr(value, "model_dump"):
            try:
                dumped = value.model_dump()
                if isinstance(dumped, dict):
                    return dumped
            except Exception:
                pass
        if hasattr(value, "dict"):
            try:
                dumped = value.dict()
                if isinstance(dumped, dict):
                    return dumped
            except Exception:
                pass
        try:
            dumped = vars(value)
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
        return {}

    def _to_int(self, value: Any) -> int:
        try:
            parsed = int(value)
        except Exception:
            return 0
        return max(parsed, 0)

    def _to_float(self, value: Any) -> float:
        try:
            parsed = float(value)
        except Exception:
            return 0.0
        return parsed if parsed > 0 else 0.0

    def _normalize_usage(self, usage: Any) -> dict[str, Any]:
        payload = self._to_dict(usage)
        if not payload:
            return {}

        prompt_details = self._to_dict(payload.get("prompt_tokens_details"))
        completion_details = self._to_dict(payload.get("completion_tokens_details"))
        cache_read = self._to_int(
            prompt_details.get("cached_tokens")
            or payload.get("input_cache_read_tokens")
        )
        cache_write = self._to_int(payload.get("input_cache_write_tokens"))
        reasoning_tokens = self._to_int(
            completion_details.get("reasoning_tokens")
            or payload.get("reasoning_tokens")
        )
        cost = self._to_float(
            payload.get("cost")
            or payload.get("total_cost")
            or payload.get("total_cost_usd")
            or payload.get("usd")
        )
        return {
            "input_tokens": self._to_int(payload.get("prompt_tokens")),
            "output_tokens": self._to_int(payload.get("completion_tokens")),
            "reasoning_tokens": reasoning_tokens,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "total_tokens": self._to_int(payload.get("total_tokens")),
            "cost": cost,
        }

    def _set_last_usage(self, usage: Any) -> None:
        normalized = self._normalize_usage(usage)
        if normalized:
            self._response.usage = normalized

    def _log_last_usage(self, phase: str) -> None:
        usage = self._response.usage if isinstance(self._response.usage, dict) else {}
        uvicorn_logger = logging.getLogger("uvicorn.error")
        if not usage:
            message = "[OpenRouterGateway] No usage data captured (%s)"
            args = (phase,)
            self.logger.info(message, *args)
            if uvicorn_logger is not self.logger:
                uvicorn_logger.info(message, *args)
            return
        message = (
            "[OpenRouterGateway] Usage (%s): input=%s output=%s reasoning=%s "
            "cache_read=%s cache_write=%s total=%s cost=%s"
        )
        args = (
            phase,
            usage.get("input_tokens", 0),
            usage.get("output_tokens", 0),
            usage.get("reasoning_tokens", 0),
            usage.get("cache_read_tokens", 0),
            usage.get("cache_write_tokens", 0),
            usage.get("total_tokens", 0),
            usage.get("cost", 0.0),
        )
        self.logger.info(message, *args)
        if uvicorn_logger is not self.logger:
            uvicorn_logger.info(message, *args)

    def _set_last_error(self, error: LLMError | None) -> None:
        self._response.error = error

    def get_last_error(self) -> LLMError | None:
        return (
            self._response.error if isinstance(self._response.error, LLMError) else None
        )

    def get_last_request_lifecycle(self) -> LLMRequestLifecycle | None:
        return self._response.lifecycle

    def get_capabilities(self) -> LLMProviderCapabilities:
        """Return OpenRouter Chat Completions capability metadata."""

        return LLMProviderCapabilities(
            provider=self.provider,
            model=str(getattr(self.model_config, "model", "") or ""),
            native_tools=True,
            streaming=bool(getattr(self.model_config, "streaming_enabled", True)),
            reasoning=bool(
                getattr(self.model_config, "reasoning_enabled", False)
                or self.model_config.get_reasoning_config()
            ),
            vision=self.supports_vision(),
            max_context_tokens=getattr(
                self.model_config,
                "max_context_window_tokens",
                None,
            ),
            max_output_tokens=getattr(self.model_config, "max_output_tokens", None),
            provider_data={
                "api": "chat_completions",
                "base_url": self.base_url,
            },
        )

    def _apply_reasoning_request_params(
        self,
        request_params: dict[str, Any],
        reasoning_config: dict[str, Any],
    ) -> None:
        """Apply the provider-specific reasoning payload to a request."""
        request_params["reasoning"] = reasoning_config

    def _uses_direct_reasoning_transport(
        self,
        reasoning_config: dict[str, Any] | None,
    ) -> bool:
        """Return whether reasoning requires the direct HTTP transport."""
        return bool(reasoning_config)

    async def prepare_request(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool | None = None,
        **kwargs: Any,
    ) -> LLMPreparedRequest:
        """Prepare the OpenRouter request without sending it."""
        return await self._prepare_chat_request(
            messages,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            stream=stream,
            **kwargs,
        )

    async def _prepare_chat_request(
        self,
        messages: list[dict[str, Any]],
        *,
        max_output_tokens: int | None,
        temperature: float | None,
        stream: bool | None,
        **kwargs: Any,
    ) -> LLMPreparedRequest:
        """Prepare vision and chat messages for all compatible endpoints."""
        legacy_max_tokens = kwargs.pop("max_tokens", None)
        if max_output_tokens is None and legacy_max_tokens is not None:
            max_output_tokens = legacy_max_tokens

        use_streaming = (
            stream if stream is not None else self.model_config.streaming_enabled
        )
        processed_messages = await self._process_messages_for_vision(messages)
        processed_messages = self._clean_conversation_format(processed_messages)
        reasoning_config = self.model_config.get_reasoning_config()

        request_params: dict[str, Any] = {
            "model": self.model_config.model,
            "messages": processed_messages,
            "max_tokens": max_output_tokens or self.model_config.max_output_tokens,
            "temperature": temperature
            if temperature is not None
            else self.model_config.temperature,
            "stream": use_streaming,
            "extra_headers": self.extra_headers,
            **kwargs,
        }
        if use_streaming:
            raw_stream_options = request_params.get("stream_options")
            stream_options = (
                dict(raw_stream_options) if isinstance(raw_stream_options, dict) else {}
            )
            stream_options["include_usage"] = True
            request_params["stream_options"] = stream_options
        if reasoning_config:
            self._apply_reasoning_request_params(
                request_params,
                reasoning_config
                if isinstance(reasoning_config, dict)
                else {"enabled": True},
            )

        request_params = {
            key: value for key, value in request_params.items() if value is not None
        }
        body = {
            key: value
            for key, value in request_params.items()
            if key != "extra_headers"
        }
        direct_reasoning_transport = self._uses_direct_reasoning_transport(
            reasoning_config
        )
        if direct_reasoning_transport and getattr(
            self.model_config, "debug_upstream", False
        ):
            body["debug"] = {"echo_upstream_body": True}
        transport = (
            "http_sse"
            if direct_reasoning_transport and use_streaming
            else "http"
            if direct_reasoning_transport
            else "sdk_stream"
            if use_streaming
            else "sdk"
        )
        return LLMPreparedRequest(
            provider=self.provider,
            model=str(self.model_config.model),
            protocol="openai_chat_completions",
            route=f"{self.provider}.chat_completions",
            body=body,
            transport=transport,
            headers=dict(request_params.get("extra_headers") or {}),
            capabilities=self.get_capabilities(),
            diagnostics={
                "message_count": len(messages),
                "processed_message_count": len(processed_messages),
                "stream": bool(use_streaming),
                "reasoning_transport": bool(reasoning_config),
            },
            provider_data={"base_url": self.base_url},
        )

    def _start_request_lifecycle(
        self,
        *,
        stream: bool,
        messages: list[dict[str, Any]],
    ) -> None:
        now = time.time()
        self._response.lifecycle = LLMRequestLifecycle(
            request_id=f"{self.provider}-{uuid4().hex}",
            provider=self.provider,
            model=getattr(self.model_config, "model", ""),
            status=ProviderRequestStatus.RUNNING,
            stream=stream,
            transport="sdk",
            started_at=now,
            last_event_at=now,
            provider_data={"message_count": len(messages), "base_url": self.base_url},
        )

    def _update_request_lifecycle(
        self,
        *,
        status: ProviderRequestStatus,
        finish_reason: FinishReason | None = None,
        error: LLMError | None = None,
        event_type: str | None = None,
        provider_response_id: str | None = None,
    ) -> None:
        lifecycle = self._response.lifecycle
        if lifecycle is None:
            return
        lifecycle.advance(
            status,
            finish_reason=finish_reason,
            error=error,
            event_type=event_type,
            provider_response_id=provider_response_id,
        )

    def _finish_request_lifecycle_from_state(self) -> None:
        lifecycle = self._response.lifecycle
        if lifecycle is None:
            return
        lifecycle.finish(
            error=self.get_last_error(),
            finish_reason=self.get_last_finish_reason(),
        )

    def _set_last_finish_reason(self, finish_reason: Any) -> FinishReason:
        self._response.finish_reason = normalize_finish_reason(finish_reason)
        return self._response.finish_reason

    def get_last_finish_reason(self) -> FinishReason:
        return self._response.finish_reason

    def _append_reasoning(self, text: Any) -> None:
        if isinstance(text, str) and text:
            self._response.reasoning += text

    def get_last_reasoning(self) -> str:
        return self._response.reasoning

    @staticmethod
    def _describe_unexpected_error(
        exc: BaseException,
    ) -> tuple[str, ErrorCategory | None]:
        """Describe an unexpected exception and classify transport failures by type.

        Upstream disconnects mid-stream often raise httpx/asyncio exceptions with
        an empty ``str()``, which text-based categorization treats as a
        non-retryable runtime error.
        """
        detail = str(exc).strip() or type(exc).__name__
        message = f"Unexpected error communicating with OpenRouter - {detail}"
        if isinstance(
            exc,
            (httpx.TimeoutException, sdk_httpx.TimeoutException, asyncio.TimeoutError),
        ):
            return message, ErrorCategory.TIMEOUT
        if isinstance(exc, (httpx.TransportError, sdk_httpx.TransportError)):
            return message, ErrorCategory.NETWORK
        return message, None

    def _error(
        self,
        message: str,
        *,
        category: ErrorCategory | None = None,
        finish_reason: FinishReason = FinishReason.ERROR,
        provider_data: dict[str, Any] | None = None,
    ) -> LLMError:
        return build_llm_error(
            message=message,
            provider=self.provider,
            model=self.model_config.model,
            finish_reason=finish_reason,
            category=category,
            provider_data=provider_data,
        )

    def _fail(self, error: LLMError) -> NoReturn:
        """Settle once and release every incomplete call before surfacing a failure."""
        if self._tool_calls.has_open() or self._tool_calls.has_pending():
            # An eager read might have started before the provider failed.
            error.provider_data["tool_call_started"] = True
        if self._response.provider_data.get("generation_started"):
            error.provider_data["generation_started"] = True
        self._tool_calls.discard()
        self._set_last_error(error)
        self._set_last_finish_reason(error.finish_reason or FinishReason.ERROR)
        self._finish_request_lifecycle_from_state()
        raise LLMProviderError(error)

    def _provider_error(
        self,
        body: Any,
        *,
        status: int | None = None,
        headers: Any = None,
    ) -> NoReturn:
        """Handle both an HTTP status error and an error inside HTTP 200."""
        self._fail(
            openrouter_error(
                body,
                provider=self.provider,
                model=self.model_config.model,
                status=status,
                headers=headers,
            )
        )

    def _raise_stream_timeout(
        self,
        exc: Exception,
        *,
        phase: str,
        chunk_timeout_seconds: float | None,
        total_timeout_seconds: float | None,
    ) -> NoReturn:
        """Record a typed failure for an explicitly configured watchdog."""
        data: dict[str, Any] = {"phase": phase}
        if chunk_timeout_seconds is not None:
            data["chunk_timeout_seconds"] = chunk_timeout_seconds
        if total_timeout_seconds is not None:
            data["total_timeout_seconds"] = total_timeout_seconds
        self._fail(
            self._error(
                f"{phase} stalled for {self.model_config.model}: {exc}",
                category=ErrorCategory.TIMEOUT,
                provider_data=data,
            )
        )

    def _malformed_tool_call(self) -> NoReturn:
        """Reject ambiguous or truncated arguments before handing a call to Engine."""
        self._fail(
            self._error(
                "Provider returned malformed tool calls",
                category=ErrorCategory.RUNTIME,
                provider_data={"tool_call_started": True},
            )
        )

    def _store_tool_call(self, tool_call: Any) -> None:
        """Record a complete non-streaming tool group."""
        calls = tool_call if isinstance(tool_call, (list, tuple)) else [tool_call]
        for raw in calls:
            payload = self._to_dict(raw)
            function = self._to_dict(payload.get("function"))
            if not self._tool_calls.add(
                {
                    "item_id": payload.get("id"),
                    "call_id": payload.get("id"),
                    "name": function.get("name"),
                    "arguments": function.get("arguments") or "",
                }
            ):
                self._malformed_tool_call()
        self._set_last_finish_reason(FinishReason.TOOL_CALLS)

    def _record_tool_call_delta(self, tool_calls_delta: Any) -> None:
        """Assemble split calls by index without combining conflicting IDs."""
        if not tool_calls_delta:
            return
        calls = (
            tool_calls_delta
            if isinstance(tool_calls_delta, (list, tuple))
            else [tool_calls_delta]
        )
        indices = self._response.provider_data.setdefault("tool_indices", {})
        for offset, raw in enumerate(calls):
            payload = self._to_dict(raw)
            index = payload.get("index")
            if index is None:
                index = offset
            if not isinstance(index, int) or index < 0:
                self._malformed_tool_call()
            function = self._to_dict(payload.get("function"))
            call_id, name = payload.get("id"), function.get("name")
            if index in indices:
                prior_id, prior_name = indices[index]
                if (
                    not self._tool_calls.is_open(index)
                    or (call_id and prior_id and call_id != prior_id)
                    or (name and prior_name and name != prior_name)
                ):
                    self._malformed_tool_call()
                call_id, name = call_id or prior_id, name or prior_name
            indices[index] = (call_id, name)
            self._tool_calls.close_completed_open_before(index)
            self._tool_calls.open_call(index, call_id=call_id, name=name)
            self._tool_calls.append_arguments(index, function.get("arguments"))

    def _settle_tool_calls(self, calls: Any) -> None:
        """Require one runnable JSON object for every call the provider started."""
        if calls:
            self._store_tool_call(calls)
            expected = len(calls) if isinstance(calls, (list, tuple)) else 1
        else:
            expected = len(self._response.provider_data.get("tool_indices", {}))
            self._tool_calls.close_all()
        pending = self._tool_calls.snapshot()
        if not pending or len(pending) != expected:
            self._malformed_tool_call()
        for call in pending:
            try:
                arguments = json.loads(call["arguments"] or "{}")
            except (TypeError, ValueError):
                self._malformed_tool_call()
            if not isinstance(arguments, dict):
                self._malformed_tool_call()
        self._set_last_finish_reason(FinishReason.TOOL_CALLS)

    def _extract_generation_id_from_headers(self, headers: Any) -> str | None:
        """Extract OpenRouter generation id from response headers."""
        if headers is None:
            return None
        key_candidates = {
            "x-openrouter-generation-id",
            "openrouter-generation-id",
            "x-generation-id",
            "generation-id",
        }
        getter = getattr(headers, "get", None)
        if callable(getter):
            for key in key_candidates:
                for probe in (key, key.upper(), key.title()):
                    raw_value = getter(probe)
                    if isinstance(raw_value, str) and raw_value.strip():
                        return raw_value.strip()
        return None

    def _extract_generation_id_from_chunk(self, data: Any) -> str | None:
        """Extract OpenRouter generation id from streamed chunk payload."""
        payload = self._to_dict(data)
        if not payload:
            return None
        for key in ("generation_id", "generationID", "id"):
            raw_value = payload.get(key)
            if not isinstance(raw_value, str):
                continue
            value = raw_value.strip()
            if value.startswith("gen-"):
                return value
        metadata = self._to_dict(payload.get("metadata"))
        raw_meta_generation = metadata.get("generation_id")
        if isinstance(raw_meta_generation, str):
            value = raw_meta_generation.strip()
            if value.startswith("gen-"):
                return value
        return None

    def _usage_from_generation_payload(self, payload: Any) -> dict[str, Any]:
        """Normalize usage payload from OpenRouter GET /generation response."""
        root = self._to_dict(payload)
        data = self._to_dict(root.get("data"))
        if not data:
            return {}

        input_tokens = self._to_int(
            data.get("tokens_prompt") or data.get("native_tokens_prompt")
        )
        output_tokens = self._to_int(
            data.get("tokens_completion") or data.get("native_tokens_completion")
        )
        reasoning_tokens = self._to_int(data.get("native_tokens_reasoning"))
        cache_read_tokens = self._to_int(data.get("native_tokens_cached"))
        total_tokens = self._to_int(data.get("total_tokens"))
        if total_tokens <= 0:
            total_tokens = input_tokens + output_tokens

        raw_cost = data.get("usage")
        if raw_cost is None:
            raw_cost = data.get("total_cost")

        usage_payload = {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "reasoning_tokens": reasoning_tokens,
            "input_cache_read_tokens": cache_read_tokens,
            "input_cache_write_tokens": 0,
            "total_tokens": total_tokens,
            "cost": raw_cost,
        }
        has_signal = (
            input_tokens > 0
            or output_tokens > 0
            or reasoning_tokens > 0
            or cache_read_tokens > 0
            or total_tokens > 0
            or raw_cost is not None
        )
        return usage_payload if has_signal else {}

    async def _recover_usage_from_generation(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        generation_id: str | None,
        phase: str,
    ) -> bool:
        """Recover usage metadata after intentional early stream interruption."""
        generation = (
            generation_id.strip()
            if isinstance(generation_id, str) and generation_id.strip()
            else ""
        )
        if not generation:
            self.logger.info(
                "Usage recovery skipped (%s): missing generation id",
                phase,
            )
            return False

        authorization = headers.get("Authorization", "")
        if not isinstance(authorization, str) or not authorization.strip():
            self.logger.info(
                "Usage recovery skipped (%s): missing authorization",
                phase,
            )
            return False

        request_headers = {"Authorization": authorization.strip()}
        for header_name in ("HTTP-Referer", "X-Title"):
            header_value = headers.get(header_name)
            if isinstance(header_value, str) and header_value.strip():
                request_headers[header_name] = header_value.strip()

        endpoint = f"{self.base_url}/generation"
        for attempt in (1, 2):
            try:
                timeout = httpx.Timeout(0.25, connect=0.1, read=0.2, write=0.1)
                response = await client.get(
                    endpoint,
                    headers=request_headers,
                    params={"id": generation},
                    timeout=timeout,
                )
            except Exception as exc:
                self.logger.debug(
                    "Usage lookup failed (%s attempt=%s generation=%s): %s",
                    phase,
                    attempt,
                    generation,
                    exc,
                    exc_info=True,
                )
                if attempt == 1:
                    await asyncio.sleep(0.05)
                continue

            if response.status_code != 200:
                self.logger.debug(
                    "Usage not ready (%s attempt=%s generation=%s status=%s)",
                    phase,
                    attempt,
                    generation,
                    response.status_code,
                )
                if attempt == 1:
                    await asyncio.sleep(0.05)
                continue

            try:
                payload = response.json() if response.content else {}
            except Exception as exc:
                self.logger.debug(
                    "Invalid usage JSON (%s attempt=%s generation=%s): %s",
                    phase,
                    attempt,
                    generation,
                    exc,
                    exc_info=True,
                )
                if attempt == 1:
                    await asyncio.sleep(0.05)
                continue
            usage_payload = self._usage_from_generation_payload(payload)
            if usage_payload:
                self._set_last_usage(usage_payload)
                if self._response.usage:
                    self._log_last_usage(f"{phase}-recovered")
                    return True

            if attempt == 1:
                await asyncio.sleep(0.05)

        self.logger.info(
            "[OpenRouterGateway] Usage recovery unavailable (%s generation=%s)",
            phase,
            generation,
        )
        return False

    async def _encode_image(self, image_path: str) -> str | None:
        """Encodes an image file to a base64 data URI."""
        if not os.path.exists(image_path):
            self.logger.error(f"Image path does not exist: {image_path}")
            return None
        try:
            logger.debug(f"Encoding image from path: {image_path}")
            with PILImage.open(image_path) as img:
                max_size = (1024, 1024)  # Configurable?
                resampling_namespace = getattr(PILImage, "Resampling", PILImage)
                img.thumbnail(
                    max_size,
                    getattr(
                        PILImage, "LANCZOS", getattr(resampling_namespace, "LANCZOS")
                    ),
                )
                if img.mode != "RGB":
                    img = img.convert("RGB")
                buffer = io.BytesIO()
                img.save(buffer, format="JPEG")  # Use JPEG for efficiency
                image_bytes = buffer.getvalue()

            base64_image = base64.b64encode(image_bytes).decode("utf-8")
            data_uri = f"data:image/jpeg;base64,{base64_image}"
            self.logger.debug(f"Encoded image to data URI (length: {len(data_uri)})")
            return data_uri
        except FileNotFoundError:
            self.logger.error(f"Image file not found during encoding: {image_path}")
            return None
        except Exception as e:
            self.logger.error(f"Error encoding image {image_path}: {e}", exc_info=True)
            return None

    async def _process_messages_for_vision(
        self, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Processes messages to encode images specified by 'image_path'."""
        processed_messages = []
        for message in messages:
            if isinstance(message.get("content"), list):
                new_content = []
                content_changed = False
                for item in message["content"]:
                    if (
                        isinstance(item, dict)
                        and item.get("type") == "image_url"
                        and "image_path" in item
                    ):
                        image_path = item["image_path"]
                        data_uri = await self._encode_image(image_path)
                        if data_uri:
                            # Replace item with OpenAI format
                            new_content.append(
                                {"type": "image_url", "image_url": {"url": data_uri}}
                            )
                        else:
                            # Failed to encode (e.g. file deleted): never send the
                            # raw image_path part, providers reject it.
                            new_content.append(
                                {
                                    "type": "text",
                                    "text": (
                                        f"[Error: Could not load image at {image_path}]"
                                    ),
                                }
                            )
                        content_changed = True
                    else:
                        # Keep other content parts as is
                        new_content.append(item)

                if content_changed:
                    processed_messages.append({**message, "content": new_content})
                else:
                    # No image processed, keep original message
                    processed_messages.append(message)
            else:
                # Not a list content, keep message as is
                processed_messages.append(message)
        return processed_messages

    def _contains_penguin_action_tags(self, content: str) -> bool:
        """
        Detect complete Penguin action tags using the parser's vocabulary.
        """
        try:
            # Import here to avoid circular imports
            import re

            from penguin.utils.parser import ActionType

            # Generate pattern from ActionType enum (exactly like parser.py does)
            action_tag_pattern = "|".join(
                [action_type.value for action_type in ActionType]
            )
            # Require a complete tag pair.
            action_tag_regex = f"<({action_tag_pattern})>.*?</\\1>"

            return bool(re.search(action_tag_regex, content, re.DOTALL | re.IGNORECASE))
        except ImportError:
            # Fallback to basic check if import fails
            return any(
                f"<{tag}>" in content.lower() and f"</{tag}>" in content.lower()
                for tag in ["execute", "search", "memory_search"]
            )

    def _clean_conversation_format(
        self, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """
        Prepare the conversation for the OpenAI SDK.

        Preserve valid tool continuity for OpenRouter while repairing obviously
        malformed tool context that can trigger SDK validation errors.
        """
        reformatted_messages = []
        available_tool_call_ids: set[str] = set()

        def _following_tool_result_ids(start_index: int) -> set[str]:
            result_ids: set[str] = set()
            cursor = start_index
            while cursor < len(messages) and messages[cursor].get("role") == "tool":
                tool_call_id = str(messages[cursor].get("tool_call_id") or "").strip()
                if tool_call_id:
                    result_ids.add(tool_call_id)
                cursor += 1
            return result_ids

        def _tool_call_from_tool_message(
            tool_message: dict[str, Any],
        ) -> dict[str, Any] | None:
            tool_call_id = str(tool_message.get("tool_call_id") or "").strip()
            name = str(
                tool_message.get("name") or tool_message.get("action_type") or ""
            ).strip()
            if not tool_call_id or not name:
                return None
            arguments = tool_message.get("tool_arguments")
            if not isinstance(arguments, str) or not arguments.strip():
                arguments = "{}"
            return {
                "id": tool_call_id,
                "type": "function",
                "function": {"name": name, "arguments": arguments},
            }

        for index, message in enumerate(messages):
            reformatted_message = message.copy()

            # Handle content field
            if isinstance(message.get("content"), str):
                content = message["content"]

                # Remove orphaned references that can trigger validation.
                if "call_" in content and ("tool_calls" not in message):
                    # Replace call_id references with plain text to avoid SDK validation
                    import re

                    # Match call ids only: a standalone ``call_`` token whose
                    # tail has a digit. Identifiers in code or prose such as
                    # ``call_api`` or ``function_call_handler`` are left alone.
                    content = re.sub(
                        r"(?<![A-Za-z0-9_])call_(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]+",
                        "[tool-call-reference]",
                        content,
                    )
                    self.logger.debug("Reformatted tool call references in message")

                reformatted_message["content"] = content

            if message.get("role") == "assistant" and "tool_calls" in message:
                tool_calls = message.get("tool_calls")
                if not isinstance(tool_calls, list):
                    tool_calls = []
                valid_tool_calls = bool(tool_calls) and all(
                    isinstance(tool_call, dict)
                    and isinstance(tool_call.get("function"), dict)
                    and str(tool_call.get("id") or "").strip()
                    and str(tool_call.get("function", {}).get("name") or "").strip()
                    for tool_call in tool_calls
                )
                tool_call_ids = {
                    str(tool_call.get("id") or "").strip()
                    for tool_call in tool_calls
                    if isinstance(tool_call, dict)
                }
                unique_tool_call_ids = len(tool_call_ids) == len(tool_calls)
                following_tool_ids = _following_tool_result_ids(index + 1)
                if (
                    valid_tool_calls
                    and unique_tool_call_ids
                    and tool_call_ids.issubset(following_tool_ids)
                ):
                    self.logger.debug(
                        "Preserving assistant tool_calls for OpenRouter continuity"
                    )
                    reformatted_message = {
                        "role": "assistant",
                        "content": message.get("content", ""),
                        "tool_calls": tool_calls,
                    }
                    for key, value in message.items():
                        if key not in ["role", "content", "tool_calls"]:
                            reformatted_message[key] = value
                    available_tool_call_ids.update(tool_call_ids)
                else:
                    self.logger.debug(
                        "Flattening orphaned or malformed assistant tool calls"
                    )
                    reformatted_message = {
                        "role": "assistant",
                        "content": message.get("content", ""),
                    }
                    for key, value in message.items():
                        if key not in ["role", "content", "tool_calls"]:
                            reformatted_message[key] = value

            elif message.get("role") == "tool":
                tool_call_id = str(message.get("tool_call_id") or "").strip()
                if tool_call_id and tool_call_id in available_tool_call_ids:
                    self.logger.debug("Preserving OpenRouter tool message and call ID")
                    reformatted_message = {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "content": message.get("content", ""),
                    }
                    available_tool_call_ids.discard(tool_call_id)
                elif tool_call_id:
                    from penguin.tools.async_tool_bridge import (
                        format_chat_completions_late_notification,
                        is_late_async_tool_message,
                    )

                    if is_late_async_tool_message(message):
                        reformatted_message = format_chat_completions_late_notification(
                            message
                        )
                    else:
                        synthesized_tool_call = _tool_call_from_tool_message(message)
                        if synthesized_tool_call:
                            self.logger.debug(
                                "Reconstructing an orphaned OpenRouter tool call"
                            )
                            reformatted_messages.append(
                                {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [synthesized_tool_call],
                                }
                            )
                            reformatted_message = {
                                "role": "tool",
                                "tool_call_id": tool_call_id,
                                "content": message.get("content", ""),
                            }
                        else:
                            self.logger.debug(
                                "Flattening tool message without replay metadata"
                            )
                            reformatted_message = {
                                "role": "user",
                                "content": message.get("content", ""),
                            }
                else:
                    self.logger.debug(
                        "Flattening malformed tool message without tool_call_id"
                    )
                    reformatted_message = {
                        "role": "user",
                        "content": message.get("content", ""),
                    }
                    for key, value in message.items():
                        if key not in ["role", "content", "tool_call_id"]:
                            reformatted_message[key] = value

            reformatted_messages.append(reformatted_message)

        self.logger.debug("Processed %d messages for OpenRouter", len(messages))
        return reformatted_messages

    @scoped_request
    async def get_response(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool | None = None,
        stream_callback: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> str:
        """Dispatch one attempt, sharing the wire contract across both transports.

        A provider failure raises LLMProviderError. Cancellation propagates after
        the HTTP response is closed and all tool fragments have been discarded.
        """
        if stream is None:
            stream = self.model_config.streaming_enabled
        use_streaming = bool(stream and stream_callback is not None)
        self._start_request_lifecycle(stream=use_streaming, messages=messages)
        try:
            prepared = await self._prepare_chat_request(
                messages,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                stream=use_streaming,
                **kwargs,
            )
            lifecycle = self._response.lifecycle
            if lifecycle is not None:
                lifecycle.transport = prepared.transport
                lifecycle.request_payload_hash = prepared.request_payload_hash
            params = {**prepared.body, "extra_headers": prepared.headers}
            if prepared.transport in {"http", "http_sse"}:
                text = await self._direct_api_call_with_reasoning(
                    params, params["reasoning"], use_streaming, stream_callback
                )
            else:
                completion = await self.client.chat.completions.create(**params)
                if use_streaming:
                    try:
                        text = await self._consume_stream(
                            completion.__aiter__(), stream_callback, direct=False
                        )
                    finally:
                        # Early action interruption, watchdogs and cancellation
                        # can all leave a partially consumed SDK stream.
                        close = getattr(completion, "close", None)
                        if callable(close):
                            await close()
                else:
                    text = self._consume_completion(completion)
            if (
                not use_streaming
                and self._response.reasoning
                and not self.model_config.reasoning_exclude
            ):
                callback = adapt_stream_callback(stream_callback)
                if callback is not None:
                    await callback(self._response.reasoning, "reasoning")
        except asyncio.CancelledError:
            error = self._error(
                "Provider request cancelled", category=ErrorCategory.RUNTIME
            )
            self._set_last_error(error)
            self._set_last_finish_reason(FinishReason.ERROR)
            self._update_request_lifecycle(
                status=ProviderRequestStatus.CANCELLED,
                finish_reason=FinishReason.ERROR,
                error=error,
            )
            raise
        except LLMProviderError:
            raise
        except (APIConnectionError, APITimeoutError) as exc:
            detail, _ = self._describe_unexpected_error(exc.__cause__ or exc)
            category = (
                ErrorCategory.TIMEOUT
                if isinstance(exc, APITimeoutError)
                else ErrorCategory.NETWORK
            )
            self._fail(self._error(detail, category=category))
        except APIError as exc:
            self._provider_error(
                exc.body,
                status=getattr(exc, "status_code", None),
                headers=getattr(getattr(exc, "response", None), "headers", None),
            )
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._fail(
                self._error(
                    "Malformed provider response",
                    category=ErrorCategory.NETWORK,
                )
            )
        except Exception as exc:
            message, category = self._describe_unexpected_error(exc)
            self._fail(self._error(message, category=category))
        self._finish_request_lifecycle_from_state()
        return text

    async def _direct_api_call_with_reasoning(
        self,
        request_params: dict[str, Any],
        reasoning_config: dict[str, Any],
        use_streaming: bool,
        stream_callback: Callable[..., Any] | None,
    ) -> str:
        """Send OpenRouter-specific reasoning fields without SDK translation."""
        params = {**request_params, "reasoning": reasoning_config}
        headers = {
            "Authorization": f"Bearer {self.client.api_key}",
            "Content-Type": "application/json",
            **params.pop("extra_headers", {}),
        }
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        client_context = (
            nullcontext(self._http_client)
            if self._http_client is not None
            else ConnectionPoolManager.get_instance().client_context(self.base_url)
        )
        async with client_context as client:
            if use_streaming:
                return await self._handle_streaming_response(
                    client, url, headers, params, stream_callback
                )
            response = await client.post(url, headers=headers, json=params)
            if response.status_code != 200:
                self._provider_error(
                    response.content,
                    status=response.status_code,
                    headers=response.headers,
                )
            return self._consume_completion(response.json())

    async def _handle_streaming_response(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        params: dict[str, Any],
        stream_callback: Callable[..., Any] | None,
    ) -> str:
        """Close the direct response before optional interrupted usage lookup."""
        async with client.stream(
            "POST", url, headers=headers, json={**params, "stream": True}
        ) as response:
            if response.status_code != 200:
                self._provider_error(
                    await response.aread(),
                    status=response.status_code,
                    headers=response.headers,
                )
            generation_id = self._extract_generation_id_from_headers(response.headers)
            text = await self._consume_stream(
                self._direct_chunks(response), stream_callback, direct=True
            )
        if (
            self._response.provider_data.get("action_interrupt")
            and not self._response.usage
        ):
            generation_id = (
                self._response.provider_data.get("generation_id") or generation_id
            )
            await self._recover_usage_from_generation(
                client, headers, generation_id, "direct-stream-action"
            )
        return text

    @staticmethod
    async def _direct_chunks(response: httpx.Response) -> AsyncIterator[Any]:
        """Only data events advance the idle watchdog. Comments are keepalives."""
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                yield _DONE
                return
            if payload:
                yield json.loads(payload)

    def _read_choice(self, data: dict[str, Any], *, stream: bool) -> dict[str, Any]:
        """Normalize SDK or raw JSON metadata, including usage-only chunks."""
        self._set_last_usage(data.get("usage"))
        self._update_request_lifecycle(
            status=ProviderRequestStatus.STREAMING
            if stream
            else ProviderRequestStatus.RUNNING,
            event_type="chunk" if stream else "completion",
            provider_response_id=data.get("id"),
        )
        if data.get("error") is not None:
            self._provider_error(data)
        choices = data.get("choices")
        if not choices:
            if stream and data.get("usage") is not None:
                return {}
            self._fail(
                self._error(
                    "Provider response missing choices", category=ErrorCategory.NETWORK
                )
            )
        choice = self._to_dict(choices[0])
        if choice.get("error") is not None:
            self._provider_error(choice)
        if normalize_finish_reason(choice.get("finish_reason")) is FinishReason.ERROR:
            self._provider_error({"message": "Provider reported a failed completion"})
        return choice

    def _end_response(
        self,
        text: str,
        *,
        saw_terminal: bool,
        details: ReasoningDetails,
        calls: Any = None,
    ) -> str:
        """Never release partial tools, including at a token limit or filter."""
        pending = (
            bool(calls) or self._tool_calls.has_open() or self._tool_calls.has_pending()
        )
        reason = self.get_last_finish_reason()
        end = classify_stream_end(
            saw_terminal=saw_terminal,
            pending_tool=pending,
            has_text=bool(text.strip()),
            stopped_early=reason,
        )
        if end is StreamEnd.INCOMPLETE:
            state = stream_output_state(pending_tool=pending, has_text=bool(text))
            self._fail(
                self._error(
                    "OpenRouter stream ended before finish_reason or [DONE] "
                    f"(output_state={state})",
                    category=ErrorCategory.NETWORK,
                )
            )
        if end in {StreamEnd.TRUNCATED, StreamEnd.FILTERED}:
            if pending or not text.strip():
                message = (
                    "Response truncated at the output token limit"
                    if end is StreamEnd.TRUNCATED
                    else "Response stopped by the provider's content filter"
                )
                self._fail(
                    self._error(
                        message,
                        category=ErrorCategory.BAD_REQUEST,
                        finish_reason=reason,
                        provider_data={"tool_call_started": pending},
                    )
                )
        elif end is StreamEnd.TOOL_CALLS:
            self._settle_tool_calls(calls)
        elif reason is FinishReason.TOOL_CALLS:
            self._fail(self._error("Provider omitted the requested tool calls"))
        blocks = details.ordered()
        if blocks:
            self._response.provider_data["reasoning_details"] = blocks
        return text

    def _consume_completion(self, completion: Any) -> str:
        """Normalize an OpenAI-compatible non-streaming response."""
        choice = self._read_choice(self._to_dict(completion), stream=False)
        message = self._to_dict(choice.get("message"))
        if not message:
            self._fail(
                self._error(
                    "Provider response missing message", category=ErrorCategory.NETWORK
                )
            )
        self._set_last_finish_reason(choice.get("finish_reason") or FinishReason.STOP)
        if self._response.lifecycle is not None:
            self._response.lifecycle.terminal_event = "completion"
        self._append_reasoning(
            message.get("reasoning") or message.get("reasoning_content")
        )
        details = ReasoningDetails()
        details.add(message.get("reasoning_details"))
        return self._end_response(
            message.get("content") or "",
            saw_terminal=True,
            details=details,
            calls=message.get("tool_calls"),
        )

    async def _consume_stream(
        self,
        iterator: AsyncIterator[Any],
        stream_callback: Callable[..., Any] | None,
        *,
        direct: bool,
    ) -> str:
        """Consume SDK objects and direct SSE with identical finish semantics."""
        callback = adapt_stream_callback(stream_callback)
        phase = "OpenRouter direct stream" if direct else "OpenRouter SDK stream"
        chunk_timeout = self._stream_chunk_timeout_seconds()
        total_timeout = self._stream_total_timeout_seconds()
        started = asyncio.get_running_loop().time()
        details = ReasoningDetails()
        text = ""
        finished = False
        done = False
        while True:
            try:
                raw = await self._next_stream_item(
                    iterator,
                    wait_timeout=chunk_timeout,
                    total_timeout=total_timeout,
                    started_at=started,
                    phase=phase,
                )
            except StopAsyncIteration:
                break
            except (asyncio.TimeoutError, TimeoutError) as exc:
                self._raise_stream_timeout(
                    exc,
                    phase=phase,
                    chunk_timeout_seconds=chunk_timeout,
                    total_timeout_seconds=total_timeout,
                )
            if raw is _DONE:
                done = True
                break
            data = self._to_dict(raw)
            if direct:
                generation_id = self._extract_generation_id_from_chunk(data)
                if generation_id:
                    self._response.provider_data["generation_id"] = generation_id
            choice = self._read_choice(data, stream=True)
            if finished:
                # OpenRouter's usage event can repeat the previous finish reason.
                continue
            delta = self._to_dict(choice.get("delta"))
            reason = choice.get("finish_reason")
            if reason:
                self._set_last_finish_reason(reason)
                finished = True
                if self._response.lifecycle is not None:
                    self._response.lifecycle.terminal_event = "finish_reason"
            reasoning = delta.get("reasoning") or delta.get("reasoning_content")
            content = delta.get("content")
            fragments = delta.get("reasoning_details")
            if reasoning or content or fragments or delta.get("tool_calls"):
                self._response.provider_data["generation_started"] = True
            details.add(fragments)
            self._record_tool_call_delta(delta.get("tool_calls"))
            if isinstance(reasoning, str) and reasoning:
                self._append_reasoning(reasoning)
                if callback is not None:
                    await callback(reasoning, "reasoning")
            if isinstance(content, str) and content:
                text += content
                self._telemetry["streamed_bytes"] += len(content.encode("utf-8"))
                if callback is not None:
                    await callback(content, "assistant")
                if (
                    not finished
                    and not self._response.tools_enabled
                    and getattr(self.model_config, "interrupt_on_action", False)
                    and self._contains_penguin_action_tags(text)
                ):
                    from penguin.utils.parser import strip_incomplete_action_tags

                    self._telemetry["interrupts"] += 1
                    self._response.provider_data["action_interrupt"] = True
                    self._set_last_finish_reason(FinishReason.STOP)
                    text = strip_incomplete_action_tags(text)
                    if self._response.lifecycle is not None:
                        self._response.lifecycle.terminal_event = "action_interrupt"
                    finished = done = True
                    break
        # The SDK consumes [DONE] internally. Direct SSE must see both markers.
        return self._end_response(
            text,
            saw_terminal=finished and (not direct or done),
            details=details,
        )

    def get_telemetry(self) -> dict[str, Any]:
        """Return simple telemetry counters for diagnostics."""
        try:
            return dict(self._telemetry)
        except Exception:
            return {"interrupts": 0, "streamed_bytes": 0}

    def get_last_usage(self) -> dict[str, Any]:
        """Return normalized usage/cost from the latest request."""
        if not isinstance(self._response.usage, dict):
            return {}
        return dict(self._response.usage)

    def has_pending_tool_call(self) -> bool:
        """Return whether a complete tool call is waiting to execute."""
        return self._tool_calls.has_pending()

    def get_and_clear_last_tool_call(self) -> dict[str, Any] | None:
        """Return the last complete tool call and clear tool-call state."""
        pending = self.get_and_clear_pending_tool_calls()
        return pending[-1] if pending else None

    def get_and_clear_pending_tool_calls(self) -> list[dict[str, Any]]:
        """Return all complete tool calls and clear tool-call state."""
        return self._tool_calls.drain()

    def count_tokens(self, content: str | list | dict) -> int:
        """
        Counts tokens using tiktoken, assuming GPT-4o encoding as per OpenRouter's norm.

        Args:
            content: Text string, a list of message dicts, or a single message dict.

        Returns:
            The number of tokens.
        """
        if not self.model_config.enable_token_counting:
            self.logger.debug("Token counting disabled in ModelConfig.")
            return 0

        model_for_counting = (
            "gpt-4o"  # Use OpenRouter's standard for normalized counting
        )
        try:
            encoding = tiktoken.encoding_for_model(model_for_counting)
        except Exception as e:
            self.logger.warning(
                "Falling back to cl100k_base for %s: %s", model_for_counting, e
            )
            try:
                encoding = tiktoken.get_encoding("cl100k_base")
            except Exception as fallback_e:
                self.logger.error(
                    "Using token estimate because cl100k_base failed: %s", fallback_e
                )
                return len(str(content)) // 4  # Very rough estimate

        num_tokens = 0
        if isinstance(content, str):
            num_tokens = len(encoding.encode(content))
        elif isinstance(content, list):  # Assume list of messages
            # Based on OpenAI cookbook examples for counting tokens for chat messages
            tokens_per_message = 3
            tokens_per_name = 1
            for message in content:
                num_tokens += tokens_per_message
                for key, value in message.items():
                    # Ensure value is a string before encoding
                    value_str = (
                        str(value) if not isinstance(value, (str, list)) else value
                    )  # Handle potential non-strings crudely

                    if isinstance(value_str, str):  # Encode strings
                        num_tokens += len(encoding.encode(value_str))
                    elif (
                        isinstance(value_str, list) and key == "content"
                    ):  # Handle multimodal content list
                        for item in value_str:
                            if isinstance(item, dict) and item.get("type") == "text":
                                num_tokens += len(encoding.encode(item.get("text", "")))
                            # Skip images until vision token counts are available.

                    if key == "name":  # If there's a name associated with the message
                        num_tokens += tokens_per_name
            num_tokens += (
                3  # Every reply is primed with <|im_start|>assistant<|im_sep|>
            )
        elif isinstance(content, dict):  # Assume single message dict
            # Simplified count for single dict, better to use list format
            num_tokens = len(
                encoding.encode(str(content))
            )  # Rough estimate for single dict
        else:
            self.logger.warning(
                "Using a token estimate for unsupported type %s", type(content)
            )
            num_tokens = len(encoding.encode(str(content)))

        return num_tokens

    def supports_system_messages(self) -> bool:
        """OpenRouter (via OpenAI SDK format) supports system messages."""
        return True

    def supports_vision(self) -> bool:
        """Check if the configured model likely supports vision based on ModelConfig."""
        # Rely on the determination made in ModelConfig
        return bool(self.model_config.vision_enabled)

    # --- Optional: Method to list models ---
    async def get_available_models(self) -> list[str]:
        """
        Fetches the list of available models from OpenRouter.

        Returns:
            A list of model ID strings. Returns empty list on failure.
        """
        try:
            models_response = await self.client.models.list()
            model_ids = [model.id for model in models_response.data]
            self.logger.info(f"Fetched {len(model_ids)} models from OpenRouter.")
            return model_ids
        except APIError as e:
            self.logger.error(
                f"Failed to list OpenRouter models (API Error): {e}", exc_info=True
            )
            return []
        except Exception as e:
            self.logger.error(
                f"Failed to list OpenRouter models (Unexpected Error): {e}",
                exc_info=True,
            )
            return []
