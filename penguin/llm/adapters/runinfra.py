"""RunInfra gateway adapter for OpenAI Chat Completions inference.

Wraps the RunInfra Inference API (https://runinfra.ai) behind the standard
OpenAI SDK so that DeepSeek V4 Flash and other models can be used through
Penguin's native adapter path.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from .openai_chat_completions import OpenAIChatCompletionsAdapter, _bound_sdk_client

if TYPE_CHECKING:
    import httpx

    from ..model_config import ModelConfig


__all__ = ["RunInfraAdapter"]

_DEFAULT_BASE_URL = "https://api.runinfra.ai/v1"
_RUNINFRA_GATEWAY_KEY_ENV = "RUNINFRA_GATEWAY_KEY"


class RunInfraAdapter(OpenAIChatCompletionsAdapter):
    """Native adapter for RunInfra Inference API.

    RunInfra exposes an OpenAI-compatible Chat Completions endpoint at
    ``/v1`` authenticated via a Bearer API key.  This adapter reuses the
    mature Chat Completions stream parser while owning RunInfra URL/auth
    semantics.
    """

    _display_name = "RunInfra"

    def __init__(
        self,
        model_config: ModelConfig,
        *,
        api_key: str | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(model_config)
        self.base_url = self._normalize_endpoint(
            model_config.api_base or _DEFAULT_BASE_URL
        )
        if self.base_url != _DEFAULT_BASE_URL and not api_key:
            raise ValueError("Supply an explicit RunInfra key for a custom gateway.")

        resolved_key = (
            api_key or model_config.api_key or os.getenv(_RUNINFRA_GATEWAY_KEY_ENV)
        )
        if not isinstance(resolved_key, str) or not resolved_key.strip():
            raise ValueError(
                "RunInfra requires an API key. Set RUNINFRA_GATEWAY_KEY, "
                "model_config.api_key, or pass api_key= to the adapter."
            )

        self.client = _bound_sdk_client(
            self.base_url,
            api_key=resolved_key.strip(),
            headers={"Authorization": f"Bearer {resolved_key.strip()}"},
            transport=http_transport,
        )

    @staticmethod
    def _normalize_endpoint(value: str | None) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("RunInfra endpoint URL is required")
        parsed = urlparse(value.strip())
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
        ):
            raise ValueError("RunInfra endpoint must be an HTTPS URL")
        path = parsed.path.rstrip("/")
        if path not in {"", "/v1"} or parsed.query or parsed.fragment:
            raise ValueError("RunInfra endpoint URL must be its root or /v1")
        return f"https://{parsed.netloc}/v1"

    @property
    def provider(self) -> str:
        return "runinfra"
