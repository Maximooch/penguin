"""Request options shared by native and ChatGPT-backed Responses transports."""

from __future__ import annotations

import os
from collections.abc import Mapping
from copy import deepcopy
from typing import Any
from urllib.parse import urlsplit

from penguin.system.execution_context import get_current_execution_context

from .codex_routing import CURRENT_CODEX_ROUTING
from .contracts import stable_payload_hash
from .responses_capabilities import normalize_verbosity
from .tool_parallelism import responses_parallel_tool_calls

__all__ = ["apply_responses_options", "supports_prompt_cache_key"]


def supports_prompt_cache_key(config: Any) -> bool:
    """Avoid sending OpenAI-specific cache parameters to compatible endpoints."""
    if getattr(config, "provider", None) != "openai":
        return False
    base = getattr(config, "api_base", None) or os.getenv("OPENAI_BASE_URL")
    if not base:
        return True
    try:
        return urlsplit(str(base)).hostname == "api.openai.com"
    except ValueError:
        return False


def _cache_key(conversation: Any) -> str | None:
    """Scope cache affinity to a stable conversation, excluding raw identifiers."""
    routing = CURRENT_CODEX_ROUTING.get()
    context = get_current_execution_context()
    session = routing.session_id if routing else None
    if not session and context:
        session = context.session_id or context.conversation_id
    session = session or conversation
    if isinstance(session, str) and session.strip():
        return stable_payload_hash(["penguin-responses", session])
    return None


def _text_config(
    config: Any,
    options: Mapping[str, Any],
    response_format: dict[str, Any] | None,
) -> dict[str, Any]:
    """Map legacy schema input to text.format and gate plain-text verbosity."""
    text = options.get("text")
    if not isinstance(text, Mapping):
        text = {}
    output_format = text.get("format") or response_format
    if isinstance(output_format, dict) and output_format:
        schema = output_format.get("json_schema")
        if output_format.get("type") == "json_schema" and isinstance(schema, dict):
            output_format = {**schema, "type": "json_schema"}
        return {"format": deepcopy(output_format)}

    if getattr(config, "supports_verbosity", None) is True:
        level = normalize_verbosity(
            text.get("verbosity")
            or options.get("verbosity")
            or getattr(config, "verbosity", None)
            or getattr(config, "default_verbosity", None)
        )
        if level:
            return {"verbosity": level}
    return {}


def apply_responses_options(
    body: dict[str, Any],
    config: Any,
    *,
    options: Mapping[str, Any] | None,
    response_format: dict[str, Any] | None,
    subscription: bool = False,
) -> None:
    """Apply only supported options to the final tool set on either transport."""
    options = options or {}
    if subscription or supports_prompt_cache_key(config):
        key = _cache_key(body.get("conversation"))
        if key:
            body["prompt_cache_key"] = key
    text = _text_config(config, options, response_format)
    if text:
        body["text"] = text
    parallel = responses_parallel_tool_calls(
        config,
        body.get("tools") or [],
        enabled=options.get("parallel_tool_calls", True) is True,
    )
    if parallel is not None:
        body["parallel_tool_calls"] = parallel
