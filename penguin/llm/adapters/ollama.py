"""Text inference for local Ollama, explicit Ollama Cloud and local Chat Completions."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import TYPE_CHECKING, Any

import httpx

from ...utils.callbacks import adapt_stream_callback
from ...utils.diagnostics import diagnostics
from ..contracts import (
    ErrorCategory,
    FinishReason,
    LLMError,
    LLMProviderError,
    LLMRequestLifecycle,
    ProviderRequestStatus,
)
from ..local_endpoint import LocalEndpointError
from ..provider_transform import normalize_finish_reason
from ..request_state import RequestStateOwner, scoped_request
from .base import BaseAdapter
from .local_http import LocalChatClient, LocalProtocolError

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..model_config import ModelConfig

__all__ = ["LocalChatAdapter", "OllamaAdapter"]


class OllamaAdapter(RequestStateOwner, BaseAdapter):
    """Native Ollama protocol with request-scoped metadata and lazy HTTP."""

    def __init__(self, model_config: ModelConfig) -> None:
        self.model_config = model_config
        self._client: Any = LocalChatClient(self.provider, model_config.api_base)

    @property
    def client(self) -> Any:
        return self._client

    @client.setter
    def client(self, value: Any) -> None:
        self._client = value

    @property
    def provider(self) -> str:
        return (
            "ollama_cloud" if self.model_config.provider == "ollama_cloud" else "ollama"
        )

    def format_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Limit the wire to text roles, omitting Penguin metadata and tool schemas."""
        result = []
        for item in messages:
            role = item.get("role")
            content = item.get("content")
            if isinstance(content, list):
                if any(
                    not isinstance(part, dict)
                    or part.get("type") not in {"text", "input_text", "output_text"}
                    or not isinstance(part.get("text"), str)
                    for part in content
                ):
                    raise LocalEndpointError(
                        "Choose a text-only conversation for local inference."
                    )
                content = "\n".join(part["text"] for part in content)
            if role not in {"assistant", "user", "system", "tool"} or not isinstance(
                content, str
            ):
                raise LocalEndpointError(
                    "Local inference requires text conversation messages."
                )
            result.append({"role": role, "content": content})
        return result

    def process_response(self, response: Any) -> tuple[str, list[Any]]:
        if isinstance(response, str):
            return response, []
        return str(response.get("message", {}).get("content", "")), []

    def count_tokens(self, text: Any) -> int:
        return diagnostics.count_tokens(text)

    def get_last_finish_reason(self) -> FinishReason:
        """Return UNKNOWN when a stream ends without a terminal event."""
        return self._response.finish_reason

    def get_last_usage(self) -> dict[str, Any]:
        """Return a detached snapshot of counts reported for this request."""
        return dict(self._response.usage)

    def get_last_error(self) -> LLMError | None:
        """Return only a sanitized error for the current caller."""
        return self._response.error

    def get_last_request_lifecycle(self) -> LLMRequestLifecycle | None:
        """Expose completion, disconnect and cancellation to the request owner."""
        return self._response.lifecycle

    def _record(self, chunk: Any) -> None:
        if chunk.get("done"):
            self._response.finish_reason = normalize_finish_reason(
                chunk.get("done_reason")
            )
            if self._response.finish_reason in {
                FinishReason.ERROR,
                FinishReason.TOOL_CALLS,
            }:
                raise LocalProtocolError()
        usage = self._response.usage
        for name, field in (
            ("input_tokens", "prompt_eval_count"),
            ("output_tokens", "eval_count"),
        ):
            count = chunk.get(field)
            if type(count) is int and count >= 0:
                usage[name] = count
        if usage:
            usage["total_tokens"] = usage.get("input_tokens", 0) + usage.get(
                "output_tokens", 0
            )

    def _failure(self, exc: Exception) -> LLMError:
        status = (
            exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        )
        category = ErrorCategory.PROVIDER_UNAVAILABLE
        message = "Local inference failed. Check the server and selected model."
        if isinstance(exc, LocalEndpointError):
            category, message = ErrorCategory.BAD_REQUEST, str(exc)
        elif isinstance(exc, httpx.TimeoutException):
            category, message = (
                ErrorCategory.TIMEOUT,
                "The local inference server timed out.",
            )
        elif status in {401, 403}:
            category, message = (
                ErrorCategory.AUTH,
                "Check the credential for the selected local endpoint.",
            )
        elif status == 404:
            category, message = (
                ErrorCategory.BAD_REQUEST,
                "Refresh the local server and select an installed model.",
            )
        elif status == 429:
            category, message = (
                ErrorCategory.RATE_LIMIT,
                "The local inference server is busy.",
            )
        elif isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError)):
            category, message = (
                ErrorCategory.NETWORK,
                "The local connection failed. Check the server and refresh.",
            )
        elif isinstance(exc, (LocalProtocolError, ValueError)):
            message = "The server returned an invalid local inference response."
        return LLMError(
            message=message,
            category=category,
            status_code=status,
            provider=self.provider,
            model=self.model_config.model,
        )

    @scoped_request
    async def create_completion(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool = False,
        stream_callback: Callable[[str], None] | None = None,
        **kwargs: Any,
    ) -> Any:
        legacy_max_tokens = kwargs.pop("max_tokens", None)
        if max_output_tokens is None and legacy_max_tokens is not None:
            max_output_tokens = legacy_max_tokens

        options: dict[str, Any] = {}
        if temperature is not None:
            options["temperature"] = temperature
        if max_output_tokens is not None:
            options["num_predict"] = max_output_tokens

        now = time.time()
        lifecycle = self._response.lifecycle = LLMRequestLifecycle(
            request_id=f"llm-{uuid.uuid4().hex}",
            provider=self.provider,
            model=self.model_config.model,
            status=ProviderRequestStatus.RUNNING,
            stream=stream,
            transport="http_stream" if stream else "http",
            started_at=now,
            last_event_at=now,
        )
        try:
            response = await self.client.chat(
                model=self.model_config.model,
                messages=self.format_messages(messages),
                stream=stream,
                options=options or None,
            )
            if not stream:
                self._record(response)
                lifecycle.terminal_event = "completion"
                return response

            last_chunk = None
            terminal = False
            try:
                async for chunk in response:
                    lifecycle.advance(
                        ProviderRequestStatus.STREAMING, event_type="chunk"
                    )
                    last_chunk = chunk
                    self._record(chunk)
                    terminal |= bool(chunk.get("done"))
                    text = chunk.get("message", {}).get("content", "")
                    if stream_callback and text:
                        await stream_callback(text)
            finally:
                close = getattr(response, "aclose", None)
                if close:
                    await close()
            if terminal:
                lifecycle.terminal_event = (
                    "done" if self.provider != "local" else "finish_reason"
                )
            else:
                self._response.error = LLMError(
                    message="Local stream ended early. Check the server and model.",
                    category=ErrorCategory.NETWORK,
                    provider=self.provider,
                    model=self.model_config.model,
                )
            return last_chunk
        except asyncio.CancelledError:
            self._response.error = LLMError(
                message="Local inference cancelled.",
                category=ErrorCategory.RUNTIME,
                provider=self.provider,
                model=self.model_config.model,
            )
            lifecycle.advance(
                ProviderRequestStatus.CANCELLED, error=self._response.error
            )
            raise
        except (httpx.HTTPError, LocalProtocolError, ValueError, OSError) as exc:
            self._response.error = self._failure(exc)
            raise LLMProviderError(self._response.error) from None
        except Exception:
            self._response.error = LLMError(
                message="Local inference was interrupted.",
                category=ErrorCategory.RUNTIME,
                provider=self.provider,
                model=self.model_config.model,
            )
            raise
        finally:
            if lifecycle.status is not ProviderRequestStatus.CANCELLED:
                lifecycle.finish(
                    error=self._response.error,
                    finish_reason=self._response.finish_reason,
                )

    async def get_response(
        self,
        messages: list[dict[str, Any]],
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        stream: bool = False,
        stream_callback: Callable[[str], None] | None = None,
        **kwargs: Any,
    ) -> str:
        if stream:
            collected: list[str] = []
            # APIClient passes a (chunk, message_type) callback; direct callers
            # may pass a one-argument one.
            on_chunk = (
                adapt_stream_callback(stream_callback, suppress_errors=False)
                if stream_callback
                else None
            )

            async def _cb(chunk: str) -> None:
                collected.append(chunk)
                if on_chunk:
                    await on_chunk(chunk, "assistant")

            await self.create_completion(
                messages,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                stream=True,
                stream_callback=_cb,
                **kwargs,
            )
            return "".join(collected)
        else:
            resp = await self.create_completion(
                messages,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                stream=False,
                **kwargs,
            )
            text, _ = self.process_response(resp)
            return text


class LocalChatAdapter(OllamaAdapter):
    """A local Chat Completions server without OpenAI OAuth or cloud routing."""

    @property
    def provider(self) -> str:
        return "local"
