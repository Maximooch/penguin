"""A scripted transport shared by the real OpenAI SDK and direct HTTP paths."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from penguin.llm.adapters.openrouter import OpenRouterGateway
from penguin.llm.api_client import APIClient
from penguin.llm.model_config import ModelConfig

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


class ScriptedStream(httpx.AsyncByteStream):
    """Deliver bytes, pause on events or fail at a precise point in the body."""

    def __init__(self, *steps: bytes | Exception | asyncio.Event) -> None:
        self.steps = steps
        self.waiting = asyncio.Event()
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for step in self.steps:
            if isinstance(step, Exception):
                raise step
            if isinstance(step, asyncio.Event):
                self.waiting.set()
                await step.wait()
            else:
                yield step

    async def aclose(self) -> None:
        self.closed = True


def stream(*steps: bytes | Exception | asyncio.Event) -> httpx.Response:
    """Create a wire response whose body remains lazy until iteration."""
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=ScriptedStream(*steps),
    )


@dataclass
class RouterWire:
    """Capture outbound HTTP requests, failing immediately on extra requests."""

    direct: bool
    responses: list[httpx.Response] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    http: httpx.AsyncClient = field(init=False)
    client: APIClient = field(init=False)
    gateway: OpenRouterGateway = field(init=False)
    messages: list[dict[str, Any]] = field(
        default_factory=lambda: [{"role": "user", "content": "hello"}]
    )
    received: list[tuple[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def configure(
        self, monkeypatch: pytest.MonkeyPatch, config: ModelConfig | None = None
    ) -> None:
        """Exercise APIClient, registry and both request encoders."""
        config = config or ModelConfig(
            model="synthetic/model",
            provider="openrouter",
            client_preference="openrouter",
            max_output_tokens=4096,
        )
        config.api_key = "synthetic-credential"
        config.reasoning_enabled = self.direct
        config.reasoning_effort = "medium" if self.direct else None

        def factory(model_config: ModelConfig, **kwargs: Any) -> OpenRouterGateway:
            return OpenRouterGateway(model_config, http_client=self.http, **kwargs)

        monkeypatch.setattr(
            "penguin.llm.adapters.openrouter.OpenRouterGateway", factory
        )
        self.client = APIClient(config, base_url="https://openrouter.invalid/api/v1")
        self.gateway = self.client.client_handler
        monkeypatch.setattr(self.client, "count_tokens", lambda _: 17)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.responses:
            pytest.fail(f"Unexpected request #{len(self.requests)}")
        assert request.url.path == "/api/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer synthetic-credential"
        assert request.headers["x-title"]
        return self.responses.pop(0)

    @property
    def bodies(self) -> list[dict[str, Any]]:
        """Decode captured on-wire request bodies."""
        return [json.loads(request.content) for request in self.requests]

    async def collect(self, text: str, message_type: str = "assistant") -> None:
        self.received.append((text, message_type))

    async def call(self, *, streaming: bool = True) -> str:
        """Call the gateway directly to verify typed provider failures."""
        return await self.gateway.get_response(
            self.messages, stream=streaming, stream_callback=self.collect
        )
