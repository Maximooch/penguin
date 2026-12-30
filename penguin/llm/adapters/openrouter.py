"""OpenRouter credentials, reasoning, usage recovery and error semantics."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any, NoReturn

import httpx
from openai import AsyncOpenAI, Timeout as SDKTimeout

from penguin.llm.api_client import ConnectionPoolConfig
from penguin.llm.contracts import (
    ErrorCategory,
    LLMPreparedRequest,
    LLMProviderCapabilities,
)
from penguin.llm.openrouter_errors import openrouter_error
from penguin.llm.openrouter_reasoning import ReasoningDetails

from .openai_chat_completions import OpenAIChatCompletionsAdapter

if TYPE_CHECKING:
    from ..model_config import ModelConfig

__all__ = ["OpenRouterGateway"]

_PLACEHOLDER_OPENROUTER_KEYS = {"sk-test", "sk-or-test", "sk-or-catalog"}


class OpenRouterGateway(OpenAIChatCompletionsAdapter):
    """
    A gateway to interact with the OpenRouter API using the OpenAI SDK compatibility.
    Supports configurable base_url for Link proxy integration:
    - Default: https://openrouter.ai/api/v1 (direct OpenRouter)
    - Link proxy: http://localhost:3001/api/v1 (local dev)
    - Production: https://linkplatform.ai/api/v1
    Extra headers (X-Link-*) can be injected for billing attribution.

    Handles chat completions (streaming and non-streaming) and token counting.
    """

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
                      Set to Link proxy URL for billing integration.
            extra_headers: Optional additional headers to include in requests.
                           Used for X-Link-* headers for billing attribution.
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

        # Check if we're using Link proxy (localhost:3001 or contains 'link')
        is_link_proxy = (
            "localhost:3001" in self.base_url
            or "127.0.0.1:3001" in self.base_url
            or "link" in self.base_url.lower()
        )

        if self.base_url != "https://openrouter.ai/api/v1":
            self.logger.info(f"Using custom base URL: {self.base_url}")

        # --- API Key Handling ---
        api_key = model_config.api_key or os.getenv("OPENROUTER_API_KEY")
        if (
            isinstance(api_key, str)
            and api_key.strip().lower() in _PLACEHOLDER_OPENROUTER_KEYS
        ):
            self.logger.warning(
                "Ignoring placeholder OpenRouter API key from runtime configuration"
            )
            api_key = None
        if not api_key and not is_link_proxy:
            # Only require API key for direct OpenRouter access
            self.logger.error(
                "OpenRouter API key missing from config and OPENROUTER_API_KEY"
            )
            raise ValueError("Missing OpenRouter API Key.")

        # For Link proxy without API key, use a placeholder (Link handles auth)
        if not api_key and is_link_proxy:
            api_key = "link-proxy-placeholder"

        # --- Initialize OpenAI Client for OpenRouter ---
        try:
            self.client = AsyncOpenAI(
                base_url=self.base_url,
                api_key=api_key,
                http_client=http_client,
                timeout=SDKTimeout(**ConnectionPoolConfig().to_timeout().as_dict()),
                max_retries=0,
            )
            self.logger.info(
                "OpenRouterGateway initialized for %s at %s",
                model_config.model,
                self.base_url,
            )
            self.logger.info(
                f"Site URL: {self.site_url}, Site Title: {self.site_title}"
            )

        except Exception as e:
            self.logger.error(
                f"Failed to initialize AsyncOpenAI client for OpenRouter: {e}",
                exc_info=True,
            )
            raise ValueError(f"Could not initialize OpenRouter client: {e}") from e

        # --- Prepare Headers ---

        # Add site headers for OpenRouter leaderboards
        if self.site_url:
            self.extra_headers["HTTP-Referer"] = self.site_url
        if self.site_title:
            self.extra_headers["X-Title"] = self.site_title

        # Merge in any additional headers (e.g., X-Link-* for billing)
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

    def _extract_generation_id_from_headers(self, headers: Any) -> str | None:
        """Extract OpenRouter generation id from response headers."""
        if headers is None:
            return None
        key_candidates = {
            "x-openrouter-generation-id",
            "openrouter-generation-id",
            "x-generation-id",
            "generation-id",
        }
        getter = getattr(headers, "get", None)
        if callable(getter):
            for key in key_candidates:
                for probe in (key, key.upper(), key.title()):
                    raw_value = getter(probe)
                    if isinstance(raw_value, str) and raw_value.strip():
                        return raw_value.strip()
        return None

    def _extract_generation_id_from_chunk(self, data: Any) -> str | None:
        """Extract OpenRouter generation id from streamed chunk payload."""
        payload = self._to_dict(data)
        if not payload:
            return None
        for key in ("generation_id", "generationID", "id"):
            raw_value = payload.get(key)
            if not isinstance(raw_value, str):
                continue
            value = raw_value.strip()
            if value.startswith("gen-"):
                return value
        metadata = self._to_dict(payload.get("metadata"))
        raw_meta_generation = metadata.get("generation_id")
        if isinstance(raw_meta_generation, str):
            value = raw_meta_generation.strip()
            if value.startswith("gen-"):
                return value
        return None

    def _usage_from_generation_payload(self, payload: Any) -> dict[str, Any]:
        """Normalize usage payload from OpenRouter GET /generation response."""
        root = self._to_dict(payload)
        data = self._to_dict(root.get("data"))
        if not data:
            return {}

        input_tokens = self._to_int(
            data.get("tokens_prompt") or data.get("native_tokens_prompt")
        )
        output_tokens = self._to_int(
            data.get("tokens_completion") or data.get("native_tokens_completion")
        )
        reasoning_tokens = self._to_int(data.get("native_tokens_reasoning"))
        cache_read_tokens = self._to_int(data.get("native_tokens_cached"))
        total_tokens = self._to_int(data.get("total_tokens"))
        if total_tokens <= 0:
            total_tokens = input_tokens + output_tokens

        raw_cost = data.get("usage")
        if raw_cost is None:
            raw_cost = data.get("total_cost")

        usage_payload = {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "reasoning_tokens": reasoning_tokens,
            "input_cache_read_tokens": cache_read_tokens,
            "input_cache_write_tokens": 0,
            "total_tokens": total_tokens,
            "cost": raw_cost,
        }
        has_signal = (
            input_tokens > 0
            or output_tokens > 0
            or reasoning_tokens > 0
            or cache_read_tokens > 0
            or total_tokens > 0
            or raw_cost is not None
        )
        return usage_payload if has_signal else {}

    async def _recover_usage_from_generation(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        generation_id: str | None,
        phase: str,
    ) -> bool:
        """Recover usage metadata after intentional early stream interruption."""
        generation = (
            generation_id.strip()
            if isinstance(generation_id, str) and generation_id.strip()
            else ""
        )
        if not generation:
            self.logger.info(
                "Usage recovery skipped (%s): missing generation id",
                phase,
            )
            return False

        authorization = headers.get("Authorization", "")
        if not isinstance(authorization, str) or not authorization.strip():
            self.logger.info(
                "Usage recovery skipped (%s): missing authorization",
                phase,
            )
            return False

        request_headers = {"Authorization": authorization.strip()}
        for header_name in ("HTTP-Referer", "X-Title"):
            header_value = headers.get(header_name)
            if isinstance(header_value, str) and header_value.strip():
                request_headers[header_name] = header_value.strip()

        endpoint = f"{self.base_url}/generation"
        for attempt in (1, 2):
            try:
                timeout = httpx.Timeout(0.25, connect=0.1, read=0.2, write=0.1)
                response = await client.get(
                    endpoint,
                    headers=request_headers,
                    params={"id": generation},
                    timeout=timeout,
                )
            except Exception as exc:
                self.logger.debug(
                    "Usage lookup failed (%s attempt=%s generation=%s): %s",
                    phase,
                    attempt,
                    generation,
                    exc,
                    exc_info=True,
                )
                if attempt == 1:
                    await asyncio.sleep(0.05)
                continue

            if response.status_code != 200:
                self.logger.debug(
                    "Usage not ready (%s attempt=%s generation=%s status=%s)",
                    phase,
                    attempt,
                    generation,
                    response.status_code,
                )
                if attempt == 1:
                    await asyncio.sleep(0.05)
                continue

            try:
                payload = response.json() if response.content else {}
            except Exception as exc:
                self.logger.debug(
                    "Invalid usage JSON (%s attempt=%s generation=%s): %s",
                    phase,
                    attempt,
                    generation,
                    exc,
                    exc_info=True,
                )
                if attempt == 1:
                    await asyncio.sleep(0.05)
                continue
            usage_payload = self._usage_from_generation_payload(payload)
            if usage_payload:
                self._set_last_usage(usage_payload)
                if self._response.usage:
                    self._log_last_usage(f"{phase}-recovered")
                    return True

            if attempt == 1:
                await asyncio.sleep(0.05)

        self.logger.info(
            "[OpenRouterGateway] Usage recovery unavailable (%s generation=%s)",
            phase,
            generation,
        )
        return False
