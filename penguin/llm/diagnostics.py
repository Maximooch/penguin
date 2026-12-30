"""Local provider diagnostics. Never retain prompts, credentials or tool output."""

from __future__ import annotations

import logging
import os
from collections import Counter
from functools import lru_cache
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "LLMDebugger",
    "debug_error",
    "debug_request",
    "debug_stream_chunk",
    "debug_stream_complete",
    "debug_stream_start",
    "debug_tool",
    "get_debugger",
]

_LOG = logging.getLogger(__name__)
_ROLES = {"system", "developer", "assistant", "user", "tool"}


def _reference(request_id: str) -> str:
    return sha256(request_id.encode("utf-8", "replace")).hexdigest()[:12]


class LLMDebugger:
    """Compatibility observer using the application's existing log handlers."""

    def __init__(self, log_dir: Path | None = None) -> None:
        # Older callers may pass a directory. The observer no longer creates files.
        del log_dir

    def log_request_start(
        self,
        messages: list[dict[str, Any]],
        config: dict[str, Any],
        request_type: str = "completion",
    ) -> str:
        request_id = uuid4().hex
        _LOG.debug(
            "Request %s started messages=%d", _reference(request_id), len(messages)
        )
        return request_id

    def log_streaming_start(self, request_id: str, config: dict[str, Any]) -> None:
        _LOG.debug("Stream %s started", _reference(request_id))

    def log_stream_chunk(
        self, request_id: str, chunk_data: dict[str, Any], message_type: str = "content"
    ) -> None:
        _LOG.debug(
            "Stream %s received a %s chunk",
            _reference(request_id),
            "reasoning" if message_type == "reasoning" else "content",
        )

    def log_streaming_complete(self, request_id: str, final_response: str = "") -> None:
        _LOG.debug("Stream %s completed", _reference(request_id))

    def log_openrouter_error(
        self, error: Exception, request_context: dict[str, Any]
    ) -> None:
        _LOG.debug("Provider request failed")

    def log_tool_execution(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        result: Any,
        execution_time: float,
    ) -> None:
        _LOG.debug("Tool execution completed")

    async def validate_openrouter_config(
        self, config: dict[str, Any]
    ) -> dict[str, Any]:
        """Check local inputs only. Provider access needs a separate live request."""
        key = config.get("api_key") or os.getenv("OPENROUTER_API_KEY")
        model = config.get("model")
        key_present = isinstance(key, str) and bool(key.strip())
        model_present = isinstance(model, str) and bool(model.strip())
        errors = []
        if not key_present:
            errors.append("Missing OpenRouter API key")
        if not model_present:
            errors.append("Missing model identifier")
        return {
            "api_key_present": key_present,
            "model_configured": model_present,
            "api_key_valid": None,
            "model_available": None,
            "streaming_supported": None,
            "reasoning_supported": None,
            "errors": errors,
            "warnings": ["Local checks cannot verify access or provider capabilities."],
        }

    def analyze_conversation_flow(
        self, conversation_data: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Report counts and gaps without returning message content or identifiers."""
        roles: Counter[str] = Counter()
        pending: Counter[str] = Counter()
        calls = 0
        matched = 0
        gaps = []
        previous_empty = False
        for index, message in enumerate(conversation_data):
            raw = message.get("role")
            role = raw if isinstance(raw, str) and raw in _ROLES else "unknown"
            roles[role] += 1
            if previous_empty and role == "user":
                gaps.append(f"Empty assistant message at index {index - 1}")
            group = message.get("tool_calls")
            if role == "assistant" and isinstance(group, list):
                calls += len(group)
                for call in group:
                    call_id = call.get("id") if isinstance(call, dict) else None
                    if isinstance(call_id, str) and call_id:
                        pending[call_id] += 1
            if role == "tool":
                call_id = message.get("tool_call_id")
                if isinstance(call_id, str) and pending[call_id]:
                    pending[call_id] -= 1
                    matched += 1
            content = message.get("content")
            previous_empty = (
                role == "assistant"
                and not group
                and (not content or (isinstance(content, str) and not content.strip()))
            )

        issues = []
        if matched < calls:
            issues.append(f"Missing {calls - matched} tool results")
        if matched < roles["tool"]:
            issues.append(f"Unmatched {roles['tool'] - matched} tool results")
        return {
            "message_count": len(conversation_data),
            "roles": dict(roles),
            "tool_calls": calls,
            "tool_results": roles["tool"],
            "gaps": gaps,
            "issues": issues,
        }


@lru_cache(maxsize=1)
def get_debugger() -> LLMDebugger:
    """Return the stateless compatibility observer."""
    return LLMDebugger()


def debug_request(
    messages: list[dict[str, Any]],
    config: dict[str, Any],
    request_type: str = "completion",
) -> str:
    return get_debugger().log_request_start(messages, config, request_type)


def debug_stream_start(request_id: str, config: dict[str, Any]) -> None:
    get_debugger().log_streaming_start(request_id, config)


def debug_stream_chunk(
    request_id: str, chunk_data: dict[str, Any], message_type: str = "content"
) -> None:
    get_debugger().log_stream_chunk(request_id, chunk_data, message_type)


def debug_stream_complete(request_id: str, final_response: str = "") -> None:
    get_debugger().log_streaming_complete(request_id, final_response)


def debug_error(error: Exception, context: dict[str, Any]) -> None:
    get_debugger().log_openrouter_error(error, context)


def debug_tool(
    tool_name: str, args: dict[str, Any], result: Any, exec_time: float
) -> None:
    get_debugger().log_tool_execution(tool_name, args, result, exec_time)
