"""Modal Endpoints and Model APIs over Chat Completions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from penguin.llm.modal_endpoint import modal_credentials

from .openai_chat_completions import OpenAIChatCompletionsAdapter, _bound_sdk_client

if TYPE_CHECKING:
    import httpx

    from ..model_config import ModelConfig

__all__ = ["ModalAdapter"]


class ModalAdapter(OpenAIChatCompletionsAdapter):
    """Chat Completions for a dedicated Endpoint or an authorized shared Model API."""

    _display_name = "Modal"

    def __init__(
        self,
        model_config: ModelConfig,
        *,
        proxy_token_id: str | None = None,
        proxy_token_secret: str | None = None,
        auth_mode: str | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        target = modal_credentials(
            model_config.model,
            api_base=model_config.api_base,
            auth_mode=auth_mode,
            proxy_token_id=proxy_token_id,
            proxy_token_secret=proxy_token_secret,
        )
        super().__init__(model_config)
        self.base_url = target.url
        self.auth_mode = target.mode
        self.extra_headers = target.headers
        self.client = _bound_sdk_client(
            self.base_url,
            api_key="modal-header-auth",
            headers=target.headers,
            transport=http_transport,
            bound_model=target.model,
        )

    @property
    def provider(self) -> str:
        return "modal"

    def _endpoint_metadata(self) -> dict[str, Any]:
        return {**super()._endpoint_metadata(), "auth_mode": self.auth_mode}

    def _apply_reasoning_request_params(
        self,
        request_params: dict[str, Any],
        reasoning_config: dict[str, Any],
    ) -> None:
        """Apply Modal Kimi's OpenAI-compatible reasoning parameters."""
        super()._apply_reasoning_request_params(request_params, reasoning_config)
        if reasoning_config.get("exclude"):
            raw_extra_body = request_params.get("extra_body")
            extra_body = (
                dict(raw_extra_body) if isinstance(raw_extra_body, dict) else {}
            )
            extra_body["include_reasoning"] = False
            request_params["extra_body"] = extra_body
