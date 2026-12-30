from __future__ import annotations

import math
from collections.abc import Iterable
from copy import deepcopy
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Union

from .contracts import ErrorCategory, FinishReason, LLMError
from .local_endpoint import LOCAL_PROVIDERS

if TYPE_CHECKING:
    from .model_config import ModelConfig


OPENAI_COMPATIBLE_PROVIDER = "openai_compatible"
OPENAI_COMPATIBLE_PROVIDER_ALIASES = {
    "openai_compatible",
    "openai-compatible",
    "openai_compat",
}
VALID_CLIENT_PREFERENCES = {"native", "litellm", "openrouter", "link"}
MAX_RETRY_AFTER_SECONDS = 60.0


def normalize_provider_name(provider: str) -> str:
    """Return a canonical internal provider identifier."""

    normalized = str(provider or "").strip().lower().replace("-", "_")
    if normalized in OPENAI_COMPATIBLE_PROVIDER_ALIASES:
        return OPENAI_COMPATIBLE_PROVIDER
    return normalized


def is_openai_compatible_provider(provider: str) -> bool:
    """Return whether the provider should use the OpenAI-compatible path."""

    return normalize_provider_name(provider) == OPENAI_COMPATIBLE_PROVIDER


def normalize_client_preference(client_preference: str) -> str:
    """Return a canonical client preference with safe defaulting."""

    normalized = str(client_preference or "").strip().lower()
    if normalized in VALID_CLIENT_PREFERENCES:
        return normalized
    return "openrouter"


def canonicalize_native_model_name(
    model: str,
    provider: str,
    client_preference: str,
) -> str:
    """Strip redundant provider prefixes for native-compatible adapters."""

    model_value = str(model or "").strip()
    if not model_value:
        return model_value

    if normalize_client_preference(client_preference) != "native":
        return model_value

    provider_name = normalize_provider_name(provider)
    if provider_name not in {"openai", "anthropic", OPENAI_COMPATIBLE_PROVIDER}:
        return model_value

    if "/" not in model_value:
        return model_value

    prefix, remainder = model_value.split("/", 1)
    remainder = remainder.strip()
    if not remainder:
        return model_value

    prefix_name = normalize_provider_name(prefix)
    if provider_name == OPENAI_COMPATIBLE_PROVIDER:
        if prefix_name in {"openai", OPENAI_COMPATIBLE_PROVIDER}:
            return remainder
        return model_value

    if prefix_name == provider_name:
        return remainder
    return model_value


def apply_model_config_transforms(model_config: ModelConfig) -> ModelConfig:
    """Derive a private, normalized configuration for one runtime client.

    Copy the value instead of reconstructing it. Re-running ModelConfig's
    initialization would re-read credentials and lose reasoning explicitness.
    """
    derived = deepcopy(model_config)
    derived.provider = normalize_provider_name(getattr(model_config, "provider", ""))
    derived.client_preference = normalize_client_preference(
        getattr(model_config, "client_preference", "openrouter")
    )
    if derived.provider in LOCAL_PROVIDERS:
        derived.client_preference = "native"
        derived.api_key = None
        derived.use_responses_api = False
        derived.native_tools = False
    derived.model = canonicalize_native_model_name(
        getattr(model_config, "model", ""), derived.provider, derived.client_preference
    )
    return derived


def normalize_finish_reason(finish_reason: Any) -> FinishReason:
    """Map provider-specific finish reasons onto the canonical enum."""

    if isinstance(finish_reason, FinishReason):
        return finish_reason

    value = str(finish_reason or "").strip().lower().replace("-", "_")
    if not value:
        return FinishReason.UNKNOWN
    if value in {
        "stop", "end_turn", "end", "completed", "message_stop", "stop_sequence"
    }:
        return FinishReason.STOP
    if value in {
        "length",
        "max_tokens",
        "max_output_tokens",
        "model_context_window_exceeded",
    }:
        return FinishReason.LENGTH
    if value in {"tool_calls", "tool_call", "tool_use"}:
        return FinishReason.TOOL_CALLS
    if value in {"content_filter", "safety", "refusal"}:
        return FinishReason.CONTENT_FILTER
    if value in {"error", "errored"}:
        return FinishReason.ERROR
    return FinishReason.UNKNOWN


def extract_retry_after_seconds(source: Any) -> float | None:
    """Read a finite, bounded delay from headers or OpenRouter metadata."""

    getter = getattr(getattr(source, "headers", source), "get", None)
    if not callable(getter):
        return None
    for key in (
        "retry-after",
        "Retry-After",
        "x-ratelimit-reset-after",
        "retry_after_seconds",
    ):
        raw = getter(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            seconds = float(raw)
        except (TypeError, ValueError, OverflowError):
            if key.lower() != "retry-after" or not isinstance(raw, str):
                continue
            try:
                deadline = parsedate_to_datetime(raw)
                seconds = (deadline - datetime.now(timezone.utc)).total_seconds()
            except (TypeError, ValueError, OverflowError):
                continue
        if math.isfinite(seconds) and seconds >= 0:
            return min(seconds, MAX_RETRY_AFTER_SECONDS)
    return None


def normalize_error_category(
    *,
    status_code: Optional[int] = None,
    detail: str = "",
) -> ErrorCategory:
    """Infer canonical error category from HTTP status and freeform detail."""

    detail_lower = str(detail or "").lower()

    if status_code in {401, 403}:
        return ErrorCategory.AUTH
    if (
        status_code == 402
        or "insufficient_quota" in detail_lower
        or "insufficient credits" in detail_lower
    ):
        return ErrorCategory.BILLING
    if status_code == 429:
        return ErrorCategory.RATE_LIMIT
    if status_code in {408, 504, 522, 524}:
        return ErrorCategory.TIMEOUT
    if status_code in {400, 404, 409, 422}:
        return ErrorCategory.BAD_REQUEST
    if status_code in {500, 502, 503, 520, 521, 523, 525, 526, 527, 529}:
        return ErrorCategory.PROVIDER_UNAVAILABLE
    if any(
        code in detail_lower
        for code in ("server_error", "service_unavailable_error", "overloaded_error")
    ):
        return ErrorCategory.PROVIDER_UNAVAILABLE

    if any(
        token in detail_lower for token in {"reauth required", "missing access token"}
    ):
        return ErrorCategory.AUTH
    if "access token expired" in detail_lower:
        return ErrorCategory.AUTH
    if any(
        token in detail_lower
        for token in {"rate limit", "rate_limit", "rate-limited", "too many requests"}
    ):
        return ErrorCategory.RATE_LIMIT
    if "request_timeout" in detail_lower or "stream_timeout" in detail_lower:
        return ErrorCategory.TIMEOUT
    if "timed out" in detail_lower or "timeout" in detail_lower:
        return ErrorCategory.TIMEOUT
    if any(
        token in detail_lower
        for token in {"connection error", "network", "could not connect"}
    ):
        return ErrorCategory.NETWORK
    if any(
        token in detail_lower for token in {"maximum context length", "requested about"}
    ):
        return ErrorCategory.BAD_REQUEST
    if "invalid_request_error" in detail_lower:
        return ErrorCategory.BAD_REQUEST
    return ErrorCategory.RUNTIME


def build_llm_error(
    *,
    message: str,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    status_code: Optional[int] = None,
    retry_after_seconds: Optional[float] = None,
    finish_reason: Optional[Union[FinishReason, str]] = None,
    provider_data: Optional[Dict[str, Any]] = None,
    category: Optional[Union[ErrorCategory, str]] = None,
    retryable: Optional[bool] = None,
) -> LLMError:
    """Build a canonical error payload with inferred defaults."""

    if isinstance(category, ErrorCategory):
        resolved_category = category
    elif isinstance(category, str) and category:
        category_aliases = {
            "upstream_request": ErrorCategory.BAD_REQUEST,
            "upstream_unavailable": ErrorCategory.PROVIDER_UNAVAILABLE,
        }
        resolved_category = category_aliases.get(category)
        if resolved_category is None:
            try:
                resolved_category = ErrorCategory(category)
            except Exception:
                resolved_category = normalize_error_category(
                    status_code=status_code,
                    detail=message,
                )
    else:
        resolved_category = normalize_error_category(
            status_code=status_code,
            detail=message,
        )

    resolved_finish_reason = (
        finish_reason
        if isinstance(finish_reason, FinishReason)
        else normalize_finish_reason(finish_reason)
        if finish_reason is not None
        else None
    )
    resolved_retryable = (
        retryable
        if retryable is not None
        else resolved_category
        in {
            ErrorCategory.RATE_LIMIT,
            ErrorCategory.TIMEOUT,
            ErrorCategory.NETWORK,
            ErrorCategory.PROVIDER_UNAVAILABLE,
        }
    )

    return LLMError(
        message=message,
        category=resolved_category,
        retryable=resolved_retryable,
        retry_after_seconds=retry_after_seconds,
        status_code=status_code,
        provider=provider,
        model=model,
        finish_reason=resolved_finish_reason,
        provider_data=dict(provider_data or {}),
    )


def normalize_openai_responses_tools(
    tools: Optional[Iterable[Dict[str, Any]]],
    *,
    async_tool_names: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Canonicalize Responses API tools to OpenAI's top-level function schema.

    Preserves ``async: true`` on function or custom tool definitions and marks
    any tool listed in ``async_tool_names`` (or ``PENGUIN_OPENAI_ASYNC_TOOLS``)
    as ``async: true`` for OpenAI Responses API async tool calling.
    """
    from penguin.tools.async_tool_bridge import openai_async_tool_names_from_env

    configured_async = (
        {str(name).strip() for name in async_tool_names if str(name).strip()}
        if async_tool_names is not None
        else openai_async_tool_names_from_env()
    )

    normalized: List[Dict[str, Any]] = []
    for raw_tool in list(tools or []):
        if not isinstance(raw_tool, dict):
            continue
        tool_type = str(raw_tool.get("type") or "").strip()
        if tool_type != "function":
            item = dict(raw_tool)
            item_name = str(item.get("name") or "").strip()
            if item_name and item_name in configured_async:
                item["async"] = True
            normalized.append(item)
            continue

        function_payload = raw_tool.get("function")
        if isinstance(function_payload, dict):
            name = function_payload.get("name") or raw_tool.get("name")
            is_async = bool(
                raw_tool.get("async")
                or function_payload.get("async")
                or (name and str(name).strip() in configured_async)
            )
            entry: Dict[str, Any] = {
                "type": "function",
                "name": name,
                "description": function_payload.get("description")
                or raw_tool.get("description", ""),
                "parameters": function_payload.get("parameters")
                or raw_tool.get("parameters")
                or {"type": "object", "properties": {}},
            }
            if is_async:
                entry["async"] = True
            normalized.append(entry)
            continue

        name = raw_tool.get("name")
        is_async = bool(
            raw_tool.get("async")
            or (name and str(name).strip() in configured_async)
        )
        entry = {
            "type": "function",
            "name": name,
            "description": raw_tool.get("description", ""),
            "parameters": raw_tool.get("parameters")
            or {"type": "object", "properties": {}},
        }
        if is_async:
            entry["async"] = True
        normalized.append(entry)
    return normalized


def normalize_openai_chat_tools(
    tools: Optional[Iterable[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Canonicalize tools to OpenAI Chat Completions function schema."""

    normalized: List[Dict[str, Any]] = []
    for raw_tool in list(tools or []):
        if not isinstance(raw_tool, dict):
            continue
        tool_type = str(raw_tool.get("type") or "").strip()
        if tool_type != "function":
            continue

        function_payload = raw_tool.get("function")
        if isinstance(function_payload, dict):
            name = function_payload.get("name") or raw_tool.get("name")
            description = function_payload.get("description") or raw_tool.get(
                "description", ""
            )
            parameters = (
                function_payload.get("parameters")
                or raw_tool.get("parameters")
                or {"type": "object", "properties": {}}
            )
        else:
            name = raw_tool.get("name")
            description = raw_tool.get("description", "")
            parameters = raw_tool.get("parameters") or {
                "type": "object",
                "properties": {},
            }

        if not name:
            continue
        normalized.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": description,
                    "parameters": parameters,
                },
            }
        )
    return normalized


def normalize_openai_chat_tool_choice(
    tool_choice: Optional[Union[str, Dict[str, Any]]],
) -> Optional[Union[str, Dict[str, Any]]]:
    """Canonicalize tool_choice to OpenAI Chat Completions schema."""

    if not isinstance(tool_choice, dict):
        return tool_choice

    if str(tool_choice.get("type") or "").strip() != "function":
        return dict(tool_choice)

    function_payload = tool_choice.get("function")
    if isinstance(function_payload, dict):
        return dict(tool_choice)
    name = tool_choice.get("name")
    if name:
        return {"type": "function", "function": {"name": name}}
    return dict(tool_choice)


def normalize_anthropic_tools(
    tools: Optional[Iterable[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Canonicalize tools to Anthropic Messages client-tool schema."""

    normalized: List[Dict[str, Any]] = []
    for raw_tool in list(tools or []):
        if not isinstance(raw_tool, dict):
            continue
        tool_type = str(raw_tool.get("type") or "").strip()
        if tool_type and tool_type != "function":
            # Preserve Anthropic provider-defined tools (e.g. wait_20261101).
            if raw_tool.get("name"):
                normalized.append(dict(raw_tool))
            continue
        if not tool_type and raw_tool.get("name") and "input_schema" in raw_tool:
            # Preserve already-normalized Anthropic client tool schemas.
            normalized.append(dict(raw_tool))
            continue
        if tool_type != "function":
            continue

        function_payload = raw_tool.get("function")
        if isinstance(function_payload, dict):
            name = function_payload.get("name") or raw_tool.get("name")
            description = function_payload.get("description") or raw_tool.get(
                "description", ""
            )
            input_schema = (
                function_payload.get("parameters")
                or raw_tool.get("parameters")
                or {"type": "object", "properties": {}}
            )
        else:
            name = raw_tool.get("name")
            description = raw_tool.get("description", "")
            input_schema = raw_tool.get("parameters") or {
                "type": "object",
                "properties": {},
            }

        if not name:
            continue
        normalized.append(
            {
                "name": name,
                "description": description,
                "input_schema": input_schema,
            }
        )
    return normalized


def normalize_openai_responses_tool_choice(
    tool_choice: Optional[Union[str, Dict[str, Any]]],
) -> Optional[Union[str, Dict[str, Any]]]:
    """Canonicalize Responses API tool_choice payloads."""

    if not isinstance(tool_choice, dict):
        return tool_choice

    if str(tool_choice.get("type") or "").strip() != "function":
        return dict(tool_choice)

    function_payload = tool_choice.get("function")
    if isinstance(function_payload, dict):
        normalized = dict(tool_choice)
        normalized.pop("function", None)
        normalized["name"] = function_payload.get("name") or tool_choice.get("name")
        return normalized
    return dict(tool_choice)


def should_use_openai_responses_tools(model_config: Any) -> bool:
    """Return whether the runtime should pass Responses-style tools."""

    if model_config is None:
        return False
    provider = normalize_provider_name(str(getattr(model_config, "provider", "") or ""))
    preference = normalize_client_preference(
        str(getattr(model_config, "client_preference", "") or "")
    )
    return bool(
        preference == "native" and provider in {"openai", OPENAI_COMPATIBLE_PROVIDER}
    )


def native_tool_format(model_config: Any) -> Optional[str]:
    """Return the native tool contract for the configured provider, if any."""

    if model_config is None:
        return None
    provider = normalize_provider_name(str(getattr(model_config, "provider", "") or ""))
    preference = normalize_client_preference(
        str(getattr(model_config, "client_preference", "") or "")
    )

    if provider in LOCAL_PROVIDERS:
        return None
    if provider == "openrouter" and preference == "openrouter":
        return "openai_chat"
    if (
        provider == "modal"
        and preference == "native"
        and bool(getattr(model_config, "native_tools", False))
    ):
        return "openai_chat"
    if (
        provider == "runinfra"
        and preference == "native"
        and bool(getattr(model_config, "native_tools", False))
    ):
        return "openai_chat"
    if provider == "anthropic" and preference == "native":
        return "anthropic"
    if getattr(model_config, "use_responses_api", False) or (
        should_use_openai_responses_tools(model_config)
    ):
        return "openai_responses"
    return None


__all__ = [
    "MAX_RETRY_AFTER_SECONDS",
    "OPENAI_COMPATIBLE_PROVIDER",
    "OPENAI_COMPATIBLE_PROVIDER_ALIASES",
    "VALID_CLIENT_PREFERENCES",
    "apply_model_config_transforms",
    "build_llm_error",
    "canonicalize_native_model_name",
    "extract_retry_after_seconds",
    "is_openai_compatible_provider",
    "normalize_error_category",
    "normalize_finish_reason",
    "normalize_client_preference",
    "native_tool_format",
    "normalize_anthropic_tools",
    "normalize_openai_chat_tool_choice",
    "normalize_openai_chat_tools",
    "normalize_openai_responses_tool_choice",
    "normalize_openai_responses_tools",
    "normalize_provider_name",
    "should_use_openai_responses_tools",
]
