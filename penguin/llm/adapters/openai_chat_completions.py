"""Shared Chat Completions message preparation, response handling and lifecycle.

Subclasses select the provider URL, authorize requests and declare supported
reasoning fields. Neither transport imports a vendor adapter.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import os
import time
from abc import ABC, abstractmethod
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, NoReturn, Protocol
from uuid import uuid4

import httpx
import tiktoken
from openai import (
    APIConnectionError,
    APIError,
    APITimeoutError,
    AsyncOpenAI,
)
from PIL import Image as PILImage

from penguin.llm.api_client import ConnectionPoolManager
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
from penguin.llm.provider_transform import (
    build_llm_error,
    extract_retry_after_seconds,
    normalize_error_category,
    normalize_finish_reason,
)
from penguin.llm.tool_replay import repair_tool_replay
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

__all__ = ["OpenAIChatCompletionsAdapter"]

logger = logging.getLogger(__name__)
_DONE = object()


class _ReasoningDetails(Protocol):
    def add(self, blocks: Any) -> None: ...

    def ordered(self) -> list[dict[str, Any]]: ...


def _bound_sdk_client(
    base_url: str,
    *,
    api_key: str,
    headers: dict[str, str],
    transport: httpx.AsyncBaseTransport | None,
    bound_model: str | None = None,
) -> AsyncOpenAI:
    """Permit only the selected endpoint, model and provider's own credentials."""

    async def authorize(request: httpx.Request) -> None:
        # Validate after serialization so SDK extra_body cannot reroute a request.
        content = await request.aread()
        if (
            request.method == "POST"
            and str(request.url) == f"{base_url}/chat/completions"
        ):
            if bound_model and json.loads(content).get("model") != bound_model:
                raise ValueError("Request changed the authorized model.")
        elif request.method != "GET" or str(request.url) != f"{base_url}/models":
            raise ValueError("Request changed the authorized endpoint.")
        request.headers.clear()
        request.headers.update(
            {
                "Host": request.url.netloc.decode("ascii"),
                "Content-Type": "application/json",
                "Content-Length": str(len(content)),
                "Accept": "application/json",
                "User-Agent": "Penguin",
                **headers,
            }
        )

    return AsyncOpenAI(
        base_url=base_url,
        api_key=api_key,
        timeout=None,
        max_retries=0,
        http_client=httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            event_hooks={"request": [authorize]},
        ),
    )


class OpenAIChatCompletionsAdapter(RequestStateOwner, ABC):
    """Normalize SDK and HTTP streams into the same per-call result."""

    _display_name: str
    client: AsyncOpenAI

    def __init__(
        self,
        model_config: ModelConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.model_config = model_config
        self._http_client = http_client
        self.extra_headers: dict[str, str] = {}
        self.logger = logging.getLogger(type(self).__module__)
        self._telemetry: dict[str, Any] = {"interrupts": 0, "streamed_bytes": 0}

    @property
    @abstractmethod
    def provider(self) -> str:
        """Stable provider ID for the prepared request and its lifecycle."""

    def _new_reasoning_details(self) -> _ReasoningDetails | None:
        """Enable provider-specific replay blocks only on supported routes."""
        return None

    def _inspect_direct_chunk(self, data: dict[str, Any]) -> None:
        """Optionally collect a provider-specific lookup ID from a direct chunk."""

    async def _on_interrupted_stream(
        self, client: httpx.AsyncClient, headers: dict[str, str], response_headers: Any
    ) -> None:
        """Optional usage recovery once the interrupted response has closed."""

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
                "Invalid %s=%r; disabling provider stream watchdog",
                env_name,
                raw_value,
            )
            return None
        if not math.isfinite(parsed) or parsed <= 0:
            self.logger.warning(
                "Non-finite or non-positive %s=%r; disabling provider stream watchdog",
                env_name,
                raw_value,
            )
            return None
        return parsed

    def _stream_chunk_timeout_seconds(self) -> float | None:
        """Return the explicitly configured maximum wait for one stream chunk."""
        return self._stream_timeout_seconds(
            f"PENGUIN_{self.provider.upper()}_STREAM_CHUNK_TIMEOUT_SECONDS"
        )

    def _stream_total_timeout_seconds(self) -> float | None:
        """Return the explicitly configured maximum duration for one stream."""
        return self._stream_timeout_seconds(
            f"PENGUIN_{self.provider.upper()}_STREAM_TOTAL_TIMEOUT_SECONDS"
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

    def _set_last_error(self, error: LLMError | None) -> None:
        self._response.error = error

    def get_last_error(self) -> LLMError | None:
        return (
            self._response.error if isinstance(self._response.error, LLMError) else None
        )

    def get_last_request_lifecycle(self) -> LLMRequestLifecycle | None:
        return self._response.lifecycle

    def _request_headers(self, prepared: LLMPreparedRequest) -> dict[str, str]:
        """Keep endpoint-bound credentials out of SDK request logging."""
        return {}

    def get_capabilities(self) -> LLMProviderCapabilities:
        """Describe capabilities explicitly configured for this provider."""
        levels = self.model_config.supported_reasoning_levels
        return LLMProviderCapabilities(
            provider=self.provider,
            model=str(self.model_config.model),
            native_tools=bool(self.model_config.native_tools),
            streaming=bool(self.model_config.streaming_enabled),
            reasoning=bool(self.model_config.supports_reasoning),
            vision=bool(self.model_config.vision_enabled),
            reasoning_efforts=tuple(levels) if levels else None,
            max_context_tokens=self.model_config.max_context_window_tokens,
            max_output_tokens=self.model_config.max_output_tokens,
            provider_data={"api": "chat_completions", **self._endpoint_metadata()},
        )

    def _endpoint_metadata(self) -> dict[str, Any]:
        return {"base_url": self.base_url}

    def _apply_reasoning_request_params(
        self,
        request_params: dict[str, Any],
        reasoning_config: dict[str, Any],
    ) -> None:
        """Apply the SDK-native effort field when the model supports it."""
        if effort := reasoning_config.get("effort"):
            request_params["reasoning_effort"] = effort

    def _uses_direct_reasoning_transport(
        self,
        reasoning_config: dict[str, Any] | None,
    ) -> bool:
        return False

    async def prepare_request(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool | None = None,
        **kwargs: Any,
    ) -> LLMPreparedRequest:
        """Prepare a Chat Completions request without sending it."""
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
        processed = await self._process_messages_for_vision(messages)
        request = self.prepare_request_sync(
            processed,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            stream=stream,
            **kwargs,
        )
        request.diagnostics["message_count"] = len(messages)
        return request

    def prepare_request_sync(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool | None = None,
        **kwargs: Any,
    ) -> LLMPreparedRequest:
        """Format messages that already contain their image data, without I/O."""
        legacy_max_tokens = kwargs.pop("max_tokens", None)
        if max_output_tokens is None and legacy_max_tokens is not None:
            max_output_tokens = legacy_max_tokens

        use_streaming = (
            stream if stream is not None else self.model_config.streaming_enabled
        )
        processed_messages = self._clean_conversation_format(messages)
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
            url=f"{self.base_url.rstrip('/')}/chat/completions",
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
            provider_data=self._endpoint_metadata(),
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

    @classmethod
    def _describe_unexpected_error(
        cls,
        exc: BaseException,
    ) -> tuple[str, ErrorCategory | None]:
        """Describe an unexpected exception and classify transport failures by type.

        Upstream disconnects mid-stream often raise httpx/asyncio exceptions with
        an empty ``str()``, which text-based categorization treats as a
        non-retryable runtime error.
        """
        message = f"{cls._display_name} request failed ({type(exc).__name__})"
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
        """Classify provider errors without copying arbitrary upstream strings."""
        if isinstance(body, (str, bytes)):
            try:
                body = json.loads(body)
            except (UnicodeError, ValueError):
                body = {}
        error = self._to_dict(body)
        error = self._to_dict(error.get("error", error))
        code = error.get("code")
        if status is None and isinstance(code, (str, int)):
            if len(str(code)) == 3 and str(code).isascii() and str(code).isdigit():
                status = int(code)
        category = normalize_error_category(
            status_code=status,
            detail=f"{code} {error.get('type', '')} {error.get('message', '')}"[:4096],
        )
        self._fail(
            build_llm_error(
                message=f"{self._display_name} returned a provider error",
                provider=self.provider,
                model=self.model_config.model,
                status_code=status,
                finish_reason=FinishReason.ERROR,
                category=category,
                retry_after_seconds=extract_retry_after_seconds(headers),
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
        complete = []
        for raw in calls:
            payload = self._to_dict(raw)
            if payload.get("type") not in (None, "function"):
                self._malformed_tool_call()
            function = self._to_dict(payload.get("function"))
            complete.append(
                {
                    "call_id": payload.get("id"),
                    "name": function.get("name"),
                    "arguments": function.get("arguments"),
                }
            )
        try:
            self._tool_calls.add_complete_batch(complete)
        except (TypeError, ValueError):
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
        """Render repaired history as Chat Completions messages."""
        formatted = []
        for message in repair_tool_replay(messages):
            if message.get("role") != "tool":
                formatted.append(message)
            elif message.get("metadata", {}).get("async_tool_late_result"):
                from penguin.tools.async_tool_bridge import (
                    format_chat_completions_late_notification,
                )

                formatted.append(format_chat_completions_late_notification(message))
            else:
                formatted.append(
                    {
                        "role": "tool",
                        "tool_call_id": message["tool_call_id"],
                        "content": message["content"],
                    }
                )
        return formatted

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
            params = {**prepared.body, "extra_headers": self._request_headers(prepared)}
            if prepared.transport in {"http", "http_sse"}:
                text = await self._direct_api_call_with_reasoning(
                    params, params.get("reasoning", {}), use_streaming, stream_callback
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
        """Send provider-specific fields without SDK translation."""
        params = dict(request_params)
        if reasoning_config:
            params["reasoning"] = reasoning_config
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
            text = await self._consume_stream(
                self._direct_chunks(response), stream_callback, direct=True
            )
        if (
            self._response.provider_data.get("action_interrupt")
            and not self._response.usage
        ):
            await self._on_interrupted_stream(client, headers, response.headers)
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
        details: _ReasoningDetails | None,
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
                    f"{self._display_name} stream ended before finish_reason or [DONE] "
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
        blocks = details.ordered() if details is not None else None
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
        details = self._new_reasoning_details()
        if details is not None:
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
        route = "direct" if direct else "SDK"
        phase = f"{self._display_name} {route} stream"
        chunk_timeout = self._stream_chunk_timeout_seconds()
        total_timeout = self._stream_total_timeout_seconds()
        started = asyncio.get_running_loop().time()
        details = self._new_reasoning_details()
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
                self._inspect_direct_chunk(data)
            choice = self._read_choice(data, stream=True)
            if finished:
                # The usage event can repeat the previous finish reason.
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
            if details is not None:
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
        Estimate tokens with a consistent Chat Completions encoding.

        Args:
            content: Text string, a list of message dicts, or a single message dict.

        Returns:
            The number of tokens.
        """
        if not self.model_config.enable_token_counting:
            self.logger.debug("Token counting disabled in ModelConfig.")
            return 0

        model_for_counting = "gpt-4o"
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
        """Chat Completions supports system messages."""
        return True

    def supports_vision(self) -> bool:
        """Check if the configured model likely supports vision based on ModelConfig."""
        # Rely on the determination made in ModelConfig
        return bool(self.model_config.vision_enabled)

    async def get_available_models(self) -> list[str]:
        """Return model IDs or an empty list when listing is unavailable."""
        try:
            response = await self.client.models.list()
            return [model.id for model in response.data]
        except (APIError, httpx.HTTPError, sdk_httpx.HTTPError) as exc:
            self.logger.warning(
                "%s model listing failed (%s)", self.provider, type(exc).__name__
            )
            return []
