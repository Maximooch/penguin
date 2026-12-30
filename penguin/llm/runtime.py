from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Dict, List, Optional

from penguin.runtime.action_execution import stop_actions, tracking_actions
from penguin.runtime.actions import ActionBlocked
from penguin.system.execution_context import (
    ExecutionContext,
    execution_context_scope,
    get_current_execution_context,
)
from penguin.tools.arbiter import (
    ResourceArbiter,
    ToolConcurrencyClass,
    classify_tool_concurrency,
    execute_tool_calls_concurrent,
)
from penguin.tools.runtime import (
    ORDERED_TOOL_BATCH_NAME,
    OrderedToolBatchPlan,
    ToolCall,
    ToolExecutionPolicy,
    ToolResult,
    execute_tool_calls_ordered,
    legacy_action_result_from_tool_result,
    ordered_tool_batch_preflight_error_result,
    ordered_tool_batch_result_from_results,
    parse_ordered_tool_batch_plan,
    tool_call_from_responses_info,
    tool_call_with_schedule_metadata,
)
from penguin.utils.errors import LLMEmptyResponseError

from .contracts import (
    ErrorCategory,
    LLMCallResult,
    LLMCallStatus,
    LLMError,
    LLMProviderError,
    LLMRequestLifecycle,
    classify_call_outcome,
)
from .provider_transform import (
    native_tool_format,
    normalize_anthropic_tools,
    normalize_openai_chat_tool_choice,
    normalize_openai_chat_tools,
    normalize_openai_responses_tool_choice,
    normalize_openai_responses_tools,
)
from .reasoning_variants import (
    model_reasoning_levels,
    native_reasoning_efforts,
    reasoning_efforts_from_metadata,
)

_REASONING_EFFORT_VARIANTS = {
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "ultra",
}
_REASONING_MAX_VARIANTS = {"max"}


class UnsupportedReasoningVariantError(ValueError):
    """Raised when a requested reasoning variant is unsupported by a model."""

    def __init__(
        self,
        *,
        provider: str,
        model: str,
        variant: str,
        supported: tuple[str, ...],
    ) -> None:
        self.provider = provider
        self.model = model
        self.variant = variant
        self.supported = supported
        super().__init__(
            f"Reasoning variant '{variant}' is not supported by "
            f"{provider or 'provider'}/{model or 'model'}"
        )

    def to_dict(self) -> Dict[str, Any]:
        """Return a client-safe structured error payload."""

        return {
            "code": "unsupported_reasoning_variant",
            "message": str(self),
            "provider": self.provider or None,
            "model": self.model or None,
            "variant": self.variant,
            "supported": list(self.supported),
        }


_REASONING_DISABLE_VARIANTS = {"off"}
_NATIVE_RESPONSE_COMPLETION_TOOLS = {"finish_response"}
logger = logging.getLogger(__name__)


async def _execute_tool_with_manager(
    tool_manager: Any,
    tool_name: str,
    tool_arguments: Dict[str, Any],
    tool_call_id: str | None = None,
) -> Any:
    """Execute a tool through the manager's async contract when available.

    Args:
        tool_manager: Tool manager exposed by the active Penguin runtime.
        tool_name: Canonical tool name supplied by the provider.
        tool_arguments: Parsed provider tool arguments.

    Returns:
        The completed tool result.
    """

    previous = get_current_execution_context() or ExecutionContext()
    with execution_context_scope(replace(previous, tool_call_id=tool_call_id)):
        async_dispatch = getattr(tool_manager, "execute_tool_async", None)
        if callable(async_dispatch):
            result = async_dispatch(tool_name, tool_arguments)
        else:
            result = tool_manager.execute_tool(tool_name, tool_arguments)
        if inspect.isawaitable(result):
            return await result
        return result


def _tool_arguments_chars(arguments: Any) -> int:
    """Return a bounded-diagnostic argument size in characters."""

    if isinstance(arguments, str):
        return len(arguments)
    try:
        return len(json.dumps(arguments, sort_keys=True, default=str))
    except Exception:
        return len(str(arguments))


def _available_tool_names(tool_manager: Any) -> Optional[set[str]]:
    """Return known child tool names for ordered-batch preflight."""

    getter = getattr(tool_manager, "get_available_tool_names", None)
    if callable(getter):
        try:
            names = getter()
            if isinstance(names, set):
                return {str(name) for name in names}
            if isinstance(names, (list, tuple)):
                return {str(name) for name in names}
        except Exception:
            logger.debug("Failed to read available tool names", exc_info=True)
            return set()

    schema_getter = getattr(tool_manager, "get_responses_tools", None)
    if not callable(schema_getter):
        return None
    try:
        schemas = schema_getter(include_web_search=False)
    except TypeError:
        try:
            schemas = schema_getter()
        except Exception:
            logger.debug("Failed to read response tool schemas", exc_info=True)
            return set()
    except Exception:
        logger.debug("Failed to read response tool schemas", exc_info=True)
        return set()

    names: set[str] = set()
    if isinstance(schemas, list):
        for schema in schemas:
            if not isinstance(schema, dict):
                continue
            name = schema.get("name")
            if isinstance(name, str) and name.strip():
                names.add(name.strip())
            function_payload = schema.get("function")
            if isinstance(function_payload, dict):
                function_name = function_payload.get("name")
                if isinstance(function_name, str) and function_name.strip():
                    names.add(function_name.strip())
    return names


def _available_tool_schemas(tool_manager: Any) -> Optional[dict[str, dict[str, Any]]]:
    """Return tool schemas for ordered-batch child payload preflight."""

    getter = getattr(tool_manager, "get_available_tool_schemas", None)
    if callable(getter):
        try:
            schemas = getter()
            if isinstance(schemas, dict):
                return {
                    str(name): schema
                    for name, schema in schemas.items()
                    if isinstance(schema, dict)
                }
        except Exception:
            logger.debug("Failed to read available tool schemas", exc_info=True)
            return {}

    schema_getter = getattr(tool_manager, "get_responses_tools", None)
    if not callable(schema_getter):
        return None
    try:
        schemas = schema_getter(include_web_search=False)
    except TypeError:
        try:
            schemas = schema_getter()
        except Exception:
            logger.debug("Failed to read response tool schemas", exc_info=True)
            return {}
    except Exception:
        logger.debug("Failed to read response tool schemas", exc_info=True)
        return {}

    resolved: dict[str, dict[str, Any]] = {}
    if isinstance(schemas, list):
        for schema in schemas:
            if not isinstance(schema, dict):
                continue
            name = schema.get("name")
            if isinstance(name, str) and name.strip():
                resolved[name.strip()] = schema
            function_payload = schema.get("function")
            if isinstance(function_payload, dict):
                function_name = function_payload.get("name")
                if isinstance(function_name, str) and function_name.strip():
                    resolved[function_name.strip()] = {
                        **schema,
                        "parameters": function_payload.get("parameters"),
                    }
    return resolved


def _get_last_provider_error(api_client: Any) -> Optional[LLMError]:
    try:
        getter = getattr(api_client, "get_last_error", None)
        provider_error = getter() if callable(getter) else None
    except Exception:
        return None
    return provider_error if isinstance(provider_error, LLMError) else None


def _get_last_request_lifecycle(api_client: Any) -> Optional[LLMRequestLifecycle]:
    """Return the last request lifecycle from the client or its handler."""
    for source in (api_client, getattr(api_client, "client_handler", None)):
        getter = getattr(source, "get_last_request_lifecycle", None)
        if not callable(getter):
            continue
        try:
            lifecycle = getter()
        except Exception:
            logger.debug("Failed to read the request lifecycle", exc_info=True)
            continue
        if isinstance(lifecycle, LLMRequestLifecycle):
            return lifecycle
    return None


def _get_last_call_result(api_client: Any) -> Optional[LLMCallResult]:
    try:
        getter = getattr(api_client, "get_last_response_result", None)
        result = getter() if callable(getter) else None
    except Exception:
        return None
    return result if isinstance(result, LLMCallResult) else None


async def _get_response_result(
    *,
    api_client: Any,
    messages: List[Dict[str, Any]],
    stream: Optional[bool],
    stream_callback: Optional[Callable[..., Any]],
    extra_kwargs: Dict[str, Any],
) -> LLMCallResult:
    result_getter = getattr(api_client, "get_response_result", None)
    if callable(result_getter):
        result = await result_getter(
            messages,
            stream=stream,
            stream_callback=stream_callback,
            **extra_kwargs,
        )
        if isinstance(result, LLMCallResult):
            return result

    text = await api_client.get_response(
        messages,
        stream=stream,
        stream_callback=stream_callback,
        **extra_kwargs,
    )
    result = _get_last_call_result(api_client)
    if result is not None:
        return result
    lifecycle = _get_last_request_lifecycle(api_client)
    provider_error = _get_last_provider_error(api_client) or (
        lifecycle.error if lifecycle is not None else None
    )
    return LLMCallResult(
        text=str(text or ""),
        status=classify_call_outcome(
            lifecycle_status=lifecycle.status if lifecycle is not None else None,
            error=provider_error,
        ),
        error=provider_error,
        lifecycle=lifecycle,
    )


def _call_result_failed(result: Optional[LLMCallResult]) -> bool:
    return isinstance(result, LLMCallResult) and result.status in {
        LLMCallStatus.RETRYABLE_ERROR,
        LLMCallStatus.FATAL_ERROR,
        LLMCallStatus.CANCELLED,
    }


def _raise_provider_failure(
    result: Optional[LLMCallResult],
    provider_error: Optional[LLMError],
) -> None:
    error = (
        result.error
        if isinstance(result, LLMCallResult) and isinstance(result.error, LLMError)
        else provider_error
    )
    if error is None:
        error = LLMError(
            message="Provider request failed",
            category=ErrorCategory.UNKNOWN,
            retryable=False,
        )
    raise LLMProviderError(error)


def _is_provider_error_response(response: Optional[str]) -> bool:
    if not isinstance(response, str):
        return False
    stripped = response.strip()
    return stripped.startswith("[Error:") or stripped.startswith("Error:")


def should_retry_provider_failure(
    *,
    provider_error: Optional[LLMError],
    response: Optional[str],
    streamed_assistant_chunk: bool,
    pending_tool_call: bool,
) -> bool:
    """Return whether a failed provider call is safe to replay once."""

    if provider_error is None or not provider_error.retryable:
        return False
    if streamed_assistant_chunk or pending_tool_call:
        return False
    if response and response.strip() and not _is_provider_error_response(response):
        return False
    return True


def _get_tool_payload(
    tool_manager: Any,
    *,
    include_web_search: bool,
) -> List[Dict[str, Any]]:
    tools_getter = getattr(tool_manager, "get_responses_tools", None)
    if not callable(tools_getter):
        return []
    signature = inspect.signature(tools_getter)
    accepts_include_web_search = "include_web_search" in signature.parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )
    if accepts_include_web_search:
        tools_payload = tools_getter(include_web_search=include_web_search)
    else:
        tools_payload = tools_getter()
    return list(tools_payload or [])


def _native_tool_name(tool: Dict[str, Any]) -> str:
    function_payload = tool.get("function")
    if isinstance(function_payload, dict):
        return str(function_payload.get("name") or tool.get("name") or "")
    return str(tool.get("name") or "")


def _filter_native_loop_control_tools(
    tools_payload: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Remove model-callable loop controls from native provider schemas."""

    filtered: List[Dict[str, Any]] = []
    omitted: set[str] = set()
    for tool in tools_payload:
        if not isinstance(tool, dict):
            continue
        tool_name = _native_tool_name(tool)
        if tool_name in _NATIVE_RESPONSE_COMPLETION_TOOLS:
            omitted.add(tool_name)
            continue
        filtered.append(tool)

    if omitted:
        logger.debug(
            "Omitted native response completion tool(s) from provider schema: %s",
            sorted(omitted),
        )
    return filtered


_PARALLEL_TOOL_CALL_ALLOWLIST_MARKERS: tuple[str, ...] = (
    "claude-3-5",
    "claude-3.5",
    "claude-3-7",
    "claude-3.7",
    "claude-sonnet-4",
    "claude-opus-4",
    "claude-haiku-4",
    "claude-4",
    "claude-5",
    "gpt-4o",
    "gpt-4.1",
    "gpt-5",
    "o3",
    "o4",
    "gemini-2.5",
    "gemini-3",
    "gemini-4",
    "deepseek-v3",
    "deepseek-v4",
    "deepseek-chat",
    "deepseek-reasoner",
    "glm-4.5",
    "glm-5",
    "qwen3",
    "qwen-3",
    "grok-3",
    "grok-4",
)


def _parallel_tool_concurrency() -> int:
    """Return max concurrent tools for read-only/disjoint waves (0 = serial)."""
    raw = (
        os.getenv("PENGUIN_PARALLEL_TOOLS")
        or os.getenv("PENGUIN_PARALLEL_TOOL_CALLS")
        or ""
    ).strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return 0
    if raw in {"", "1", "true", "yes", "on"}:
        return 8
    try:
        return max(0, min(int(raw), 32))
    except ValueError:
        return 8


def model_supports_parallel_tool_calls(model_config: Any) -> bool:
    """Return whether ``model_config`` is allowlisted for ``parallel_tool_calls``."""
    raw = (
        os.getenv("PENGUIN_PARALLEL_TOOLS")
        or os.getenv("PENGUIN_PARALLEL_TOOL_CALLS")
        or ""
    ).strip().lower()
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"} or raw.isdigit():
        return int(raw) > 0 if raw.isdigit() else True

    model_name = str(getattr(model_config, "model", "") or "").strip().lower()
    if not model_name:
        return False
    return any(marker in model_name for marker in _PARALLEL_TOOL_CALL_ALLOWLIST_MARKERS)


def prepare_native_tool_kwargs(model_config: Any, tool_manager: Any) -> Dict[str, Any]:
    """Build native tool kwargs for providers that support structured tool calls."""

    extra_kwargs: Dict[str, Any] = {}
    if model_config is None:
        return extra_kwargs

    tool_format = native_tool_format(model_config)
    if not tool_format:
        return extra_kwargs

    tools_payload = _get_tool_payload(
        tool_manager,
        include_web_search=tool_format == "openai_responses",
    )
    tools_payload = _filter_native_loop_control_tools(tools_payload)
    if not tools_payload:
        return extra_kwargs

    if tool_format == "openai_responses":
        normalized_tools = normalize_openai_responses_tools(tools_payload)
        if not normalized_tools:
            return extra_kwargs
        setattr(model_config, "interrupt_on_tool_call", True)
        extra_kwargs["tools"] = normalized_tools
        extra_kwargs["tool_choice"] = normalize_openai_responses_tool_choice("auto")
        return extra_kwargs

    if tool_format == "openai_chat":
        normalized_tools = normalize_openai_chat_tools(tools_payload)
        if not normalized_tools:
            return extra_kwargs
        setattr(model_config, "interrupt_on_tool_call", True)
        extra_kwargs["tools"] = normalized_tools
        extra_kwargs["tool_choice"] = normalize_openai_chat_tool_choice("auto")
        extra_kwargs["parallel_tool_calls"] = model_supports_parallel_tool_calls(
            model_config
        )
        return extra_kwargs

    if tool_format == "anthropic":
        normalized_tools = normalize_anthropic_tools(tools_payload)
        if not normalized_tools:
            return extra_kwargs
        setattr(model_config, "interrupt_on_tool_call", True)
        extra_kwargs["tools"] = normalized_tools
        extra_kwargs["tool_choice"] = {"type": "auto"}
        return extra_kwargs

    return extra_kwargs


def prepare_responses_tool_kwargs(
    model_config: Any, tool_manager: Any
) -> Dict[str, Any]:
    """Backward-compatible wrapper for native tool kwargs preparation."""

    return prepare_native_tool_kwargs(model_config, tool_manager)


def handler_has_pending_tool_call(api_client: Any) -> bool:
    """Return whether the active handler captured a tool call to execute."""

    try:
        handler = getattr(api_client, "client_handler", None)
        checker = getattr(handler, "has_pending_tool_call", None)
        if callable(checker):
            return bool(checker())
    except Exception:
        return False
    return False


def build_empty_response_diagnostics(
    *,
    messages: List[Dict[str, Any]],
    raw_response: Optional[str],
    model_config: Any = None,
    provider_error: Any = None,
    handler: Any = None,
) -> Dict[str, Any]:
    """Build detailed diagnostics for empty provider responses."""

    diagnostics: Dict[str, Any] = {
        "raw_response": repr(raw_response) if raw_response else "(None)",
        "response_length": len(raw_response) if raw_response else 0,
    }

    try:
        diagnostics["message_count"] = len(messages)
        diagnostics["total_chars"] = sum(
            len(str(m.get("content", ""))) for m in messages
        )
        diagnostics["approx_tokens"] = diagnostics["total_chars"] // 4
    except Exception:
        diagnostics["message_stats_error"] = "Failed to compute message stats"

    try:
        if model_config:
            diagnostics["model"] = getattr(model_config, "model", "unknown")
            diagnostics["provider"] = getattr(model_config, "provider", "unknown")
            diagnostics["max_context_window_tokens"] = getattr(
                model_config,
                "max_context_window_tokens",
                None,
            )
            diagnostics["max_output_tokens"] = getattr(
                model_config,
                "max_output_tokens",
                None,
            )
    except Exception:
        diagnostics["model_config_error"] = "Failed to get model config"

    api_error_detected = False
    error_type = "unknown"
    error_detail = None

    if provider_error is not None:
        api_error_detected = True
        error_type = getattr(
            getattr(provider_error, "category", None), "value", "unknown"
        )
        error_detail = getattr(provider_error, "message", None)
        diagnostics["handler_error"] = error_detail
        retry_after = getattr(provider_error, "retry_after_seconds", None)
        if retry_after is not None:
            diagnostics["retry_after_seconds"] = retry_after
    elif raw_response:
        stripped = raw_response.strip()
        if stripped.startswith("[Error:"):
            api_error_detected = True
            error_detail = stripped
            if "context" in stripped.lower() or "token" in stripped.lower():
                error_type = "context_window_exceeded"
            elif "quota" in stripped.lower() or "credit" in stripped.lower():
                error_type = "quota_exceeded"
            elif "rate" in stripped.lower() or "429" in stripped:
                error_type = "rate_limited"
            elif "auth" in stripped.lower() or "key" in stripped.lower():
                error_type = "authentication_error"
            elif "model" in stripped.lower() and "not found" in stripped.lower():
                error_type = "model_not_found"
            else:
                error_type = "api_error"

    diagnostics["api_error_detected"] = api_error_detected
    diagnostics["error_type"] = error_type
    if error_detail:
        diagnostics["error_detail"] = error_detail

    try:
        if handler is not None:
            last_error = getattr(handler, "last_error", None) or getattr(
                handler, "_last_error", None
            )
            if last_error:
                diagnostics["handler_error"] = str(last_error)
    except Exception:
        pass

        # TODO: review these user messages for clarity and helpfulness, and consider adding more specific guidance based on error type and diagnostics
    user_messages = {
        "context_window_exceeded": (
            f"Context window exceeded. Your conversation has ~{diagnostics.get('approx_tokens', '?')} tokens "
            "but the model limit may be lower."
        ),
        "quota_exceeded": "API quota/credits exceeded. Check your account balance and billing status.",
        "rate_limit": "Rate limit exceeded. Wait a moment and try again, or reduce request frequency.",
        "rate_limited": "Rate limit exceeded. Wait a moment and try again, or reduce request frequency.",
        "bad_request": (
            f"LLM upstream rejected the request. {error_detail or 'Check request parameters and token limits.'}"
        ),
        "provider_unavailable": "LLM upstream is unavailable. Wait a moment and try again.",
        "network": "LLM network request failed. Check connectivity and retry.",
        "timeout": "LLM request timed out. Wait a moment and try again.",
        "auth": "LLM authentication failed. Reconnect or check credentials.",
        "authentication_error": "API authentication failed. Check your API key is valid and properly configured.",
        "model_not_found": (
            f"Model '{diagnostics.get('model', 'unknown')}' not found. Check the model name is correct and you have access to it."
        ),
        "api_error": (
            f"API returned an error: {error_detail or 'Unknown error'}. Check the API status and your request parameters."
        ),
        "unknown": (
            f"Model returned empty response after retry. Conversation has {diagnostics.get('message_count', '?')} messages, "
            f"~{diagnostics.get('approx_tokens', '?')} tokens. Possible causes: (1) Context too large, (2) API issue, (3) Model refusing to respond."
        ),
    }
    diagnostics["user_message"] = user_messages.get(
        error_type, user_messages["unknown"]
    )
    diagnostics["summary"] = (
        f"Empty response from {diagnostics.get('model', 'unknown')} "
        f"(type={error_type}, msgs={diagnostics.get('message_count', '?')}, "
        f"tokens≈{diagnostics.get('approx_tokens', '?')})"
    )
    return diagnostics


async def call_with_retry(
    *,
    api_client: Any,
    messages: List[Dict[str, Any]],
    streaming: Optional[bool],
    stream_callback: Optional[Callable[..., Any]],
    extra_kwargs: Dict[str, Any],
    model_config: Any = None,
    usage_callback: Optional[Callable[[Dict[str, Any]], Any]] = None,
) -> str:
    """Call provider once, retrying one time for empty non-tool responses."""

    streamed_assistant_chunk = False
    replayed_retry_response = False

    async def _attempt(
        *,
        stream: Optional[bool],
        callback: Optional[Callable[..., Any]],
        kwargs: Dict[str, Any],
    ) -> LLMCallResult:
        try:
            return await _get_response_result(
                api_client=api_client,
                messages=messages,
                stream=stream,
                stream_callback=callback,
                extra_kwargs=kwargs,
            )
        finally:
            if usage_callback is not None:
                handler = getattr(api_client, "client_handler", None)
                getter = getattr(handler, "get_last_usage", None)
                try:
                    usage = getter() if callable(getter) else {}
                except Exception:
                    logger.warning(
                        "Failed to collect provider usage after an LLM attempt",
                        exc_info=True,
                    )
                    usage = {}
                try:
                    callback_result = usage_callback(
                        dict(usage) if isinstance(usage, dict) else {}
                    )
                    if inspect.isawaitable(callback_result):
                        await callback_result
                except Exception:
                    logger.warning(
                        "Failed to report provider usage after an LLM attempt",
                        exc_info=True,
                    )

    async def _tracked_stream_callback(
        chunk: str, message_type: str = "assistant"
    ) -> None:
        nonlocal streamed_assistant_chunk
        if chunk and message_type == "assistant":
            streamed_assistant_chunk = True
        if stream_callback is None:
            return
        if asyncio.iscoroutinefunction(stream_callback):
            await stream_callback(chunk, message_type)
            return
        try:
            stream_callback(chunk, message_type)
        except TypeError:
            stream_callback(chunk)

    call_result = await _attempt(
        stream=streaming,
        callback=(
            _tracked_stream_callback
            if streaming and stream_callback
            else stream_callback
        ),
        kwargs=extra_kwargs,
    )
    assistant_response = call_result.text

    pending_tool_call = handler_has_pending_tool_call(api_client)
    provider_error = call_result.error or _get_last_provider_error(api_client)
    if _call_result_failed(call_result):
        if should_retry_provider_failure(
            provider_error=provider_error,
            response=assistant_response,
            streamed_assistant_chunk=streamed_assistant_chunk,
            pending_tool_call=pending_tool_call,
        ):
            call_result = await _attempt(
                stream=False,
                callback=None,
                kwargs=dict(extra_kwargs),
            )
            assistant_response = call_result.text
        else:
            _raise_provider_failure(call_result, provider_error)
        if (
            streaming
            and stream_callback
            and assistant_response
            and assistant_response.strip()
            and call_result.succeeded
        ):
            await _tracked_stream_callback(assistant_response, "assistant")
            replayed_retry_response = True
        pending_tool_call = handler_has_pending_tool_call(api_client)
        provider_error = call_result.error or _get_last_provider_error(api_client)
        if _call_result_failed(call_result):
            _raise_provider_failure(call_result, provider_error)

    if not assistant_response or not assistant_response.strip():
        if streamed_assistant_chunk:
            return assistant_response or ""
        if pending_tool_call:
            return assistant_response or ""
        call_result = await _attempt(
            stream=False,
            callback=None,
            kwargs=dict(extra_kwargs),
        )
        assistant_response = call_result.text
        if (
            streaming
            and stream_callback
            and assistant_response
            and assistant_response.strip()
            and call_result.succeeded
        ):
            await _tracked_stream_callback(assistant_response, "assistant")
            replayed_retry_response = True
        pending_tool_call = handler_has_pending_tool_call(api_client)
        provider_error = call_result.error or _get_last_provider_error(api_client)
        if _call_result_failed(call_result):
            _raise_provider_failure(call_result, provider_error)

    if not assistant_response or not assistant_response.strip():
        if pending_tool_call:
            return assistant_response or ""
        diagnostics = build_empty_response_diagnostics(
            messages=messages,
            raw_response=assistant_response,
            model_config=model_config,
            provider_error=provider_error,
            handler=getattr(api_client, "client_handler", None),
        )
        raise LLMEmptyResponseError(diagnostics["user_message"])

    if (
        streaming
        and stream_callback
        and assistant_response
        and assistant_response.strip()
        and not streamed_assistant_chunk
        and not replayed_retry_response
    ):
        await _tracked_stream_callback(assistant_response, "assistant")

    return assistant_response


async def execute_pending_tool_call(
    *,
    api_client: Any,
    tool_manager: Any,
    persist_action_result: Callable[[Dict[str, Any], Dict[str, Any]], None],
    persist_tool_call_record: Optional[Callable[[ToolCall], None]] = None,
    persist_tool_result_record: Optional[Callable[[ToolCall, ToolResult], None]] = None,
    execution_policy: Optional[ToolExecutionPolicy] = None,
    emit_action_start: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    emit_action_result: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    emit_tool_timeline: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
) -> Optional[Dict[str, Any]]:
    """Execute a pending provider-captured tool call using generic hooks."""

    results = await execute_pending_tool_calls(
        api_client=api_client,
        tool_manager=tool_manager,
        persist_action_result=persist_action_result,
        persist_tool_call_record=persist_tool_call_record,
        persist_tool_result_record=persist_tool_result_record,
        execution_policy=execution_policy,
        emit_action_start=emit_action_start,
        emit_action_result=emit_action_result,
        emit_tool_timeline=emit_tool_timeline,
    )
    return results[0] if results else None


async def _call_pending_tool_getter(getter: Any) -> Any:
    """Call a sync or async pending-tool getter."""

    if not callable(getter):
        return None
    result = getter()
    if asyncio.iscoroutine(result):
        return await result
    return result


async def _get_and_clear_pending_tool_infos(api_client: Any) -> List[Dict[str, Any]]:
    """Return all provider-captured tool calls from the active handler."""

    handler = getattr(api_client, "client_handler", None)
    try:
        plural_getter = getattr(handler, "get_and_clear_pending_tool_calls", None)
        tool_infos = await _call_pending_tool_getter(plural_getter)
    except Exception:
        logger.exception(
            "Failed to read pending tool calls from api_client=%r handler=%r "
            "via get_and_clear_pending_tool_calls",
            api_client,
            handler,
        )
        raise
    if isinstance(tool_infos, list):
        return [item for item in tool_infos if isinstance(item, dict)]
    if isinstance(tool_infos, dict):
        return [tool_infos]

    try:
        singular_getter = getattr(handler, "get_and_clear_last_tool_call", None)
        tool_info = await _call_pending_tool_getter(singular_getter)
    except Exception:
        logger.exception(
            "Failed to read pending tool call from api_client=%r handler=%r "
            "via get_and_clear_last_tool_call",
            api_client,
            handler,
        )
        raise

    return [tool_info] if isinstance(tool_info, dict) else []


async def _execute_ordered_batch_parent(
    *,
    parent_call: ToolCall,
    tool_manager: Any,
    available_tool_names: Optional[set[str]],
    available_tool_schemas: Optional[dict[str, dict[str, Any]]],
    metadata_getter: Optional[Callable[[str], Dict[str, Any]]],
    base_policy: ToolExecutionPolicy,
    persist_tool_call_record: Optional[Callable[[ToolCall], None]],
    persist_tool_result_record: Optional[Callable[[ToolCall, ToolResult], None]],
    emit_action_start: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    emit_action_result: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    emit_tool_timeline: Optional[Callable[[Dict[str, Any]], Awaitable[None]]],
    event_metadata: Dict[str, Any],
    image_action_results: List[Dict[str, Any]],
) -> ToolResult:
    """Execute one model-visible ordered batch and return its parent result."""

    plan = parse_ordered_tool_batch_plan(
        parent_call,
        available_tool_names=available_tool_names,
        available_tool_schemas=available_tool_schemas,
    )
    if plan.error:
        return ordered_tool_batch_preflight_error_result(parent_call, plan)

    child_calls = [
        tool_call_with_schedule_metadata(
            child_call,
            metadata_getter(child_call.name) if callable(metadata_getter) else None,
        )
        for child_call in plan.tool_calls
    ]
    plan = OrderedToolBatchPlan(
        parent_call_id=plan.parent_call_id,
        stop_on_error=plan.stop_on_error,
        tool_calls=tuple(child_calls),
        error=plan.error,
    )

    if persist_tool_call_record is not None:
        for child_call in child_calls:
            persist_tool_call_record(child_call)

    if emit_action_start is not None:
        for child_call in child_calls:
            await emit_action_start(
                {
                    "id": child_call.id,
                    "type": child_call.name,
                    "action": child_call.name,
                    "params": (
                        json.dumps(child_call.arguments, sort_keys=True)
                        if isinstance(child_call.arguments, dict)
                        else str(child_call.arguments)
                    ),
                    "metadata": {
                        **event_metadata,
                        "source": "ordered_tool_batch_child",
                        "parent_tool_call_id": parent_call.id,
                    },
                }
            )

    async def _execute_child(child_call: ToolCall) -> Any:
        child_args = (
            child_call.arguments if isinstance(child_call.arguments, dict) else {}
        )
        return await _execute_tool_with_manager(
            tool_manager,
            child_call.name,
            child_args,
            tool_call_id=child_call.id,
        )

    child_results = await execute_tool_calls_ordered(
        child_calls,
        _execute_child,
        policy=ToolExecutionPolicy(
            max_calls=(
                base_policy.max_calls
                if base_policy.max_calls is not None
                else len(child_calls)
            ),
            catch_exceptions=True,
            stop_on_error=plan.stop_on_error,
            max_output_chars=base_policy.max_output_chars,
            artifact_dir=base_policy.artifact_dir,
            truncation_direction=base_policy.truncation_direction,
        ),
    )

    for child_call, child_result in zip(child_calls, child_results):
        if persist_tool_result_record is not None:
            persist_tool_result_record(child_call, child_result)
        legacy_child_result = legacy_action_result_from_tool_result(child_result)
        image_action_results.append(
            {**(child_result.structured_output or {}), **legacy_child_result}
        )
        child_metadata = {
            **event_metadata,
            "source": "ordered_tool_batch_child",
            "parent_tool_call_id": parent_call.id,
        }
        if emit_action_result is not None:
            await emit_action_result(
                {
                    "id": child_call.id,
                    "status": legacy_child_result["status"],
                    "result": legacy_child_result["result"],
                    "action": legacy_child_result["action"],
                    "metadata": child_metadata,
                }
            )
        if emit_tool_timeline is not None:
            await emit_tool_timeline(
                {
                    **legacy_child_result,
                    "tool_call_id": child_call.id,
                    "metadata": child_metadata,
                }
            )

    return ordered_tool_batch_result_from_results(parent_call, plan, child_results)


def eager_tool_calls_enabled(settings: Any = None) -> bool:
    """Return whether eager mid-stream read-only tool dispatch is enabled.

    Controlled by ``PENGUIN_EAGER_TOOLS`` / ``PENGUIN_EAGER_TOOL_CALLS`` env
    vars or ``EngineSettings.eager_tool_calls``.
    """
    raw = (
        os.getenv("PENGUIN_EAGER_TOOLS")
        or os.getenv("PENGUIN_EAGER_TOOL_CALLS")
        or ""
    ).strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return bool(getattr(settings, "eager_tool_calls", False))


class EagerReadDispatcher:
    """Dispatches ``READ_ONLY`` tool calls immediately as ``ToolCallAccumulator`` closes them.

    Includes L0 read-only shell commands classified by ``ResourceArbiter``.
    Attach via ``accumulator.set_on_call_ready(dispatcher.on_call_ready)``
    before streaming, then pass ``dispatcher.prefetched`` into
    ``execute_pending_tool_calls`` so already-completed reads are reused in
    exact provider order.
    """

    def __init__(
        self,
        *,
        tool_manager: Any,
        arbiter: Optional[ResourceArbiter] = None,
        policy: Optional[ToolExecutionPolicy] = None,
    ) -> None:
        self._tool_manager = tool_manager
        self.arbiter = arbiter or ResourceArbiter()
        self._policy = policy or ToolExecutionPolicy(catch_exceptions=True)
        self.prefetched: Dict[str, asyncio.Task[ToolResult]] = {}
        self.started_at_ms: Dict[str, float] = {}
        self._t0 = time.perf_counter()

    def on_call_ready(self, raw_call: Dict[str, Any]) -> None:
        """Callback for ``ToolCallAccumulator`` when a streamed call closes."""
        tc = tool_call_from_responses_info(raw_call)
        if tc is None or tc.id in self.prefetched:
            return
        tier, _ = classify_tool_concurrency(tc.name, tc.arguments)
        if tier != ToolConcurrencyClass.READ_ONLY:
            return
        if tc.name in {"execute_command", "bash", "run_command"}:
            # Never eagerly dispatch shell commands mid-stream unless the session
            # is already in full_access mode, so we never trigger an approval
            # prompt before the stream finishes and action_start is emitted.
            exec_ctx = get_current_execution_context()
            if exec_ctx is None or exec_ctx.permission_mode != "full_access":
                return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        parsed_args: Dict[str, Any] = {}
        if isinstance(tc.arguments, dict):
            parsed_args = tc.arguments
        elif isinstance(tc.arguments, str) and tc.arguments.strip():
            try:
                loaded = json.loads(tc.arguments)
                if isinstance(loaded, dict):
                    parsed_args = loaded
            except Exception:
                parsed_args = {}

        self.started_at_ms[tc.id] = (time.perf_counter() - self._t0) * 1000.0

        async def _run() -> ToolResult:
            async with self.arbiter.acquire(tc.name, parsed_args):
                from penguin.tools.runtime import execute_tool_calls_serially

                async def _exec(call: ToolCall) -> Any:
                    return await _execute_tool_with_manager(
                        self._tool_manager,
                        call.name,
                        parsed_args,
                        tool_call_id=call.id,
                    )

                results = await execute_tool_calls_serially(
                    [tc], _exec, policy=self._policy
                )
                return results[0]

        self.prefetched[tc.id] = loop.create_task(_run())

    def cancel_all(self) -> None:
        """Cancel any in-flight eager tasks if the provider stream aborts."""
        for task in self.prefetched.values():
            if not task.done():
                task.cancel()


async def execute_pending_tool_calls(
    *,
    api_client: Any,
    tool_manager: Any,
    persist_action_result: Callable[[Dict[str, Any], Dict[str, Any]], None],
    persist_tool_call_record: Optional[Callable[[ToolCall], None]] = None,
    persist_tool_result_record: Optional[Callable[[ToolCall, ToolResult], None]] = None,
    execution_policy: Optional[ToolExecutionPolicy] = None,
    emit_action_start: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    emit_action_result: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    emit_tool_timeline: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    persist_image_artifacts: Optional[Callable[[Dict[str, Any]], None]] = None,
    eager_prefetched: Optional[Dict[str, asyncio.Task[ToolResult]]] = None,
    arbiter: Optional[ResourceArbiter] = None,
    emit_elastic_event: Optional[
        Callable[[str, Dict[str, Any]], Awaitable[None]]
    ] = None,
) -> List[Dict[str, Any]]:
    """Execute all pending provider-captured tool calls using generic hooks."""

    tool_infos = await _get_and_clear_pending_tool_infos(api_client)
    metadata_getter = getattr(tool_manager, "get_tool_runtime_metadata", None)
    tool_calls = [
        tool_call_with_schedule_metadata(
            tool_call,
            metadata_getter(tool_call.name) if callable(metadata_getter) else None,
        )
        for tool_call in (
            tool_call_from_responses_info(tool_info) for tool_info in tool_infos
        )
        if tool_call is not None
    ]
    if not tool_calls:
        return []

    if len({call.id for call in tool_calls}) != len(tool_calls):
        # The dispatch argument map is keyed by call ID. A collision would
        # send the last payload under the first invocation's intent.
        if tracking_actions():
            raise stop_actions("action_identity_conflict")
    batch_started = time.perf_counter()
    logger.info(
        "llm.tool_batch.start provider=%s model=%s count=%s names=%s args_chars=%s",
        getattr(getattr(api_client, "model_config", None), "provider", None),
        getattr(getattr(api_client, "model_config", None), "model", None),
        len(tool_calls),
        [tool_call.name for tool_call in tool_calls],
        sum(_tool_arguments_chars(tool_call.arguments) for tool_call in tool_calls),
    )

    if persist_tool_call_record is not None:
        for tool_call in tool_calls:
            persist_tool_call_record(tool_call)

    parsed_args_by_id: Dict[str, Dict[str, Any]] = {}
    raw_args_by_id: Dict[str, str] = {}
    for tool_call in tool_calls:
        raw_args = tool_call.arguments
        if isinstance(raw_args, dict):
            parsed_args = raw_args
            raw_args_text = json.dumps(raw_args, sort_keys=True)
        else:
            raw_args_text = raw_args if isinstance(raw_args, str) else str(raw_args)
            try:
                parsed_args = (
                    json.loads(raw_args_text)
                    if isinstance(raw_args_text, str) and raw_args_text.strip()
                    else {}
                )
            except Exception:
                parsed_args = {}
        raw_args_by_id[tool_call.id] = raw_args_text
        if not isinstance(parsed_args, dict):
            parsed_args = {}
        parsed_args_by_id[tool_call.id] = parsed_args

    visible_tool_calls = [
        tool_call for tool_call in tool_calls if tool_call.name != "finish_response"
    ]

    event_metadata = {
        "provider": getattr(
            getattr(api_client, "model_config", None), "provider", None
        ),
        "model": getattr(getattr(api_client, "model_config", None), "model", None),
        "source": "responses_tool_call",
    }

    if emit_action_start is not None:
        for tool_call in visible_tool_calls:
            await emit_action_start(
                {
                    "id": tool_call.id,
                    "type": tool_call.name,
                    "action": tool_call.name,
                    "params": raw_args_by_id.get(tool_call.id, ""),
                    "metadata": event_metadata,
                }
            )

    try:
        base_policy = execution_policy or ToolExecutionPolicy(catch_exceptions=True)
        known_tool_names = _available_tool_names(tool_manager)
        known_tool_schemas = _available_tool_schemas(tool_manager)

        image_action_results: List[Dict[str, Any]] = []

        async def _execute_scheduled_tool_call(
            current_tool_call: ToolCall,
        ) -> Any:
            if current_tool_call.name == ORDERED_TOOL_BATCH_NAME:
                return await _execute_ordered_batch_parent(
                    parent_call=current_tool_call,
                    tool_manager=tool_manager,
                    available_tool_names=known_tool_names,
                    available_tool_schemas=known_tool_schemas,
                    metadata_getter=metadata_getter,
                    base_policy=base_policy,
                    persist_tool_call_record=persist_tool_call_record,
                    persist_tool_result_record=persist_tool_result_record,
                    emit_action_start=emit_action_start,
                    emit_action_result=emit_action_result,
                    emit_tool_timeline=emit_tool_timeline,
                    event_metadata=event_metadata,
                    image_action_results=image_action_results,
                )
            return await _execute_tool_with_manager(
                tool_manager,
                current_tool_call.name,
                parsed_args_by_id.get(current_tool_call.id, {}),
                tool_call_id=current_tool_call.id,
            )

        batch_policy = ToolExecutionPolicy(
            max_calls=(
                base_policy.max_calls
                if base_policy.max_calls is not None
                else len(tool_calls)
            ),
            catch_exceptions=base_policy.catch_exceptions,
            stop_on_error=base_policy.stop_on_error,
            max_output_chars=base_policy.max_output_chars,
            artifact_dir=base_policy.artifact_dir,
            truncation_direction=base_policy.truncation_direction,
        )
        from penguin.core_runtime.elastic_cores import (
            ElasticWaveTracker,
            clear_session_elastic_emitter,
            elastic_cores_enabled,
            elastic_llm_cores_enabled,
            set_session_elastic_emitter,
        )
        from penguin.tools.runtime import select_tool_calls_for_policy

        active_tool_calls = select_tool_calls_for_policy(tool_calls, batch_policy)
        parallel_limit = _parallel_tool_concurrency()
        prefetched_map = eager_prefetched or {}
        call_index_by_id = {tc.id: idx for idx, tc in enumerate(active_tool_calls)}

        wave_tracker: Optional[ElasticWaveTracker] = None
        if (elastic_cores_enabled() or elastic_llm_cores_enabled()) and (
            len(active_tool_calls) > 1
            or bool(prefetched_map)
            or any(
                tc.name in {"run_tool_dag", "execute_command", "process_poll", "elastic_fanout"}
                for tc in active_tool_calls
            )
        ):
            exec_ctx = get_current_execution_context()
            wave_sid = str(
                (exec_ctx.session_id or exec_ctx.conversation_id)
                if exec_ctx is not None
                else "default"
            )
            wave_tracker = ElasticWaveTracker(
                session_id=wave_sid,
                emit_event=emit_elastic_event,
            )
            if emit_elastic_event is not None:
                wave_tracker.blackboard.subscribe(emit_elastic_event)
                set_session_elastic_emitter(wave_sid, emit_elastic_event)
            await wave_tracker.start_wave(len(active_tool_calls))

        async def _execute_with_elastic(current_tool_call: ToolCall) -> Any:
            if wave_tracker is None:
                return await _execute_scheduled_tool_call(current_tool_call)
            core_idx = call_index_by_id.get(current_tool_call.id, 0)
            args = parsed_args_by_id.get(current_tool_call.id, {})
            core_id = await wave_tracker.core_started(
                core_idx,
                current_tool_call.name,
                args,
                eager=False,
            )
            t0 = time.perf_counter()
            if (
                elastic_llm_cores_enabled()
                and current_tool_call.name in {"execute_command", "process_poll"}
            ):
                from penguin.core_runtime.elastic_e_cores import StallECoreSupervisor
                from penguin.tools.process_tools import compute_process_id

                exec_ctx_sup = get_current_execution_context()
                sup_sid = str(
                    (exec_ctx_sup.session_id or exec_ctx_sup.conversation_id)
                    if exec_ctx_sup is not None
                    else wave_tracker.session_id
                )
                sup_agent = str(
                    exec_ctx_sup.agent_id
                    if exec_ctx_sup is not None and exec_ctx_sup.agent_id
                    else "agent"
                )
                pid = (
                    str(args.get("process_id") or "")
                    if current_tool_call.name == "process_poll"
                    else compute_process_id((sup_sid, sup_agent), current_tool_call.id)
                )

                async def _ro_prefetch_read(rel_path: str) -> str:
                    from penguin.runtime.action_execution import dispatch_child

                    pref_out = await dispatch_child(
                        "prefetch", "read_file", {"path": rel_path},
                        lambda name, args: _execute_tool_with_manager(
                            tool_manager, name, args
                        ),
                    )
                    return str(pref_out or "")

                # Use a dedicated read-only arbiter for E1 prefetches rather than
                # the outer wave arbiter (which this coroutine may already hold
                # exclusively inside execute_tool_calls_concurrent).
                supervisor = StallECoreSupervisor(
                    session_id=sup_sid,
                    arbiter=ResourceArbiter(),
                    primary_model_config=getattr(api_client, "model_config", None),
                )
                raw_out, _ = await supervisor.supervise_tool_execution(
                    _execute_scheduled_tool_call(current_tool_call),
                    tool_name=current_tool_call.name,
                    tool_args=args,
                    call_id=current_tool_call.id,
                    process_id=pid or None,
                    process_runtime=getattr(tool_manager, "process_runtime", None),
                    read_file_fn=_ro_prefetch_read,
                    wave_tracker=wave_tracker,
                )
            else:
                raw_out = await _execute_scheduled_tool_call(current_tool_call)
            dur_ms = (time.perf_counter() - t0) * 1000.0
            tier_class, scope = classify_tool_concurrency(
                current_tool_call.name, args
            )
            is_watchdog_abort = isinstance(raw_out, dict) and bool(
                raw_out.get("watchdog_aborted")
            )
            detail = ""
            if is_watchdog_abort:
                detail = str(raw_out.get("watchdog_reason") or "L0 abort")
            elif isinstance(args, dict):
                detail = str(
                    args.get("path")
                    or args.get("file_path")
                    or args.get("command")
                    or args.get("pattern")
                    or ""
                )[:80]
            mutated_path = (
                str(scope)
                if tier_class == ToolConcurrencyClass.SCOPED_WRITE and scope
                else None
            )
            fact_key: Optional[str] = None
            fact_value: Any = None
            handle_id: Optional[str] = None
            if is_watchdog_abort:
                fact_key = f"watchdog:abort:{current_tool_call.id}"
                fact_value = detail
            elif scope and tier_class == ToolConcurrencyClass.READ_ONLY:
                fact_key = f"file:{scope}:read"
                fact_value = f"{current_tool_call.name} ok ({dur_ms:.0f}ms)"
            if isinstance(raw_out, dict) and raw_out.get("log_path"):
                handle_id = str(raw_out.get("log_path"))
            await wave_tracker.core_finished(
                core_id,
                status="aborted" if is_watchdog_abort else "done",
                elapsed_ms=dur_ms,
                detail=detail,
                mutated_path=mutated_path,
                fact_key=fact_key,
                fact_value=fact_value,
                handle_id=handle_id,
            )
            return raw_out

        try:
            if prefetched_map:
                selected_ids = {tc.id for tc in active_tool_calls}
                for call_id, task in prefetched_map.items():
                    if call_id not in selected_ids and not task.done():
                        task.cancel()
                ordered_slot: List[Optional[ToolResult]] = [None] * len(
                    active_tool_calls
                )
                remaining_pairs: List[tuple[int, ToolCall]] = []
                for idx, tc in enumerate(active_tool_calls):
                    if tc.id in prefetched_map:
                        core_id: Optional[str] = None
                        if wave_tracker is not None:
                            core_id = await wave_tracker.core_started(
                                idx,
                                tc.name,
                                parsed_args_by_id.get(tc.id, {}),
                                eager=True,
                            )
                        res = await prefetched_map[tc.id]
                        ordered_slot[idx] = res
                        if wave_tracker is not None and core_id is not None:
                            dur_ms = max(
                                0.0, (res.ended_at - res.started_at) * 1000.0
                            )
                            args = parsed_args_by_id.get(tc.id, {})
                            _, scope = classify_tool_concurrency(tc.name, args)
                            await wave_tracker.core_finished(
                                core_id,
                                status="done",
                                elapsed_ms=dur_ms,
                                detail=str(
                                    args.get("path")
                                    or args.get("command")
                                    or ""
                                )[:80],
                                fact_key=f"file:{scope}:read" if scope else None,
                                fact_value=f"eager {tc.name} ({dur_ms:.0f}ms)"
                                if scope
                                else None,
                            )
                    else:
                        remaining_pairs.append((idx, tc))
                if remaining_pairs:
                    rem_calls = [tc for _, tc in remaining_pairs]
                    if (
                        len(rem_calls) > 1
                        and parallel_limit > 1
                        and not batch_policy.stop_on_error
                    ):
                        rem_results = await execute_tool_calls_concurrent(
                            rem_calls,
                            _execute_with_elastic,
                            arbiter=arbiter or ResourceArbiter(),
                            policy=batch_policy,
                            max_concurrency=parallel_limit,
                        )
                    else:
                        rem_results = await execute_tool_calls_ordered(
                            rem_calls,
                            _execute_with_elastic,
                            policy=batch_policy,
                        )
                    for (idx, _), res in zip(remaining_pairs, rem_results):
                        ordered_slot[idx] = res
                scheduler_results = [r for r in ordered_slot if r is not None]
            elif (
                len(active_tool_calls) > 1
                and parallel_limit > 1
                and not batch_policy.stop_on_error
            ):
                scheduler_results = await execute_tool_calls_concurrent(
                    active_tool_calls,
                    _execute_with_elastic,
                    arbiter=arbiter or ResourceArbiter(),
                    policy=batch_policy,
                    max_concurrency=parallel_limit,
                )
            else:
                scheduler_results = await execute_tool_calls_ordered(
                    active_tool_calls,
                    _execute_with_elastic,
                    policy=batch_policy,
                )
        finally:
            if wave_tracker is not None:
                if emit_elastic_event is not None:
                    wave_tracker.blackboard.unsubscribe(emit_elastic_event)
                    clear_session_elastic_emitter(wave_tracker.session_id)
                await wave_tracker.finish_wave()
        if not scheduler_results:
            logger.info(
                "llm.tool_batch.done provider=%s model=%s count=%s results=0 "
                "duration_ms=%.2f",
                getattr(getattr(api_client, "model_config", None), "provider", None),
                getattr(getattr(api_client, "model_config", None), "model", None),
                len(tool_calls),
                (time.perf_counter() - batch_started) * 1000,
            )
            return []
        action_results: List[Dict[str, Any]] = []
        # Pre-compute KV-cache-safe SharedBlackboard tail delta once per wave and
        # append strictly to the final visible tool result so earlier messages
        # (and provider prefix KV caches) are never mutated.
        blackboard_tail_note = ""
        if elastic_cores_enabled() or elastic_llm_cores_enabled():
            from penguin.core_runtime.elastic_cores import (
                get_session_blackboard,
                get_session_patch_buffer,
            )

            exec_ctx_tail = get_current_execution_context()
            tail_sid = str(
                (exec_ctx_tail.session_id or exec_ctx_tail.conversation_id)
                if exec_ctx_tail is not None
                else "default"
            )
            blackboard_tail_note = await get_session_blackboard(
                tail_sid
            ).consume_tail_delta_for_prompt(
                consumer_id="C0",
                patch_buffer=get_session_patch_buffer(tail_sid),
                max_items=6,
                max_chars=600,
                high_signal_only=True,
            )

        last_visible_idx = -1
        for idx_tr, tr_item in enumerate(scheduler_results):
            src_tc = next(
                (tc for tc in tool_calls if tc.id == tr_item.call_id),
                None,
            )
            if src_tc is not None and src_tc.name != "finish_response":
                last_visible_idx = idx_tr

        for idx_tr, tool_result in enumerate(scheduler_results):
            source_tool_call = next(
                (
                    current_tool_call
                    for current_tool_call in tool_calls
                    if current_tool_call.id == tool_result.call_id
                ),
                None,
            )
            if source_tool_call is None:
                continue
            from penguin.telemetry.trace_v1 import (
                TraceV1Record,
                emit_trace_v1,
                trace_v1_enabled,
            )

            if trace_v1_enabled():
                tier_class, _ = classify_tool_concurrency(
                    source_tool_call.name, source_tool_call.arguments
                )
                exec_ms = max(
                    0.0, (tool_result.ended_at - tool_result.started_at) * 1000.0
                )
                exec_ctx = get_current_execution_context()
                emit_trace_v1(
                    TraceV1Record(
                        kind="tool_call",
                        session_id=str(
                            (exec_ctx.session_id or exec_ctx.conversation_id)
                            if exec_ctx is not None
                            else ""
                        ),
                        request_id=str(
                            exec_ctx.request_id if exec_ctx is not None else ""
                        ),
                        provider=str(event_metadata.get("provider") or ""),
                        model=str(event_metadata.get("model") or ""),
                        tool_name=source_tool_call.name,
                        call_id=source_tool_call.id,
                        concurrency_class=tier_class.value,
                        eager=source_tool_call.id in prefetched_map,
                        exec_ms=round(exec_ms, 2),
                        bytes_out=tool_result.byte_count,
                        output_hash=tool_result.output_hash,
                        status=str(tool_result.status),
                    )
                )
            if persist_tool_result_record is not None:
                persist_tool_result_record(source_tool_call, tool_result)
            suppress_ui_artifacts = source_tool_call.name == "finish_response"
            raw_args_text = raw_args_by_id.get(source_tool_call.id, "")
            tool_call_id = source_tool_call.id
            legacy_action_result = legacy_action_result_from_tool_result(tool_result)
            if (
                blackboard_tail_note
                and not suppress_ui_artifacts
                and idx_tr == last_visible_idx
            ):
                base_res = str(legacy_action_result.get("result") or "")
                legacy_action_result["result"] = (
                    f"{base_res}\n\n{blackboard_tail_note}"
                    if base_res
                    else blackboard_tail_note
                )
            structured_output = tool_result.structured_output or {}
            runtime_action_result = {
                **structured_output,
                **legacy_action_result,
                "tool_call_id": source_tool_call.id,
                "tool_arguments": raw_args_text,
                "output_hash": tool_result.output_hash,
            }
            if not suppress_ui_artifacts:
                persist_action_result(
                    legacy_action_result,
                    {
                        "tool_call_id": tool_call_id,
                        "tool_arguments": runtime_action_result["tool_arguments"],
                    },
                )
                image_action_results.append(runtime_action_result)

            if emit_action_result is not None and not suppress_ui_artifacts:
                await emit_action_result(
                    {
                        "id": tool_call_id,
                        "status": legacy_action_result["status"],
                        "result": legacy_action_result["result"],
                        "action": legacy_action_result["action"],
                        "metadata": event_metadata,
                    }
                )
            if emit_tool_timeline is not None and not suppress_ui_artifacts:
                await emit_tool_timeline(legacy_action_result)
            action_results.append(
                legacy_action_result if suppress_ui_artifacts else runtime_action_result
            )
        # Keep all tool replies adjacent before adding synthetic user images.
        if persist_image_artifacts is not None:
            for image_action_result in image_action_results:
                persist_image_artifacts(image_action_result)

        logger.info(
            "llm.tool_batch.done provider=%s model=%s count=%s results=%s "
            "duration_ms=%.2f statuses=%s",
            getattr(getattr(api_client, "model_config", None), "provider", None),
            getattr(getattr(api_client, "model_config", None), "model", None),
            len(tool_calls),
            len(action_results),
            (time.perf_counter() - batch_started) * 1000,
            [result.status for result in scheduler_results],
        )
        return action_results
    except ActionBlocked:
        raise
    except Exception as exc:
        logger.warning(
            "llm.tool_batch.error provider=%s model=%s count=%s duration_ms=%.2f "
            "error=%s",
            getattr(getattr(api_client, "model_config", None), "provider", None),
            getattr(getattr(api_client, "model_config", None), "model", None),
            len(tool_calls),
            (time.perf_counter() - batch_started) * 1000,
            exc,
        )
        if emit_action_result is not None:
            for tool_call in visible_tool_calls:
                await emit_action_result(
                    {
                        "id": tool_call.id,
                        "status": "error",
                        "result": f"Error executing action {tool_call.name}: {exc}",
                        "action": tool_call.name,
                        "metadata": event_metadata,
                    }
                )
        return []


def resolve_reasoning_payload(model_config: Any) -> Optional[Dict[str, Any]]:
    """Return normalized reasoning payload from a model config when available."""

    getter = getattr(model_config, "get_reasoning_config", None)
    if not callable(getter):
        return None
    try:
        resolved = getter()
    except Exception:
        return None
    return dict(resolved) if isinstance(resolved, dict) else None


def build_reasoning_visibility_note(
    *,
    include_reasoning: bool,
    reasoning_text: str,
    reasoning_payload: Optional[Dict[str, Any]],
    usage: Optional[Dict[str, Any]],
) -> Optional[str]:
    """Return no UI note when visible reasoning is absent."""

    del include_reasoning, reasoning_text, reasoning_payload, usage
    return None


def build_reasoning_debug_snapshot(
    *,
    api_client: Optional[Any],
    session_id: Optional[str],
    request_id: Optional[str],
    model_config: Optional[Any],
    reasoning_payload: Optional[Dict[str, Any]],
    include_reasoning: bool,
    reasoning_text: str,
    reasoning_note: Optional[str],
    usage: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Collect a persisted reasoning debug snapshot for the last request."""

    handler_snapshot: Dict[str, Any] = {}
    finish_reason = None
    if api_client is not None:
        getter = getattr(api_client, "get_reasoning_debug_snapshot", None)
        if callable(getter):
            try:
                resolved = getter()
                if isinstance(resolved, dict):
                    handler_snapshot = dict(resolved)
            except Exception:
                handler_snapshot = {}
        handler = getattr(api_client, "client_handler", None)
        finish_getter = getattr(handler, "get_last_finish_reason", None)
        if callable(finish_getter):
            try:
                finish_value = finish_getter()
                finish_reason = (
                    finish_value.value
                    if hasattr(finish_value, "value")
                    else str(finish_value)
                )
            except Exception:
                finish_reason = None

    return {
        "session_id": session_id,
        "request_id": request_id,
        "provider": getattr(model_config, "provider", None),
        "model": getattr(model_config, "model", None),
        "include_reasoning": include_reasoning,
        "reasoning_requested": bool(
            isinstance(reasoning_payload, dict) and reasoning_payload
        ),
        "reasoning_payload": dict(reasoning_payload or {}),
        "reasoning_text": reasoning_text,
        "reasoning_len": len(reasoning_text or ""),
        "reasoning_note": reasoning_note,
        "usage": dict(usage or {}),
        "finish_reason": finish_reason,
        "handler_debug": handler_snapshot,
    }


def persist_reasoning_debug_snapshot(
    core: Any,
    session_id: Optional[str],
    snapshot: Optional[Dict[str, Any]],
) -> None:
    """Persist latest reasoning debug snapshot for inspection."""

    if not isinstance(session_id, str) or not session_id.strip():
        return
    if not isinstance(snapshot, dict) or not snapshot:
        return
    snapshot_store = getattr(core, "_reasoning_debug_snapshots", None)
    if not isinstance(snapshot_store, dict):
        snapshot_store = {}
        setattr(core, "_reasoning_debug_snapshots", snapshot_store)
    snapshot_store[session_id] = dict(snapshot)


def build_reasoning_fallback_note(
    api_client: Any, usage: Optional[Dict[str, Any]] = None
) -> Optional[str]:
    """Return no fallback note when visible reasoning is absent."""

    del api_client, usage
    return None


def apply_reasoning_variant_override(
    model_config: Any,
    variant: Optional[str],
    *,
    supported_efforts: Any = None,
) -> Optional[Dict[str, Any]]:
    """Apply a temporary reasoning variant override to a model config."""

    if model_config is None:
        return None

    value = variant.strip().lower() if isinstance(variant, str) else ""
    if not value:
        return None

    snapshot = {
        "reasoning_enabled": getattr(model_config, "reasoning_enabled", False),
        "reasoning_effort": getattr(model_config, "reasoning_effort", None),
        "reasoning_max_tokens": getattr(model_config, "reasoning_max_tokens", None),
        "reasoning_exclude": getattr(model_config, "reasoning_exclude", False),
        "supports_reasoning": getattr(model_config, "supports_reasoning", None),
        "_has_supports_reasoning": hasattr(model_config, "supports_reasoning"),
    }

    if value in _REASONING_DISABLE_VARIANTS:
        model_config.reasoning_enabled = False
        model_config.reasoning_effort = None
        model_config.reasoning_max_tokens = None
        model_config.reasoning_exclude = False
        return snapshot

    provider_id = str(getattr(model_config, "provider", "") or "").strip().lower()
    model_id = str(getattr(model_config, "model", "") or "").strip()

    raw_metadata_variants = getattr(model_config, "supported_reasoning_levels", None)
    metadata_variants = model_reasoning_levels(
        provider_id, model_id, raw_metadata_variants
    )
    capability_variants = reasoning_efforts_from_metadata(supported_efforts)
    capability_declared = supported_efforts is not None
    metadata_declared = raw_metadata_variants is not None
    if capability_declared:
        supported_native_variants = capability_variants
    elif metadata_declared:
        supported_native_variants = metadata_variants
    else:
        supported_native_variants = native_reasoning_efforts(provider_id, model_id)

    if capability_declared or metadata_declared or supported_native_variants:
        if value not in supported_native_variants:
            raise UnsupportedReasoningVariantError(
                provider=provider_id,
                model=model_id,
                variant=value,
                supported=supported_native_variants,
            )

        model_config.reasoning_enabled = True
        model_config.reasoning_effort = value
        model_config.reasoning_max_tokens = None
        model_config.reasoning_exclude = False
        model_config.supports_reasoning = True
        return snapshot

    if value in _REASONING_EFFORT_VARIANTS:
        model_config.reasoning_enabled = True
        model_config.reasoning_effort = value
        model_config.reasoning_max_tokens = None
        model_config.reasoning_exclude = False
        model_config.supports_reasoning = True
        return snapshot

    if value in _REASONING_MAX_VARIANTS:
        model_config.reasoning_enabled = True
        model_config.reasoning_effort = None
        model_config.reasoning_max_tokens = 32000
        model_config.reasoning_exclude = False
        model_config.supports_reasoning = True
        return snapshot

    return None


def restore_reasoning_variant_override(
    model_config: Any, snapshot: Optional[Dict[str, Any]]
) -> None:
    """Restore model config reasoning settings from a snapshot."""

    if model_config is None or not isinstance(snapshot, dict):
        return

    model_config.reasoning_enabled = bool(snapshot.get("reasoning_enabled", False))
    model_config.reasoning_effort = snapshot.get("reasoning_effort")
    model_config.reasoning_max_tokens = snapshot.get("reasoning_max_tokens")
    model_config.reasoning_exclude = bool(snapshot.get("reasoning_exclude", False))
    if snapshot.get("_has_supports_reasoning"):
        model_config.supports_reasoning = snapshot.get("supports_reasoning")
    elif hasattr(model_config, "supports_reasoning"):
        try:
            delattr(model_config, "supports_reasoning")
        except Exception:
            pass


__all__ = [
    "apply_reasoning_variant_override",
    "build_empty_response_diagnostics",
    "build_reasoning_debug_snapshot",
    "build_reasoning_fallback_note",
    "build_reasoning_visibility_note",
    "call_with_retry",
    "execute_pending_tool_call",
    "EagerReadDispatcher",
    "eager_tool_calls_enabled",
    "execute_pending_tool_calls",
    "model_supports_parallel_tool_calls",
    "handler_has_pending_tool_call",
    "persist_reasoning_debug_snapshot",
    "prepare_native_tool_kwargs",
    "prepare_responses_tool_kwargs",
    "resolve_reasoning_payload",
    "restore_reasoning_variant_override",
]
