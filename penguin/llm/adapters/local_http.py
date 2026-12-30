"""Credential-isolated HTTP transport for Ollama and local Chat Completions."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx

from ..local_endpoint import (
    LocalEndpoint,
    LocalEndpointError,
    local_endpoint,
    validate_local_model,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = ["LocalChatClient", "LocalProtocolError"]


class LocalProtocolError(RuntimeError):
    """A server returned an invalid or unsupported inference message."""


def _message(payload: Any, *, compatible: bool, stream: bool) -> dict[str, Any]:
    """Translate both protocols to Ollama's text and token-count fields."""
    if not isinstance(payload, dict) or payload.get("error"):
        raise LocalProtocolError()
    if not compatible:
        message = payload.get("message")
        if not isinstance(message, dict) or not isinstance(payload.get("done"), bool):
            raise LocalProtocolError()
        if not stream and not payload["done"]:
            raise LocalProtocolError()
        if message.get("tool_calls") or not isinstance(message.get("content"), str):
            raise LocalProtocolError()
        return payload
    usage = payload.get("usage") or {}
    choices = payload.get("choices")
    if not isinstance(usage, dict) or not isinstance(choices, list):
        raise LocalProtocolError()
    if not choices and not (usage and stream):
        raise LocalProtocolError()
    choice = choices[0] if choices else {}
    if not isinstance(choice, dict):
        raise LocalProtocolError()
    message = choice.get("delta" if stream else "message") if choices else {}
    if not isinstance(message, dict) or message.get("tool_calls"):
        raise LocalProtocolError()
    content = message.get("content") or ""
    if not isinstance(content, str):
        raise LocalProtocolError()
    reason = choice.get("finish_reason")
    if not stream and not reason:
        raise LocalProtocolError()
    return {
        "message": {"content": content},
        "done": bool(reason),
        "done_reason": reason,
        "prompt_eval_count": usage.get("prompt_tokens"),
        "eval_count": usage.get("completion_tokens"),
    }


class LocalChatClient:
    """Send each request without ambient OAuth, proxies or cookies."""

    def __init__(
        self,
        provider: str,
        api_base: str | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.provider = provider
        self.api_base = api_base
        self.transport = transport
        self._url: str | None = None

    def _client(self, target: LocalEndpoint) -> httpx.AsyncClient:
        if self._url and self._url != target.url:
            raise LocalEndpointError(
                "The local endpoint changed. Select its model again."
            )
        client = httpx.AsyncClient(
            base_url=target.url,
            headers=target.headers,
            timeout=httpx.Timeout(120.0, connect=5.0),
            follow_redirects=False,
            trust_env=False,
            transport=self.transport,
        )
        self._url = target.url
        return client

    async def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        stream: bool,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any] | AsyncIterator[dict[str, Any]]:
        """Send only the selected model, normalized messages and generation options."""
        target = local_endpoint(self.provider, api_base=self.api_base)
        body: dict[str, Any] = {
            "model": validate_local_model(self.provider, model),
            "messages": messages,
            "stream": stream,
        }
        compatible = self.provider == "local"
        if compatible:
            path = "chat/completions"
            if options and "num_predict" in options:
                body["max_tokens"] = options["num_predict"]
            if options and "temperature" in options:
                body["temperature"] = options["temperature"]
            if stream:
                body["stream_options"] = {"include_usage": True}
        else:
            path = "api/chat"
            if options:
                body["options"] = options
        if stream:
            return self._stream(target, path, body, compatible)
        async with self._client(target) as client:
            response = await client.post(path, json=body)
            response.raise_for_status()
            return _message(response.json(), compatible=compatible, stream=False)

    async def _stream(
        self, target: LocalEndpoint, path: str, body: dict[str, Any], compatible: bool
    ) -> AsyncIterator[dict[str, Any]]:
        async with self._client(target) as client:
            async with client.stream("POST", path, json=body) as response:
                response.raise_for_status()
                finished = False
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    if compatible:
                        if line.startswith((":", "event:", "id:", "retry:")):
                            continue
                        if not line.startswith("data:"):
                            raise LocalProtocolError()
                        line = line[5:].strip()
                        if line == "[DONE]":
                            return
                    payload = json.loads(line)
                    item = _message(payload, compatible=compatible, stream=True)
                    if finished and payload.get("choices"):
                        raise LocalProtocolError()
                    yield item
                    if item["done"]:
                        if not compatible:
                            return
                        # A final usage-only frame can follow finish_reason.
                        finished = True
