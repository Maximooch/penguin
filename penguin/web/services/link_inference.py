"""Request-scoped Link-managed inference runtime construction."""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Any, Literal
from urllib.parse import urlsplit

from penguin.llm.providers.link import LinkProviderConfig

from pydantic import BaseModel, PositiveInt

from penguin.llm.api_client import APIClient
from penguin.llm.model_config import ModelConfig
from penguin.llm.providers.link.context import LinkInferenceContext


class LinkExecutionRequest(BaseModel):
    """Immutable execution authority supplied by Link's trusted backend."""

    workspace_id: str
    user_id: str
    workos_organization_id: str | None = None
    # Omitted together for transient Link conversations that have no durable
    # Link session/agent-instance identity.
    session_id: str | None = None
    agent_id: str | None = None
    run_id: str
    requested_model_id: str
    # Optional for rolling compatibility with Link versions that predate the
    # explicit per-invocation spend bound.
    max_output_tokens: PositiveInt | None = None
    execution_source: Literal["link_gateway"]
    provider_state_owner: Literal["link_managed"]
    settlement_mode: Literal["debit_link_credits"]
    allow_fallback_to_link_gateway: bool = False


class LinkAuthorizationUnavailable(ValueError):
    """The runtime cannot safely authorize this managed request."""


def resolve_link_inference_runtime(
    core: Any,
    execution: LinkExecutionRequest,
    requested_model: str | None,
    *,
    runtime_token: str | None = None,
) -> tuple[ModelConfig, APIClient]:
    """Build a Link provider without mutating Penguin's shared model runtime."""

    selected = (requested_model or "").strip()
    if selected and selected != execution.requested_model_id:
        raise ValueError(
            "The requested model does not match Link's server-resolved execution."
        )

    current = getattr(core, "model_config", None)
    if not isinstance(current, ModelConfig):
        raise ValueError("Penguin has no base model configuration for this request.")

    max_output_tokens = (
        int(execution.max_output_tokens)
        if execution.max_output_tokens is not None
        else current.max_output_tokens
    )
    model_config = replace(
        current,
        model=execution.requested_model_id,
        provider="link",
        client_preference="link",
        api_base=None,
        api_key="",
        api_version=None,
        use_responses_api=True,
        use_assistants_api=False,
        max_output_tokens=max_output_tokens,
        max_context_window_tokens=None,
        max_history_tokens=None,
        vision_enabled=None,
        service_tier=None,
        reasoning_enabled=None,
        reasoning_effort=None,
        reasoning_max_tokens=None,
        reasoning_exclude=False,
        supports_reasoning=None,
        supported_reasoning_levels=None,
    )
    context = LinkInferenceContext(
        workspace_id=execution.workspace_id,
        user_id=execution.user_id,
        workos_organization_id=execution.workos_organization_id,
        session_id=execution.session_id,
        agent_id=execution.agent_id,
        run_id=execution.run_id,
        requested_model_id=execution.requested_model_id,
    )
    base_url = (
        os.getenv("LINK_INFERENCE_BASE_URL")
        or os.getenv("LINK_INFERENCE_URL")
        or "http://localhost:3001/api/v1"
    ).rstrip("/")
    # Only trusted process configuration chooses the bearer destination.
    try:
        if runtime_token is not None:
            target = urlsplit(base_url)
            if (
                not target.hostname
                or target.username
                or target.password
                or not (
                    target.scheme == "https"
                    or (
                        target.scheme == "http"
                        and target.hostname in {"127.0.0.1", "localhost", "::1"}
                    )
                )
            ):
                raise LinkAuthorizationUnavailable()
            config = LinkProviderConfig(
                base_url=base_url,
                runtime_token=runtime_token,
                protocol="chat_completions",
            )
        else:
            config = LinkProviderConfig.from_env(base_url=base_url)
    except ValueError as exc:
        raise LinkAuthorizationUnavailable(
            "Link inference authorization unavailable"
        ) from exc
    return model_config, APIClient(
        model_config,
        link_config=config,
        base_url=base_url,
        link_context=context,
    )


__all__ = ["LinkExecutionRequest", "resolve_link_inference_runtime"]
