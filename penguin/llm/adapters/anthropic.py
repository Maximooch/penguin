import asyncio
import base64
import inspect
import json
import logging
import os
import time
import traceback
from functools import lru_cache
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Set, Union
from uuid import uuid4

import anthropic
import httpx
from anthropic import AsyncAnthropic

from penguin.constants import get_default_max_output_tokens
from penguin.tools.anthropic_async_tools import (
    ANTHROPIC_WAIT_TOOL_TYPE,
    build_anthropic_wait_tool,
    supports_anthropic_async_tools,
)

from ..contracts import (
    ErrorCategory,
    FinishReason,
    LLMError,
    LLMPreparedRequest,
    LLMProviderCapabilities,
    LLMProviderError,
    LLMRequestLifecycle,
    LLMUsage,
    ProviderRequestStatus,
)
from ..model_config import ModelConfig
from ..provider_transform import (
    build_llm_error,
    extract_retry_after_seconds,
    normalize_error_category,
    normalize_finish_reason,
)
from ..reasoning_variants import anthropic_reasoning_efforts
from ..request_state import RequestStateOwner, scoped_request
from ..stream_end import StreamEnd, classify_stream_end, stream_output_state
from .base import BaseAdapter

logger = logging.getLogger(__name__)

# Anthropic dropped sampling controls (`temperature`, `top_p`, `top_k`) from the
# Messages API. Penguin still accepts `temperature` in its adapter signatures for
# interface compatibility with the other providers, but it is never forwarded.
# First and second generation Claude models predate vision input support.
_ANTHROPIC_NON_VISION_MODEL_MARKERS = ("claude-1", "claude-2", "claude-instant")


@lru_cache(maxsize=1)
def _supported_messages_create_params() -> Set[str]:
    """Return the keyword names the installed anthropic SDK will accept."""

    try:
        from anthropic.resources.messages import AsyncMessages

        signature = inspect.signature(AsyncMessages.create)
    except Exception:  # pragma: no cover - defensive against SDK reshuffles
        logger.debug("Could not introspect anthropic messages.create signature")
        return set()
    return {
        name
        for name, parameter in signature.parameters.items()
        if parameter.kind is inspect.Parameter.KEYWORD_ONLY
    }


class AnthropicAdapter(RequestStateOwner, BaseAdapter):
    """Direct Anthropic SDK adapter"""

    def __init__(self, model_config: ModelConfig):
        self.model_config = model_config
        self.api_key = os.getenv("ANTHROPIC_API_KEY")

        if not self.api_key:
            raise ValueError("ANTHROPIC_API_KEY environment variable is required")

        # Initialize synchronous client for token counting
        self.sync_client = anthropic.Anthropic(api_key=self.api_key)

        # Initialize async client for message creation
        self.async_client = AsyncAnthropic(api_key=self.api_key, max_retries=0)

        # Add a logger for the adapter
        self.logger = logging.getLogger(__name__)

    @property
    def provider(self) -> str:
        return "anthropic"

    def _set_last_error(self, error: Optional[LLMError]) -> None:
        self._response.error = error

    def get_last_error(self) -> Optional[LLMError]:
        return self._response.error if isinstance(self._response.error, LLMError) else None

    def get_last_request_lifecycle(self) -> Optional[LLMRequestLifecycle]:
        return self._response.lifecycle

    def _start_request_lifecycle(
        self,
        *,
        stream: bool,
        messages: List[Dict[str, Any]],
    ) -> None:
        now = time.time()
        self._response.lifecycle = LLMRequestLifecycle(
            request_id=f"anthropic-{uuid4().hex}",
            provider=self.provider,
            model=getattr(self.model_config, "model", ""),
            status=ProviderRequestStatus.RUNNING,
            stream=stream,
            transport="sdk",
            started_at=now,
            last_event_at=now,
            provider_data={"message_count": len(messages)},
        )

    def _update_request_lifecycle(
        self,
        *,
        status: ProviderRequestStatus,
        finish_reason: Optional[FinishReason] = None,
        error: Optional[LLMError] = None,
        event_type: Optional[str] = None,
        provider_response_id: Optional[str] = None,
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

    def _anthropic_stream_error_detail(self, chunk: Any) -> str:
        error_payload = getattr(chunk, "error", None)
        if isinstance(error_payload, dict):
            message = error_payload.get("message")
            if isinstance(message, str) and message.strip():
                return message.strip()
            return str(error_payload)[:500]
        message = getattr(error_payload, "message", None)
        if isinstance(message, str) and message.strip():
            return message.strip()
        return str(error_payload or chunk)[:500]

    def _record_anthropic_stream_error(self, chunk: Any) -> LLMError:
        payload = getattr(chunk, "error", None)
        code = (
            payload.get("type")
            if isinstance(payload, dict)
            else getattr(payload, "type", None)
        )
        detail = self._anthropic_stream_error_detail(chunk)
        error = build_llm_error(
            message=detail,
            category=normalize_error_category(detail=f"{code} {detail}"),
            provider_data={"error_code": code},
            provider=self.provider,
            model=getattr(self.model_config, "model", None),
            finish_reason=FinishReason.ERROR,
        )
        self._set_last_error(error)
        self._set_last_finish_reason(FinishReason.ERROR)
        return error

    def _record_anthropic_stream_incomplete(self, output_state: str) -> LLMError:
        error = build_llm_error(
            message=(
                "Anthropic stream ended before message_stop "
                f"(output_state={output_state})"
            ),
            provider=self.provider,
            model=getattr(self.model_config, "model", None),
            category=ErrorCategory.NETWORK,
            retryable=True,
            finish_reason=FinishReason.ERROR,
        )
        self._set_last_error(error)
        self._set_last_finish_reason(FinishReason.ERROR)
        self._tool_calls.discard()
        return error

    def _append_reasoning(self, text: str) -> None:
        if text:
            self._response.reasoning += text

    def get_last_reasoning(self) -> str:
        return self._response.reasoning

    def _usage_to_dict(self, usage: Any) -> Dict[str, Any]:
        if isinstance(usage, dict):
            return usage
        if hasattr(usage, "model_dump"):
            try:
                dumped = usage.model_dump()
                if isinstance(dumped, dict):
                    return dumped
            except Exception:
                pass
        try:
            dumped = vars(usage)
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
        return {}

    def _set_last_usage(self, usage: Any) -> None:
        payload = self._usage_to_dict(usage)
        if not payload:
            return
        normalized = LLMUsage.from_dict(
            {
                "input_tokens": payload.get("input_tokens"),
                "output_tokens": payload.get("output_tokens"),
                "cache_read_tokens": payload.get("cache_read_input_tokens"),
                "cache_write_tokens": payload.get("cache_creation_input_tokens"),
                "total_tokens": payload.get("total_tokens"),
            }
        )
        self._response.usage = normalized.to_dict()

    def get_last_usage(self) -> Dict[str, Any]:
        """Return normalized usage from the most recent Anthropic request."""
        if not isinstance(self._response.usage, dict):
            return {}
        return dict(self._response.usage)

    def _prepare_request_tools(
        self,
        tools: Optional[List[Dict[str, Any]]],
        *,
        async_tools: Optional[bool] = None,
        max_wait_seconds: Optional[int] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        """Return request tools, stably declaring ``wait_20261101`` when enabled."""
        if not tools:
            return None
        prepared = [dict(tool) for tool in tools if isinstance(tool, dict)]
        if not prepared:
            return None
        model_name = getattr(self.model_config, "model", None)
        if supports_anthropic_async_tools(model_name, env_override=async_tools):
            has_wait = any(
                str(tool.get("type") or "").strip() == ANTHROPIC_WAIT_TOOL_TYPE
                for tool in prepared
            )
            if not has_wait:
                prepared.append(
                    build_anthropic_wait_tool(max_wait_seconds=max_wait_seconds)
                )
        return prepared

    def _filter_messages_create_params(
        self, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Drop request keys the installed anthropic SDK does not accept.

        The SDK validates keyword arguments client side, so a single stale key
        (for example `temperature`, removed from the Messages API) fails every
        request before it reaches the provider. Filtering here keeps Penguin
        usable across SDK versions and surfaces the drift in logs instead.
        """

        supported = _supported_messages_create_params()
        if not supported:
            return dict(params)
        unsupported = sorted(key for key in params if key not in supported)
        if not unsupported:
            return dict(params)
        self.logger.warning(
            "Dropping Anthropic Messages parameters unsupported by the installed "
            "anthropic SDK: %s",
            ", ".join(unsupported),
        )
        return {key: value for key, value in params.items() if key in supported}

    async def _create_messages(self, params: Dict[str, Any]) -> Any:
        """Send a Messages request, ignoring parameters this SDK cannot accept."""

        return await self.async_client.messages.create(
            **self._filter_messages_create_params(params)
        )

    def _merge_usage(self, accumulator: Dict[str, Any], usage: Any) -> None:
        """Merge usage payloads, keeping the latest non-null values."""

        for key, value in self._usage_to_dict(usage).items():
            if value is not None:
                accumulator[key] = value

    def get_capabilities(self) -> LLMProviderCapabilities:
        """Return Anthropic Messages capability metadata."""

        return LLMProviderCapabilities(
            provider=self.provider,
            model=str(getattr(self.model_config, "model", "") or ""),
            native_tools=True,
            streaming=bool(getattr(self.model_config, "streaming_enabled", True)),
            reasoning=bool(
                getattr(self.model_config, "reasoning_enabled", False)
                or self.model_config.get_reasoning_config()
            ),
            reasoning_efforts=anthropic_reasoning_efforts(self.model_config.model),
            vision=self.supports_vision(),
            max_context_tokens=getattr(
                self.model_config,
                "max_context_window_tokens",
                None,
            ),
            max_output_tokens=getattr(self.model_config, "max_output_tokens", None),
            provider_data={"api": "messages"},
        )

    async def prepare_request(
        self,
        messages: List[Dict[str, Any]],
        max_output_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> LLMPreparedRequest:
        """Prepare an Anthropic Messages request without sending it."""

        legacy_max_tokens = kwargs.pop("max_tokens", None)
        if max_output_tokens is None and legacy_max_tokens is not None:
            max_output_tokens = legacy_max_tokens

        formatted_messages = self.format_messages(messages)
        system_message = None
        for msg in messages:
            if msg.get("role") == "system":
                system_message = msg.get("content", "")
                if system_message:
                    system_message = str(system_message).rstrip()
                break

        # `temperature` stays in the signature for adapter interface
        # compatibility but is never forwarded; see the module note above.
        del temperature
        request_params: Dict[str, Any] = {
            "model": self.model_config.model,
            "messages": formatted_messages,
            "max_tokens": max_output_tokens
            or self.model_config.max_output_tokens
            or 4096,
            "stream": stream,
        }
        if system_message:
            request_params["system"] = system_message
        prepared_tools = self._prepare_request_tools(
            kwargs.get("tools"),
            async_tools=kwargs.get("async_tools"),
            max_wait_seconds=kwargs.get("max_wait_seconds"),
        )
        if prepared_tools:
            request_params["tools"] = prepared_tools
        if kwargs.get("tool_choice"):
            request_params["tool_choice"] = kwargs["tool_choice"]

        reasoning_config = self.model_config.get_reasoning_config()
        self._apply_output_effort(request_params, reasoning_config)
        self._ensure_no_trailing_whitespace(request_params)

        return LLMPreparedRequest(
            provider=self.provider,
            model=str(self.model_config.model),
            protocol="anthropic_messages",
            route="anthropic.messages",
            body={
                key: value
                for key, value in request_params.items()
                if value is not None
            },
            transport="sdk_stream" if stream else "sdk",
            capabilities=self.get_capabilities(),
            diagnostics={
                "message_count": len(messages),
                "formatted_message_count": len(formatted_messages),
                "stream": stream,
            },
        )

    def has_pending_tool_call(self) -> bool:
        return self._tool_calls.has_pending()

    def get_and_clear_last_tool_call(self) -> Optional[Dict[str, Any]]:
        pending = self.get_and_clear_pending_tool_calls()
        return pending[-1] if pending else None

    def get_and_clear_pending_tool_calls(self) -> List[Dict[str, Any]]:
        return self._tool_calls.drain()

    def _remember_tool_use(
        self,
        *,
        tool_id: Optional[str],
        name: Optional[str],
        arguments: str,
    ) -> None:
        """Record a complete tool_use block from a non-streaming response."""
        if self._tool_calls.add(
            {
                "item_id": tool_id,
                "call_id": tool_id,
                "name": name,
                "arguments": arguments or "{}",
            }
        ):
            self._set_last_finish_reason(FinishReason.TOOL_CALLS)

    def _record_tool_use_start(self, chunk: Any) -> None:
        content_block = getattr(chunk, "content_block", None)
        if content_block is None:
            return
        tool_input = getattr(content_block, "input", {}) or {}
        tool_id = getattr(content_block, "id", None)
        self._tool_calls.open_call(
            self._tool_use_key(chunk),
            call_id=tool_id,
            item_id=tool_id,
            name=getattr(content_block, "name", None),
            arguments=(
                json.dumps(tool_input, separators=(",", ":")) if tool_input else None
            ),
        )

    def _record_tool_use_delta(self, chunk: Any) -> None:
        delta = getattr(chunk, "delta", None)
        if delta is None or getattr(delta, "type", None) != "input_json_delta":
            return
        self._tool_calls.append_arguments(
            self._tool_use_key(chunk), getattr(delta, "partial_json", "")
        )

    def _record_tool_use_stop(self, chunk: Any) -> None:
        key = self._tool_use_key(chunk)
        state = self._tool_calls
        if not state.is_open(key):
            return  # a text or thinking block ended
        call = state.close_call(key)
        if call is not None:
            if not call["arguments"]:
                call["arguments"] = "{}"
            self._set_last_finish_reason(FinishReason.TOOL_CALLS)

    @staticmethod
    def _tool_use_key(chunk: Any) -> int:
        try:
            return int(getattr(chunk, "index", 0))
        except (TypeError, ValueError):
            return 0

    async def create_message(
        self,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        system_prompt: Optional[str] = None,
        **kwargs,
    ) -> Any:
        """Create a message using Anthropic's API directly"""
        try:
            # Format messages for Anthropic
            formatted_messages = self.format_messages(messages)

            # Prepare request parameters. `temperature` is not forwarded; see
            # the module note above the adapter class.
            del temperature
            request_params = {
                "model": self.model_config.model,
                "messages": formatted_messages,
                "max_tokens": max_tokens
                or self.model_config.max_tokens
                or get_default_max_output_tokens(),
            }

            # Add system prompt if provided (strip trailing whitespace)
            if system_prompt:
                request_params["system"] = system_prompt.rstrip()

            prepared_tools = self._prepare_request_tools(
                kwargs.get("tools"),
                async_tools=kwargs.get("async_tools"),
                max_wait_seconds=kwargs.get("max_wait_seconds"),
            )
            if prepared_tools:
                request_params["tools"] = prepared_tools
            if kwargs.get("tool_choice"):
                request_params["tool_choice"] = kwargs["tool_choice"]

            reasoning_config = self.model_config.get_reasoning_config()
            self._apply_output_effort(request_params, reasoning_config)

            # Make the API call
            # logger.warning(f"FINAL REQUEST TO ANTHROPIC: {safe_params}")

            # Log estimated input tokens before call
            try:
                input_tokens = self.count_tokens(messages)  # Count original messages
                self.logger.debug(
                    f"Estimated input tokens for Anthropic call: {input_tokens}"
                )
            except Exception as tk_err:
                self.logger.warning(
                    f"Could not estimate input tokens before call: {tk_err}"
                )

            # Add double-check for trailing whitespace in all text content
            self._ensure_no_trailing_whitespace(request_params)

            self.logger.debug(
                f"Sending non-streaming request to Anthropic: Model={request_params['model']}, MaxTokens={request_params['max_tokens']}, SystemPromptLength={len(request_params.get('system', ''))}, NumMessages={len(request_params['messages'])}"
            )

            response = await self._create_messages(request_params)

            # Log the raw response object
            try:
                # Use pformat for potentially large/complex objects
                import pprint

                raw_response_str = pprint.pformat(
                    response.model_dump()
                )  # Convert pydantic model to dict for logging
                self.logger.debug(
                    f"Raw Anthropic non-streaming response object:\n{raw_response_str}"
                )
            except Exception as log_err:
                self.logger.warning(f"Error logging raw Anthropic response: {log_err}")

            return response

        except Exception as e:
            logger.error(f"Error in Anthropic API call: {str(e)}")
            # Add detailed error information
            logger.error(f"Error details: {traceback.format_exc()}")
            # Check if specific Anthropic error
            if hasattr(e, "status_code"):
                logger.error(f"Anthropic API error code: {getattr(e, 'status_code')}")
            if hasattr(e, "response"):
                # Log raw error response if available
                try:
                    import pprint

                    error_response_str = pprint.pformat(getattr(e, "response"))
                    logger.error(f"Raw error response data:\n{error_response_str}")
                except Exception as log_err:
                    logger.warning(f"Error logging raw error response data: {log_err}")
            raise

    async def create_completion(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool = False,
        stream_callback: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Dispatch the same parameters exposed by prepare_request."""
        prepared = await self.prepare_request(
            messages,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            stream=stream,
            **kwargs,
        )
        if self._response.lifecycle is not None:
            self._response.lifecycle.request_payload_hash = prepared.request_payload_hash
            self._response.lifecycle.transport = prepared.transport
        if stream:
            return await self._handle_streaming(prepared.body, stream_callback)
        return await self._create_messages(prepared.body)

    def _failure(self, exc: Exception) -> LLMProviderError:
        """Classify transport failures even when an SDK exception has no text."""
        if isinstance(exc, LLMProviderError):
            error = exc.error
        else:
            category = None
            if isinstance(
                exc,
                (asyncio.TimeoutError, httpx.TimeoutException, anthropic.APITimeoutError),
            ):
                category = ErrorCategory.TIMEOUT
            elif isinstance(exc, (httpx.TransportError, anthropic.APIConnectionError)):
                category = ErrorCategory.NETWORK
            response = getattr(exc, "response", None)
            error = build_llm_error(
                message=str(exc) or type(exc).__name__,
                provider=self.provider,
                model=getattr(self.model_config, "model", None),
                status_code=getattr(exc, "status_code", None),
                retry_after_seconds=extract_retry_after_seconds(response),
                category=category,
                finish_reason=FinishReason.ERROR,
            )
        if self._tool_calls.observed:
            error.provider_data["tool_call_started"] = True
        self._tool_calls.discard()
        self._set_last_error(error)
        self._set_last_finish_reason(error.finish_reason or FinishReason.ERROR)
        self._finish_request_lifecycle_from_state()
        return exc if isinstance(exc, LLMProviderError) else LLMProviderError(error)

    @scoped_request
    async def get_response(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool = False,
        stream_callback: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> str:
        """Return assistant text or raise a typed provider failure."""
        self._start_request_lifecycle(stream=stream, messages=messages)
        try:
            response = await self.create_completion(
                messages=messages,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                stream=stream,
                stream_callback=stream_callback,
                **kwargs,
            )
            text = response if stream else self.process_response(response)[0]
        except asyncio.CancelledError:
            error = build_llm_error(
                message="Anthropic request was cancelled",
                provider=self.provider,
                model=self.model_config.model,
                category=ErrorCategory.RUNTIME,
                retryable=False,
                finish_reason=FinishReason.ERROR,
            )
            self._set_last_error(error)
            self._set_last_finish_reason(FinishReason.ERROR)
            self._update_request_lifecycle(
                status=ProviderRequestStatus.CANCELLED,
                finish_reason=FinishReason.ERROR,
                error=error,
            )
            raise
        except LLMProviderError as exc:
            if exc.error is not self.get_last_error():
                self._failure(exc)
            raise
        except Exception as exc:
            raise self._failure(exc) from exc
        self._finish_request_lifecycle_from_state()
        return text or ""

    def _settle_message(self, text: str, stop_reason: Any) -> str:
        """A cut-off tool call never becomes an executable result."""
        reason = normalize_finish_reason(stop_reason or FinishReason.STOP)
        pending = self._tool_calls.has_pending() or self._tool_calls.has_open()
        if reason in {FinishReason.LENGTH, FinishReason.CONTENT_FILTER}:
            if pending or not text.strip():
                raise LLMProviderError(
                    build_llm_error(
                        message=(
                            "Anthropic response truncated at the output token limit"
                            if reason is FinishReason.LENGTH
                            else "Anthropic response blocked by the content filter"
                        ),
                        provider=self.provider,
                        model=self.model_config.model,
                        category=ErrorCategory.BAD_REQUEST,
                        finish_reason=reason,
                    )
                )
        elif pending:
            for key in self._tool_calls.open_keys():
                self._record_tool_use_stop(SimpleNamespace(index=key))
            for call in self._tool_calls.snapshot():
                if not isinstance(json.loads(call["arguments"] or "{}"), dict):
                    raise ValueError("Anthropic tool input must be a JSON object")
            if not self._tool_calls.has_pending():
                raise ValueError("Anthropic response omitted a tool name")
            reason = FinishReason.TOOL_CALLS
        elif reason in {FinishReason.TOOL_CALLS, FinishReason.ERROR}:
            raise ValueError("Anthropic response ended without a valid result")
        self._set_last_finish_reason(reason)
        return text

    async def _handle_streaming(
        self,
        params: dict[str, Any],
        callback: Callable[..., Any] | None = None,
    ) -> str:
        """Consume a message through message_stop, discarding failed fragments."""
        parts: list[str] = []
        usage: dict[str, Any] = {}
        stop_reason = None
        saw_stop = False
        stream = None
        try:
            stream = await self._create_messages(params)
            async for event in stream:
                kind = event.type
                self._update_request_lifecycle(
                    status=ProviderRequestStatus.STREAMING, event_type=kind
                )
                text = None
                if kind == "message_stop":
                    saw_stop = True
                    break
                if kind == "error":
                    raise LLMProviderError(self._record_anthropic_stream_error(event))
                if kind == "message_start":
                    message = getattr(event, "message", None)
                    self._merge_usage(usage, getattr(message, "usage", None))
                    self._update_request_lifecycle(
                        status=ProviderRequestStatus.STREAMING,
                        provider_response_id=getattr(message, "id", None),
                    )
                elif kind == "message_delta":
                    self._merge_usage(usage, getattr(event, "usage", None))
                    stop_reason = (
                        getattr(getattr(event, "delta", None), "stop_reason", None)
                        or getattr(event, "stop_reason", None)
                        or stop_reason
                    )
                elif kind == "content_block_start":
                    block = event.content_block
                    if block.type == "text":
                        text = block.text
                    elif block.type == "tool_use":
                        self._record_tool_use_start(event)
                elif kind == "content_block_stop":
                    self._record_tool_use_stop(event)
                elif kind == "content_block_delta":
                    delta = event.delta
                    if delta.type == "text_delta":
                        text = delta.text
                    elif delta.type == "input_json_delta":
                        self._record_tool_use_delta(event)
                    elif delta.type == "thinking_delta" and delta.thinking:
                        self._append_reasoning(delta.thinking)
                        if callback:
                            await self._safe_invoke_callback(
                                callback, delta.thinking, "reasoning"
                            )
                if text:
                    parts.append(text)
                    if callback:
                        await self._safe_invoke_callback(callback, text, "assistant")

            end = classify_stream_end(
                saw_terminal=saw_stop,
                pending_tool=self.has_pending_tool_call() or self._tool_calls.has_open(),
                has_text=bool(parts),
            )
            if end is StreamEnd.INCOMPLETE:
                state = stream_output_state(
                    pending_tool=self._tool_calls.observed,
                    has_text=bool(parts),
                )
                raise LLMProviderError(self._record_anthropic_stream_incomplete(state))
            final_getter = getattr(stream, "get_final_message", None)
            if callable(final_getter):
                final = await final_getter()
                self._merge_usage(usage, getattr(final, "usage", None))
                stop_reason = stop_reason or getattr(final, "stop_reason", None)
                self._update_request_lifecycle(
                    status=ProviderRequestStatus.STREAMING,
                    provider_response_id=getattr(final, "id", None),
                )
            return self._settle_message("".join(parts), stop_reason)
        except asyncio.CancelledError:
            self._tool_calls.discard()
            raise
        except LLMProviderError as exc:
            self._failure(exc)
            raise
        except Exception as exc:
            raise self._failure(exc) from exc
        finally:
            self._set_last_usage(usage)
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    self.logger.warning("Failed to close Anthropic stream", exc_info=True)

    async def _safe_invoke_callback(
        self,
        callback: Callable[..., Any],
        chunk: str,
        message_type: str,
    ) -> None:
        """Invoke callback safely supporting sync/async and legacy signatures."""
        try:
            params = []
            try:
                params = list(inspect.signature(callback).parameters.keys())
            except Exception:
                params = []

            if asyncio.iscoroutinefunction(callback):
                if len(params) >= 2:
                    await callback(chunk, message_type)
                else:
                    await callback(chunk)
            else:
                loop = asyncio.get_running_loop()
                if len(params) >= 2:
                    await loop.run_in_executor(None, callback, chunk, message_type)
                else:
                    await loop.run_in_executor(None, callback, chunk)
        except Exception as exc:
            self.logger.error("Error in Anthropic stream callback: %s", exc)

    def _apply_output_effort(
        self,
        request_params: Dict[str, Any],
        reasoning_config: Optional[Dict[str, Any]],
    ) -> None:
        """Apply Anthropic output_config.effort when supported by request config."""
        if not isinstance(reasoning_config, dict):
            return

        effort = reasoning_config.get("effort")
        if not isinstance(effort, str) or not effort.strip():
            return
        effort_value = effort.strip().lower()
        if effort_value not in {"low", "medium", "high", "max"}:
            return

        extra_body = request_params.get("extra_body")
        extra_payload: Dict[str, Any]
        if isinstance(extra_body, dict):
            extra_payload = dict(extra_body)
        else:
            extra_payload = {}

        output_config = extra_payload.get("output_config")
        output_payload: Dict[str, Any]
        if isinstance(output_config, dict):
            output_payload = dict(output_config)
        else:
            output_payload = {}

        output_payload["effort"] = effort_value
        extra_payload["output_config"] = output_payload
        request_params["extra_body"] = extra_payload

    def process_response(self, response: Any) -> tuple[str, list[Any]]:
        """Extract text and native calls. Empty responses stay empty for recovery."""
        if isinstance(response, str):
            return response, []
        if not hasattr(response, "content") or not hasattr(response, "stop_reason"):
            raise ValueError("Anthropic response has no content or stop reason")
        self._set_last_usage(getattr(response, "usage", None))
        lifecycle = self._response.lifecycle
        if lifecycle is not None:
            lifecycle.terminal_event = "completion"
            self._update_request_lifecycle(
                status=ProviderRequestStatus.RUNNING,
                provider_response_id=getattr(response, "id", None),
            )
        parts = []
        for block in response.content or []:
            def get(key: str) -> Any:
                if isinstance(block, dict):
                    return block.get(key)
                return getattr(block, key, None)

            kind = get("type")
            if kind == "text" and get("text") is not None:
                parts.append(get("text"))
            elif kind == "thinking" and get("thinking"):
                self._append_reasoning(get("thinking"))
            elif kind == "tool_use":
                self._remember_tool_use(
                    tool_id=get("id"),
                    name=get("name"),
                    arguments=json.dumps(get("input") or {}, separators=(",", ":")),
                )
        return self._settle_message("\n".join(parts), response.stop_reason), []

    def _parse_tool_input(self, raw_arguments: Any) -> Dict[str, Any]:
        if isinstance(raw_arguments, dict):
            return raw_arguments
        if not isinstance(raw_arguments, str):
            return {}
        try:
            parsed = json.loads(raw_arguments or "{}")
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _tool_use_block_from_tool_call(
        self, tool_call: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        function_payload = tool_call.get("function")
        if not isinstance(function_payload, dict):
            return None
        name = function_payload.get("name")
        if not name:
            return None
        return {
            "type": "tool_use",
            "id": tool_call.get("id"),
            "name": name,
            "input": self._parse_tool_input(function_payload.get("arguments")),
        }

    def _tool_use_block_from_tool_message(
        self, tool_msg: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        tool_call_id = str(tool_msg.get("tool_call_id") or "").strip()
        if not tool_call_id:
            return None
        name = str(
            tool_msg.get("name") or tool_msg.get("action_type") or "tool"
        ).strip()
        if not name:
            return None
        return {
            "type": "tool_use",
            "id": tool_call_id,
            "name": name,
            "input": self._parse_tool_input(tool_msg.get("tool_arguments")),
        }

    def _following_tool_result_ids(
        self, messages: List[Dict[str, Any]], start_index: int
    ) -> Set[str]:
        tool_result_ids: Set[str] = set()
        index = start_index
        while index < len(messages) and messages[index].get("role") == "tool":
            tool_call_id = str(messages[index].get("tool_call_id") or "").strip()
            if tool_call_id:
                tool_result_ids.add(tool_call_id)
            index += 1
        return tool_result_ids

    def _formatted_tool_use_ids(self, message: Dict[str, Any]) -> Set[str]:
        if message.get("role") != "assistant":
            return set()
        content = message.get("content")
        if not isinstance(content, list):
            return set()
        return {
            str(part.get("id"))
            for part in content
            if isinstance(part, dict) and part.get("type") == "tool_use"
        }

    def format_messages(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Format messages for Anthropic API, including images and async tool results."""
        formatted_messages = []
        open_async_tool_use_ids: Set[str] = set()

        # Second pass - handle regular messages
        index = 0
        while index < len(messages):
            msg = messages[index]
            role = msg.get("role", "user")
            content = msg.get("content", "")

            # Skip all system messages (handled separately)
            if role == "system":
                index += 1
                continue

            if role == "tool":
                tool_result_blocks = []
                preceding_tool_use_ids = (
                    self._formatted_tool_use_ids(formatted_messages[-1])
                    if formatted_messages
                    else set()
                )
                synthesized_tool_uses = []
                while index < len(messages) and messages[index].get("role") == "tool":
                    tool_msg = messages[index]
                    tool_call_id = str(tool_msg.get("tool_call_id") or "").strip()
                    tool_result_content = str(tool_msg.get("content", ""))
                    if tool_call_id:
                        is_late_async_result = tool_call_id in open_async_tool_use_ids
                        if (
                            tool_call_id not in preceding_tool_use_ids
                            and not is_late_async_result
                        ):
                            tool_use = self._tool_use_block_from_tool_message(tool_msg)
                            if tool_use:
                                synthesized_tool_uses.append(tool_use)
                                preceding_tool_use_ids.add(tool_call_id)
                        block: Dict[str, Any] = {
                            "type": "tool_result",
                            "tool_use_id": tool_call_id,
                            "content": tool_result_content,
                        }
                        meta = tool_msg.get("metadata")
                        raw_status = tool_msg.get("status")
                        if not raw_status and isinstance(meta, dict):
                            raw_status = meta.get("tool_status") or meta.get("status")
                        status = str(raw_status or "").strip().lower()
                        if status == "running":
                            block["status"] = "running"
                            open_async_tool_use_ids.add(tool_call_id)
                        elif is_late_async_result:
                            open_async_tool_use_ids.discard(tool_call_id)
                            if status in {"completed", "failed"}:
                                block["status"] = status
                            if status in {"error", "failed", "cancelled", "interrupted"}:
                                block["is_error"] = True
                        elif status in {"error", "failed", "cancelled", "interrupted"}:
                            block["is_error"] = True
                        tool_result_blocks.append(block)
                    else:
                        tool_result_blocks.append(
                            {"type": "text", "text": tool_result_content}
                        )
                    index += 1
                if synthesized_tool_uses:
                    formatted_messages.append(
                        {"role": "assistant", "content": synthesized_tool_uses}
                    )
                formatted_messages.append(
                    {"role": "user", "content": tool_result_blocks}
                )
                continue

            # Map roles for Anthropic
            if role == "assistant":
                role = "assistant"
            else:
                role = "user"

            # Handle different content formats
            formatted_content = []

            # Handle string content
            if isinstance(content, str):
                # Strip trailing whitespace for assistant messages to avoid API errors
                if role == "assistant":
                    content = content.rstrip()
                formatted_content.append({"type": "text", "text": content})

            # Handle list content (multimodal)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict):
                        # Handle image parts - with more flexible field detection
                        if part.get("type") in ["image_url", "image"]:
                            try:
                                # Extract image URL from various possible formats
                                image_url = None
                                image_path = None

                                # Handle direct image_url format (most common in your codebase)
                                if "image_url" in part:
                                    # Handle both string and dict variants
                                    if (
                                        isinstance(part["image_url"], dict)
                                        and "url" in part["image_url"]
                                    ):
                                        image_url = part["image_url"]["url"]
                                    else:
                                        image_url = part["image_url"]

                                # Also check for direct path
                                elif "image_path" in part:
                                    image_path = part["image_path"]
                                # Check for direct url field
                                elif "url" in part:
                                    image_url = part["url"]
                                # Also check for source.url pattern
                                elif (
                                    "source" in part
                                    and isinstance(part["source"], dict)
                                    and "url" in part["source"]
                                ):
                                    image_url = part["source"]["url"]

                                # Process the image source appropriately
                                if image_url and image_url.startswith(
                                    ("http://", "https://")
                                ):
                                    # For web URLs, use URL source type
                                    formatted_content.append(
                                        {
                                            "type": "image",
                                            "source": {"type": "url", "url": image_url},
                                        }
                                    )
                                elif image_path and os.path.exists(image_path):
                                    # For local files, read and encode as base64
                                    import io

                                    from PIL import Image  # type: ignore

                                    # Open and process the image
                                    with Image.open(image_path) as img:
                                        # Resize if needed
                                        max_size = (1024, 1024)
                                        resampling_namespace = getattr(
                                            Image, "Resampling", Image
                                        )
                                        img.thumbnail(
                                            max_size,
                                            getattr(
                                                Image,
                                                "LANCZOS",
                                                getattr(
                                                    resampling_namespace, "LANCZOS"
                                                ),
                                            ),
                                        )

                                        # Convert to RGB if necessary
                                        if img.mode != "RGB":
                                            img = img.convert("RGB")

                                        # Determine media type based on file extension
                                        ext = os.path.splitext(image_path)[1].lower()
                                        media_type = {
                                            ".jpg": "image/jpeg",
                                            ".jpeg": "image/jpeg",
                                            ".png": "image/png",
                                            ".gif": "image/gif",
                                            ".webp": "image/webp",
                                        }.get(ext, "image/jpeg")

                                        # Encode to base64
                                        buffer = io.BytesIO()
                                        img.save(
                                            buffer,
                                            format=media_type.split("/")[1].upper(),
                                        )
                                        base64_data = base64.b64encode(
                                            buffer.getvalue()
                                        ).decode("utf-8")

                                        # Format for Anthropic API using base64
                                        formatted_content.append(
                                            {
                                                "type": "image",
                                                "source": {
                                                    "type": "base64",
                                                    "media_type": media_type,
                                                    "data": base64_data,
                                                },
                                            }
                                        )
                                elif image_url:
                                    # For other URLs (like file:// or unsupported), try to load and convert to base64
                                    try:
                                        # Import base64 again in this scope to avoid the variable shadowing issue
                                        import base64 as image_base64
                                        import io

                                        from PIL import Image  # type: ignore

                                        # Try to open as local file by removing file:// prefix if present
                                        local_path = image_url
                                        if image_url.startswith("file://"):
                                            local_path = image_url[7:]

                                        if os.path.exists(local_path):
                                            with Image.open(local_path) as img:
                                                # Same processing as above
                                                max_size = (1024, 1024)
                                                resampling_namespace = getattr(
                                                    Image, "Resampling", Image
                                                )
                                                img.thumbnail(
                                                    max_size,
                                                    getattr(
                                                        Image,
                                                        "LANCZOS",
                                                        getattr(
                                                            resampling_namespace,
                                                            "LANCZOS",
                                                        ),
                                                    ),
                                                )
                                                if img.mode != "RGB":
                                                    img = img.convert("RGB")

                                                # Determine media type
                                                ext = os.path.splitext(local_path)[
                                                    1
                                                ].lower()
                                                media_type = {
                                                    ".jpg": "image/jpeg",
                                                    ".jpeg": "image/jpeg",
                                                    ".png": "image/png",
                                                    ".gif": "image/gif",
                                                    ".webp": "image/webp",
                                                }.get(ext, "image/jpeg")

                                                # Encode to base64 using the renamed import
                                                buffer = io.BytesIO()
                                                img.save(
                                                    buffer,
                                                    format=media_type.split("/")[
                                                        1
                                                    ].upper(),
                                                )
                                                base64_data = image_base64.b64encode(
                                                    buffer.getvalue()
                                                ).decode("utf-8")

                                                # Format for Anthropic API using base64
                                                formatted_content.append(
                                                    {
                                                        "type": "image",
                                                        "source": {
                                                            "type": "base64",
                                                            "media_type": media_type,
                                                            "data": base64_data,
                                                        },
                                                    }
                                                )
                                        else:
                                            self.logger.error(
                                                f"Image not found at path: {local_path}"
                                            )
                                            formatted_content.append(
                                                {
                                                    "type": "text",
                                                    "text": "[Failed to process image: File not found]",
                                                }
                                            )
                                    except Exception as e:
                                        self.logger.error(
                                            f"Error processing image URL {image_url}: {str(e)}"
                                        )
                                        formatted_content.append(
                                            {
                                                "type": "text",
                                                "text": f"[Failed to process image: {str(e)}]",
                                            }
                                        )
                                else:
                                    # No valid image source found
                                    self.logger.error(
                                        f"Invalid image format in message: {part}"
                                    )
                                    formatted_content.append(
                                        {
                                            "type": "text",
                                            "text": "[Failed to process image: Invalid format]",
                                        }
                                    )
                            except Exception as e:
                                self.logger.error(f"Error formatting image: {str(e)}")
                                formatted_content.append(
                                    {
                                        "type": "text",
                                        "text": f"[Failed to process image: {str(e)}]",
                                    }
                                )
                        elif part.get("type") == "text":
                            # Text content in a list
                            text = part.get("text", "")
                            # Strip trailing whitespace for assistant messages
                            if role == "assistant":
                                text = text.rstrip()
                            formatted_content.append({"type": "text", "text": text})
                        else:
                            # Unknown content type
                            formatted_content.append(part)
                    else:
                        # Plain strings in a list
                        # Strip trailing whitespace if needed
                        content_str = str(part)
                        if role == "assistant":
                            content_str = content_str.rstrip()
                        formatted_content.append({"type": "text", "text": content_str})
            else:
                # Fallback for any other content type
                content_str = str(content)
                if role == "assistant":
                    content_str = content_str.rstrip()
                formatted_content.append({"type": "text", "text": content_str})

            # Create the formatted message with proper content array
            if role == "assistant":
                tool_calls = msg.get("tool_calls")
                if isinstance(tool_calls, list) and tool_calls:
                    following_tool_ids = self._following_tool_result_ids(
                        messages, index + 1
                    )
                    valid_tool_uses = []
                    for tool_call in tool_calls:
                        if not isinstance(tool_call, dict):
                            continue
                        tool_use = self._tool_use_block_from_tool_call(tool_call)
                        if not tool_use:
                            continue
                        tool_call_id = str(tool_use.get("id") or "").strip()
                        if tool_call_id not in following_tool_ids:
                            continue
                        valid_tool_uses.append(tool_use)
                    if valid_tool_uses:
                        if formatted_content == [{"type": "text", "text": ""}]:
                            formatted_content = []
                        formatted_content.extend(valid_tool_uses)

            formatted_messages.append({"role": role, "content": formatted_content})
            index += 1

        return formatted_messages

    def count_tokens(self, content: Union[str, List, Dict]) -> int:
        """Count tokens using Anthropic's dedicated token counting endpoint"""
        try:
            # Convert to simplest possible format for count_tokens endpoint
            simple_messages = []

            # Handle different content types
            if isinstance(content, str):
                # Simple string
                simple_messages.append(
                    {"role": "user", "content": [{"type": "text", "text": content}]}
                )
            elif isinstance(content, list):
                # Convert list to simple text-only content
                text_parts = []
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        # Add just the text content without other fields
                        text_parts.append(
                            {"type": "text", "text": item.get("text", "")}
                        )
                    elif isinstance(item, dict) and item.get("type") in [
                        "image",
                        "image_url",
                    ]:
                        # Replace images with text placeholder
                        text_parts.append(
                            {"type": "text", "text": "[Image: ~1300 tokens]"}
                        )
                    else:
                        # Convert anything else to simple text
                        text_parts.append({"type": "text", "text": str(item)})

                simple_messages.append({"role": "user", "content": text_parts})
            elif isinstance(content, dict):
                if "role" in content and "content" in content:
                    # It's a message, extract role and convert content to simple format
                    role = "assistant" if content["role"] == "assistant" else "user"

                    if isinstance(content["content"], list):
                        # Process list content
                        text_parts = []
                        for item in content["content"]:
                            if isinstance(item, dict) and item.get("type") == "text":
                                text_parts.append(
                                    {"type": "text", "text": item.get("text", "")}
                                )
                            elif isinstance(item, dict) and item.get("type") in [
                                "image",
                                "image_url",
                            ]:
                                text_parts.append(
                                    {"type": "text", "text": "[Image: ~1300 tokens]"}
                                )
                            else:
                                text_parts.append({"type": "text", "text": str(item)})

                        simple_messages.append({"role": role, "content": text_parts})
                    else:
                        # Convert to simple text
                        simple_messages.append(
                            {
                                "role": role,
                                "content": [
                                    {"type": "text", "text": str(content["content"])}
                                ],
                            }
                        )
                else:
                    # Treat as generic content
                    simple_messages.append(
                        {
                            "role": "user",
                            "content": [{"type": "text", "text": str(content)}],
                        }
                    )
            else:
                # Fallback for any other type
                simple_messages.append(
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": str(content)}],
                    }
                )

            # Call token counting API with simplified messages
            logger.debug(f"Counting tokens with simplified format: {simple_messages}")
            response = self.sync_client.messages.count_tokens(
                model=self.model_config.model, messages=simple_messages
            )

            logger.debug(f"Token count from Anthropic API: {response.input_tokens}")
            return response.input_tokens

        except Exception as e:
            logger.error(f"Error counting tokens via Anthropic API: {str(e)}")
            # Fall back to approximate counting
            token_count = self._approximate_token_count(content)
            logger.debug(f"Using approximate token count: {token_count}")
            return token_count

    def _approximate_token_count(self, content) -> int:
        """Fallback method for token counting when API fails"""
        try:
            # Try tiktoken first
            import tiktoken  # type: ignore

            encoder = tiktoken.get_encoding("cl100k_base")

            if isinstance(content, str):
                return len(encoder.encode(content))
            elif isinstance(content, list):
                # Handle content array with images
                text_content = ""
                image_count = 0
                for item in content:
                    if isinstance(item, dict):
                        if item.get("type") == "text":
                            text_content += item.get("text", "")
                        elif item.get("type") in ["image", "image_url"]:
                            image_count += 1
                    else:
                        text_content += str(item)

                # Count text tokens + estimate for images
                text_tokens = len(encoder.encode(text_content))
                image_tokens = image_count * 1300  # Claude's approx for images
                return text_tokens + image_tokens
            else:
                return len(encoder.encode(str(content)))

        except Exception:
            # Ultimate fallback - character-based estimation
            if isinstance(content, str):
                return len(content) // 4 + 1
            elif isinstance(content, list):
                # Estimate with images
                char_count = 0
                image_count = 0
                for item in content:
                    if isinstance(item, dict):
                        if item.get("type") == "text":
                            char_count += len(item.get("text", ""))
                        elif item.get("type") in ["image", "image_url"]:
                            image_count += 1
                    else:
                        char_count += len(str(item))

                return (char_count // 4 + 1) + (image_count * 1300)
            else:
                return len(str(content)) // 4 + 1

    def supports_system_messages(self) -> bool:
        """Whether this provider supports system messages"""
        return True

    def supports_vision(self) -> bool:
        """Whether this provider supports vision/images.

        Every Claude 3 and later model accepts image content blocks; only the
        first and second generation Claude models did not.
        """

        model = str(getattr(self.model_config, "model", "") or "").strip().lower()
        if "claude" not in model:
            return False
        return not any(
            marker in model for marker in _ANTHROPIC_NON_VISION_MODEL_MARKERS
        )

    def _safe_log_content(self, content):
        """Create a safe version of content for logging, removing base64 data"""
        if isinstance(content, list):
            return [self._safe_log_content(item) for item in content]
        elif isinstance(content, dict):
            result = {}
            for k, v in content.items():
                if k == "data" and isinstance(v, str) and len(v) > 100:
                    result[k] = f"[BASE64 DATA REDACTED: {len(v)} bytes]"
                elif isinstance(v, dict) or isinstance(v, list):
                    result[k] = self._safe_log_content(v)
                else:
                    result[k] = v
            return result
        return content

    def _ensure_no_trailing_whitespace(self, request_params: Dict[str, Any]) -> None:
        """Ensure no trailing whitespace in any text content to avoid API errors"""
        # Check system prompt
        if "system" in request_params and isinstance(request_params["system"], str):
            request_params["system"] = request_params["system"].rstrip()

        # Check all messages
        if "messages" in request_params and isinstance(
            request_params["messages"], list
        ):
            for msg in request_params["messages"]:
                if not isinstance(msg, dict):
                    continue

                # Check content list
                if "content" in msg and isinstance(msg["content"], list):
                    for item in msg["content"]:
                        if (
                            isinstance(item, dict)
                            and item.get("type") == "text"
                            and "text" in item
                        ):
                            # Strip trailing whitespace from all text content
                            item["text"] = item["text"].rstrip()


Adapter = AnthropicAdapter  # Alias for consistent imports
