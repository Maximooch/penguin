"""OpenRouter credentials, reasoning, usage recovery and error semantics."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, NoReturn

from openai import AsyncOpenAI, Timeout as SDKTimeout

from penguin.llm.api_client import ConnectionPoolConfig
from penguin.llm.contracts import (
    ErrorCategory,
    LLMPreparedRequest,
    LLMProviderCapabilities,
)
from penguin.llm.link_boundary import reject_link_credentials
from penguin.llm.openrouter_errors import openrouter_error
from penguin.llm.openrouter_generation import (
    generation_id_from_chunk,
    generation_id_from_headers,
    recover_usage,
)
from penguin.llm.openrouter_reasoning import ReasoningDetails

from .openai_chat_completions import OpenAIChatCompletionsAdapter

if TYPE_CHECKING:
    import httpx

    from ..model_config import ModelConfig

__all__ = ["OpenRouterGateway"]

_PLACEHOLDER_OPENROUTER_KEYS = {"sk-test", "sk-or-test", "sk-or-catalog"}


class OpenRouterGateway(OpenAIChatCompletionsAdapter):
    """Chat Completions for a direct or explicitly configured OpenRouter endpoint."""

    _display_name = "OpenRouter"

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
            extra_headers: Optional additional non-Link request headers.
            http_client: Optional caller-owned client for both transports.
            **kwargs: Additional keyword arguments.
        """
        super().__init__(model_config, http_client=http_client)
        self.site_url = site_url or os.getenv(
            "OPENROUTER_SITE_URL", "https://penguinagents.com"
        )
        self.site_title = site_title or os.getenv("OPENROUTER_SITE_TITLE", "Penguin")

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

        api_key = model_config.api_key or os.getenv("OPENROUTER_API_KEY")
        reject_link_credentials(
            endpoint=self.base_url, api_key=api_key, headers=extra_headers
        )
        if http_client is not None:
            reject_link_credentials(headers=getattr(http_client, "headers", None))
        if (
            isinstance(api_key, str)
            and api_key.strip().lower() in _PLACEHOLDER_OPENROUTER_KEYS
        ):
            self.logger.warning(
                "Ignoring placeholder OpenRouter API key from runtime configuration"
            )
            api_key = None
        if not api_key:
            raise ValueError("Missing OpenRouter API Key.")

        # --- Initialize OpenAI Client for OpenRouter ---
        try:
            self.client = AsyncOpenAI(
                base_url=self.base_url,
                api_key=api_key,
                http_client=http_client,
                timeout=SDKTimeout(**ConnectionPoolConfig().to_timeout().as_dict()),
                max_retries=0,
            )
        except Exception as exc:
            self.logger.error(
                "OpenRouter client initialization failed (%s)", type(exc).__name__
            )
            raise ValueError("Could not initialize OpenRouter client.") from None

        # --- Prepare Headers ---

        # Add site headers for OpenRouter leaderboards
        if self.site_url:
            self.extra_headers["HTTP-Referer"] = self.site_url
        if self.site_title:
            self.extra_headers["X-Title"] = self.site_title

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

    def _request_headers(self, prepared: LLMPreparedRequest) -> dict[str, str]:
        # The SDK and direct transport share this final dispatch boundary.
        reject_link_credentials(
            endpoint=self.base_url,
            api_key=getattr(self.client, "api_key", None),
            headers=prepared.headers,
        )
        if self._http_client is not None:
            reject_link_credentials(headers=getattr(self._http_client, "headers", None))
        return prepared.headers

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
        if getattr(self.model_config, "debug_upstream", False):
            request_params["debug"] = {"echo_upstream_body": True}

    def _uses_direct_reasoning_transport(
        self,
        reasoning_config: dict[str, Any] | None,
    ) -> bool:
        """Return whether reasoning requires the direct HTTP transport."""
        return bool(reasoning_config)

    def _new_reasoning_details(self) -> ReasoningDetails:
        return ReasoningDetails()

    def _inspect_direct_chunk(self, data: dict[str, Any]) -> None:
        generation_id = self._extract_generation_id_from_chunk(data)
        if generation_id:
            self._response.provider_data["generation_id"] = generation_id

    async def _on_interrupted_stream(
        self, client: httpx.AsyncClient, headers: dict[str, str], response_headers: Any
    ) -> None:
        generation_id = self._response.provider_data.get("generation_id")
        await self._recover_usage_from_generation(
            client,
            headers,
            generation_id or self._extract_generation_id_from_headers(response_headers),
            "direct-stream-action",
        )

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

    @classmethod
    def _describe_unexpected_error(
        cls, exc: BaseException
    ) -> tuple[str, ErrorCategory | None]:
        """Preserve classification of local validation failures by their detail."""
        message, category = super()._describe_unexpected_error(exc)
        if category is None and isinstance(exc, ValueError) and str(exc).strip():
            message = f"{message}: {exc}"
        return message, category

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

    @staticmethod
    def _extract_generation_id_from_headers(headers: Any) -> str | None:
        return generation_id_from_headers(headers)

    def _extract_generation_id_from_chunk(self, data: Any) -> str | None:
        payload = self._to_dict(data)
        metadata = payload.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            payload = {**payload, "metadata": self._to_dict(metadata)}
        return generation_id_from_chunk(payload)

    async def _recover_usage_from_generation(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        generation_id: str | None,
        phase: str,
    ) -> bool:
        """Apply a matching generation receipt to this request only."""
        usage = await recover_usage(
            client, base_url=self.base_url, headers=headers, generation_id=generation_id
        )
        if not usage:
            self.logger.info("OpenRouter usage recovery unavailable (%s)", phase)
            return False
        self._set_last_usage(usage)
        if self._response.usage:
            self._log_last_usage(f"{phase}-recovered")
            return True
        return False
