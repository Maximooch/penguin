from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from penguin.auth_storage import desktop_credentials_enabled

from .link_boundary import reject_link_credentials
from .model_config import ModelConfig
from .provider_transform import (
    apply_model_config_transforms,
    is_openai_compatible_provider,
    normalize_client_preference,
)

if TYPE_CHECKING:
    from .providers.link.context import LinkInferenceContext

logger = logging.getLogger(__name__)


NativeAdapterFactory = Callable[[str, ModelConfig], Any]
LiteLLMGatewayLoader = Callable[[str], Any]


@dataclass(frozen=True)
class ProviderContext:
    """Transport/runtime context passed into provider resolution."""

    base_url: str | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)
    link_context: LinkInferenceContext | None = None


class ProviderRegistry:
    """Centralized resolver for native, gateway, and compatible handlers."""

    def __init__(
        self,
        *,
        native_adapter_factory: NativeAdapterFactory,
        litellm_gateway_loader: LiteLLMGatewayLoader,
    ) -> None:
        self._native_adapter_factory = native_adapter_factory
        self._litellm_gateway_loader = litellm_gateway_loader

    def prepare_model_config(self, model_config: ModelConfig) -> ModelConfig:
        """Apply shared provider/model normalization before resolution."""

        return apply_model_config_transforms(model_config)

    def create_handler(
        self,
        model_config: ModelConfig,
        *,
        base_url: str | None = None,
        extra_headers: dict[str, str] | None = None,
        link_context: LinkInferenceContext | None = None,
    ) -> Any:
        """Create a handler for the requested provider/runtime path."""

        _, handler = self.resolve_handler(
            model_config,
            base_url=base_url,
            extra_headers=extra_headers,
            link_context=link_context,
        )
        return handler

    def resolve_handler(
        self,
        model_config: ModelConfig,
        *,
        base_url: str | None = None,
        extra_headers: dict[str, str] | None = None,
        link_context: LinkInferenceContext | None = None,
    ) -> tuple[ModelConfig, Any]:
        """Return a handler and its private configuration for the runtime client."""

        prepared = self.prepare_model_config(model_config)
        context = ProviderContext(
            base_url=base_url,
            extra_headers=dict(extra_headers or {}),
            link_context=link_context,
        )
        preference = normalize_client_preference(prepared.client_preference)

        if preference != "link":
            if context.link_context is not None:
                raise ValueError("A Link inference context requires the Link provider.")
            if (
                not prepared.api_key
                and not (context.base_url or prepared.api_base)
                and desktop_credentials_enabled()
            ):
                self._load_desktop_key(prepared, preference)
            reject_link_credentials(
                endpoint=context.base_url or prepared.api_base,
                api_key=prepared.api_key,
                headers=context.extra_headers,
            )
        if preference == "link":
            handler = self._create_link_handler(prepared, context)
        elif preference == "openrouter":
            handler = self._create_openrouter_handler(prepared, context)
        elif preference == "litellm":
            handler = self._create_litellm_handler(prepared, context)
        elif preference == "native":
            handler = self._create_native_handler(prepared, context)
        else:
            raise ValueError(
                "Invalid client_preference: "
                f"{prepared.client_preference}. Must be 'native', 'litellm', "
                "'openrouter', or 'link'."
            )

        self._apply_extra_headers(handler, context.extra_headers)
        return prepared, handler

    @staticmethod
    def _load_desktop_key(config: ModelConfig, preference: str) -> None:
        """Use a saved setup credential for a direct call to a built-in provider."""
        if preference == "openrouter":
            provider = "openrouter"
        elif preference == "native" and config.provider in {
            "openai",
            "anthropic",
            "google",
            "openrouter",
        }:
            provider = config.provider
        else:
            return
        from penguin.web.services.provider_credentials import get_provider_credential

        record = get_provider_credential(provider)
        if record and record.get("type") == "api" and not record.get("endpoint"):
            config.api_key = record["key"]

    def _create_link_handler(
        self,
        model_config: ModelConfig,
        context: ProviderContext,
    ) -> Any:
        from .providers.link import LinkProvider, LinkProviderConfig

        if context.link_context is None:
            raise ValueError(
                "client_preference='link' requires immutable Link inference context"
            )
        config = LinkProviderConfig.from_env(base_url=context.base_url)
        return LinkProvider(
            model_config=model_config,
            context=context.link_context,
            config=config,
        )

    def _create_openrouter_handler(
        self,
        model_config: ModelConfig,
        context: ProviderContext,
    ) -> Any:
        from .adapters.openrouter import OpenRouterGateway

        return OpenRouterGateway(
            model_config,
            base_url=context.base_url,
            extra_headers=context.extra_headers or None,
        )

    def _create_litellm_handler(
        self,
        model_config: ModelConfig,
        context: ProviderContext,
    ) -> Any:
        LiteLLMGateway = self._litellm_gateway_loader("client_preference='litellm'")
        if context.base_url and not model_config.api_base:
            model_config.api_base = context.base_url
        handler = LiteLLMGateway(model_config)
        if context.extra_headers:
            setattr(handler, "extra_headers", dict(context.extra_headers))
        return handler

    def _create_native_handler(
        self,
        model_config: ModelConfig,
        context: ProviderContext,
    ) -> Any:
        if context.base_url and not model_config.api_base:
            model_config.api_base = context.base_url

        if is_openai_compatible_provider(model_config.provider):
            from .adapters.openai_compatible import OpenAICompatibleAdapter

            return OpenAICompatibleAdapter(model_config)

        return self._native_adapter_factory(model_config.provider, model_config)

    def _apply_extra_headers(
        self,
        handler: Any,
        extra_headers: dict[str, str],
    ) -> None:
        """Best-effort header injection for transport-aware wrappers like Link."""

        if not extra_headers:
            return

        existing_headers = getattr(handler, "extra_headers", None)
        if isinstance(existing_headers, dict):
            existing_headers.update(extra_headers)
            return

        if existing_headers is None and hasattr(handler, "extra_headers"):
            setattr(handler, "extra_headers", dict(extra_headers))
            return

        client = getattr(handler, "client", None)
        if client is None:
            return

        default_headers = getattr(client, "default_headers", None)
        if isinstance(default_headers, dict):
            default_headers.update(extra_headers)
            return

        if default_headers is None:
            try:
                setattr(client, "default_headers", dict(extra_headers))
            except Exception:
                logger.debug(
                    "ProviderRegistry could not attach default_headers to %s",
                    type(handler).__name__,
                )


__all__ = ["ProviderContext", "ProviderRegistry"]
