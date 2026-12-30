"""Compatibility client for model selection and legacy Link configuration.

Chat requests use APIClient. Link execution requires a request-scoped
LinkInferenceContext and the dedicated Link provider. Legacy attribution
headers remain inspectable but cannot authorize a generic gateway.
"""

from __future__ import annotations

import inspect
import logging
import os
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .adapters import get_adapter
from .api_client import APIClient
from .link_boundary import is_link_endpoint
from .litellm_support import load_litellm_gateway_class
from .provider_registry import ProviderRegistry

if TYPE_CHECKING:
    from collections.abc import Callable

    from .model_config import ModelConfig
    from .providers.link.context import LinkInferenceContext

__all__ = ["LLMClient", "LLMClientConfig", "LinkConfig"]

logger = logging.getLogger(__name__)


@dataclass
class LinkConfig:
    """Configuration for Link platform integration.

    These values are typically set by Link when spawning a Penguin session,
    either via environment variables or runtime API call.
    """

    user_id: str | None = None  # Required for billing attribution
    session_id: str | None = None  # Optional session tracking
    agent_id: str | None = None  # Optional multi-agent scenarios
    workspace_id: str | None = None  # Optional org-level billing
    api_key: str | None = None  # Production auth (Bearer token)

    @classmethod
    def from_env(cls) -> LinkConfig:
        """Load Link configuration from environment variables."""
        return cls(
            user_id=os.getenv("LINK_USER_ID"),
            session_id=os.getenv("LINK_SESSION_ID"),
            agent_id=os.getenv("LINK_AGENT_ID"),
            workspace_id=os.getenv("LINK_WORKSPACE_ID"),
            api_key=os.getenv("LINK_INFERENCE_API_KEY"),
        )

    def to_headers(self) -> dict[str, str]:
        """Convert Link config to HTTP headers for the inference proxy.

        Returns headers in X-Link-* format (kebab-case).
        """
        headers: dict[str, str] = {}

        if self.user_id:
            headers["X-Link-User-Id"] = self.user_id
        if self.session_id:
            headers["X-Link-Session-Id"] = self.session_id
        if self.agent_id:
            headers["X-Link-Agent-Id"] = self.agent_id
        if self.workspace_id:
            headers["X-Link-Workspace-Id"] = self.workspace_id
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        return headers

    @property
    def is_configured(self) -> bool:
        """Check if Link integration is configured (at minimum, user_id is set)."""
        return bool(self.user_id)

    def __repr__(self) -> str:
        return (
            f"LinkConfig(user_id={self.user_id!r}, session_id={self.session_id!r}, "
            f"agent_id={self.agent_id!r}, api_key={'***' if self.api_key else None})"
        )


@dataclass
class LLMClientConfig:
    """Full configuration for LLM client with Link integration.

    Attributes:
        base_url: LLM API endpoint. Defaults to OpenRouter if not set.
        link: Link platform configuration for billing/analytics.
        timeout_ms: Request timeout in milliseconds.
    """

    base_url: str | None = None  # None = use gateway default (OpenRouter)
    link: LinkConfig = field(default_factory=LinkConfig)
    timeout_ms: int = 120_000  # 2 minutes default

    # Internal tracking
    _source: str = "default"  # "default", "env", "runtime_api"

    @classmethod
    def from_env(cls, model_config: ModelConfig | None = None) -> LLMClientConfig:
        """Load configuration from environment variables."""
        base_url = os.getenv("OPENAI_BASE_URL")
        # An OpenAI URL is not an endpoint selection for other credentials.
        # Keep legacy Link URLs visible so they are denied, never bypassed.
        if not is_link_endpoint(base_url) and (
            model_config is None
            or model_config.client_preference != "native"
            or model_config.provider.lower() not in {"openai", "openai_compatible"}
        ):
            base_url = None
        link = LinkConfig.from_env()

        config = cls(
            base_url=base_url,
            link=link,
            _source="env" if base_url or link.is_configured else "default",
        )

        return config

    @property
    def effective_base_url(self) -> str:
        """Return the effective base URL, with default fallback."""
        return self.base_url or "https://openrouter.ai/api/v1"

    @property
    def is_link_proxy(self) -> bool:
        """Check if we're routing through Link's proxy (not direct to OpenRouter)."""
        return is_link_endpoint(self.base_url)


class LLMClient:
    """Compatibility facade with atomic reconfiguration of its cached clients."""

    def __init__(
        self,
        model_config: ModelConfig,
        config: LLMClientConfig | None = None,
        link_context: LinkInferenceContext | None = None,
    ):
        """Initialize LLM client with optional Link configuration.

        Args:
            model_config: Model configuration (provider, model name, etc.)
            config: LLM client config including Link settings. If None, loads from env.
        """
        self.model_config = model_config
        self._config = config or LLMClientConfig.from_env(model_config)
        self._link_context = link_context
        self._config_lock = threading.RLock()
        self._api_client: APIClient | None = None
        self._gateway: Any | None = None
        self._provider_registry = ProviderRegistry(
            native_adapter_factory=get_adapter,
            litellm_gateway_loader=load_litellm_gateway_class,
        )

    @classmethod
    def from_env(cls, model_config: ModelConfig) -> LLMClient:
        """Create LLM client with configuration from environment variables."""
        return cls(model_config, LLMClientConfig.from_env(model_config))

    @property
    def config(self) -> LLMClientConfig:
        """Get current configuration (thread-safe read)."""
        with self._config_lock:
            return self._config

    def update_config(
        self,
        base_url: str | None = None,
        link_user_id: str | None = None,
        link_session_id: str | None = None,
        link_agent_id: str | None = None,
        link_workspace_id: str | None = None,
        link_api_key: str | None = None,
    ) -> LLMClientConfig:
        """Update configuration at runtime (thread-safe).

        Only non-None values are updated. Returns the new configuration.
        This invalidates the cached gateway, forcing recreation on next request.

        Args:
            base_url: New LLM API endpoint
            link_user_id: Link user ID for billing
            link_session_id: Link session ID
            link_agent_id: Link agent ID
            link_workspace_id: Link workspace ID
            link_api_key: Link API key for production auth

        Returns:
            Updated LLMClientConfig
        """
        with self._config_lock:
            # Update Link config
            link = self._config.link
            new_link = LinkConfig(
                user_id=link_user_id if link_user_id is not None else link.user_id,
                session_id=link_session_id
                if link_session_id is not None
                else link.session_id,
                agent_id=link_agent_id if link_agent_id is not None else link.agent_id,
                workspace_id=link_workspace_id
                if link_workspace_id is not None
                else link.workspace_id,
                api_key=link_api_key if link_api_key is not None else link.api_key,
            )

            # Update main config
            new_base_url = base_url if base_url is not None else self._config.base_url

            self._config = LLMClientConfig(
                base_url=new_base_url,
                link=new_link,
                timeout_ms=self._config.timeout_ms,
                _source="runtime_api",
            )

            # Publish the new selection and invalidate both caches atomically.
            self._api_client = None
            self._gateway = None
            return self._config

    def get_link_headers(self) -> dict[str, str]:
        """Get Link headers for the current configuration.

        Returns empty dict if Link is not configured.
        """
        with self._config_lock:
            if not self._config.link.is_configured:
                return {}

            headers = self._config.link.to_headers()

            # Log warning if routing through Link proxy without user_id
            if self._config.is_link_proxy and not self._config.link.user_id:
                logger.warning(
                    "Request routed through Link proxy without X-Link-User-Id header. "
                    "Billing attribution will fail."
                )

            return headers

    def _reject_legacy_link_proxy(self) -> None:
        """Prevent Link execution through a generic provider/base-URL path."""

        if self._config.is_link_proxy or any(vars(self._config.link).values()):
            raise ValueError(
                "Legacy Link proxy routing is disabled. Link-managed execution "
                "must use the first-class LinkProvider with request-scoped context."
            )

    def _get_api_client(self) -> APIClient:
        """Get or create the shared APIClient with current Link-aware config."""
        with self._config_lock:
            if self._api_client is None:
                self._reject_legacy_link_proxy()
                self._api_client = APIClient(
                    self.model_config,
                    base_url=self._config.base_url,
                    link_context=self._link_context,
                )
            return self._api_client

    def _get_gateway(self) -> Any:
        """Compatibility shim for callers/tests that still expect a raw handler."""
        with self._config_lock:
            if self._gateway is None:
                self._reject_legacy_link_proxy()
                self._gateway = self._provider_registry.create_handler(
                    self.model_config,
                    base_url=self._config.base_url,
                    link_context=self._link_context,
                )
            return self._gateway

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool = False,
        stream_callback: Callable[[str, str], None] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Make a chat completion request through the configured gateway.

        Args:
            messages: Chat messages in OpenAI format
            max_output_tokens: Maximum tokens in response
            temperature: Sampling temperature
            stream: Whether to stream the response
            stream_callback: Callback for streaming chunks
            **kwargs: Additional arguments passed to the gateway

        Returns:
            A dictionary containing the assistant content and model name.
        """
        api_client = self._get_api_client()
        response_text = await api_client.get_response(
            messages=messages,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            stream=stream,
            stream_callback=stream_callback,
            **kwargs,
        )

        # Wrap in dict format for consistency
        return {
            "content": response_text,
            "model": self.model_config.model,
        }

    async def count_tokens(self, messages: list[dict[str, Any]]) -> int:
        """Count tokens in messages using the gateway's token counter."""
        gateway = self._get_gateway()
        result = gateway.count_tokens(messages)
        if inspect.isawaitable(result):
            return await result
        return int(result)

    def get_status(self) -> dict[str, Any]:
        """Get current client status for diagnostics."""
        with self._config_lock:
            handler_name = None
            if (
                self._api_client is not None
                and self._api_client.client_handler is not None
            ):
                handler_name = type(self._api_client.client_handler).__name__
            return {
                "base_url": self._config.effective_base_url,
                "is_link_proxy": self._config.is_link_proxy,
                "link_configured": self._config.link.is_configured,
                "link_user_id": self._config.link.user_id,
                "link_session_id": self._config.link.session_id,
                "config_source": self._config._source,
                "client_preference": self.model_config.client_preference,
                "model": self.model_config.model,
                "handler": handler_name,
            }
