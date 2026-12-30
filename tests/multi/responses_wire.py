"""Offline Codex SSE plans routed by the Engine's authenticated agent context."""

from __future__ import annotations

import asyncio
import json
import socket
from collections import defaultdict
from typing import Any, NoReturn
from unittest.mock import Mock

import httpx
import pytest

from penguin.core_runtime import agent_lifecycle
from penguin.engine import Engine, EngineSettings
from penguin.llm import provider_limiter
from penguin.llm.api_client import APIClient, ConnectionPoolManager
from penguin.llm.model_config import ModelConfig
from penguin.llm.provider_limiter import ProviderScheduler
from penguin.multi.controller import shutdown_agent_trees
from penguin.system.execution_context import get_current_execution_context
from penguin.utils.parser import ActionExecutor
from tests.llm.codex_oauth_fixtures import (
    codex_completed,
    codex_completed_text,
    codex_function_call_lines,
    install_oauth_codex_test_auth,
)
from tests.llm.openrouter_wire.fake_openrouter import stream

__all__ = ["ResponsesTree", "block_network", "event_bytes", "reply", "tool"]


def block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail immediately if an SDK selects a transport outside the fake wire."""

    def blocked(*_args: Any, **_kwargs: Any) -> NoReturn:
        pytest.fail("Offline provider tests must never open network connections")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", blocked)


def event_bytes(lines: list[str]) -> bytes:
    """Frame complete SSE records as they cross an HTTP stream."""
    return ("\n\n".join(lines) + "\n\n").encode()


def reply(text: str, *, gate: asyncio.Event | None = None) -> httpx.Response:
    """Optionally block before emitting the first response byte."""
    body = event_bytes(codex_completed_text(text))
    return stream(gate, body) if gate is not None else stream(body)


def tool(call_id: str, name: str, **arguments: Any) -> httpx.Response:
    """Encode a native function call followed by a terminal provider marker."""
    lines = codex_function_call_lines(
        item_id=f"item_{call_id}",
        call_id=call_id,
        name=name,
        arguments=json.dumps(arguments),
    )
    return stream(
        event_bytes([*lines, codex_completed(f"resp_{call_id}"), "data: [DONE]"])
    )


class ResponsesTree:
    """Execute real child admission, Engine loops and provider HTTP framing."""

    def __init__(
        self, core: Any, monkeypatch: pytest.MonkeyPatch, *, limit: int = 2
    ) -> None:
        block_network(monkeypatch)
        self.core = core
        self.script: dict[str, list[httpx.Response | Exception]] = defaultdict(list)
        self.requests: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.sessions: dict[str, set[str]] = defaultdict(set)
        self.peak = 0
        self.scheduler = ProviderScheduler(limit)
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))
        self.events: dict[str, list[str]] = defaultdict(list)
        install_oauth_codex_test_auth(monkeypatch)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        monkeypatch.delenv("PENGUIN_OPENAI_TRANSPORT", raising=False)
        monkeypatch.setattr(
            provider_limiter, "get_provider_scheduler", lambda: self.scheduler
        )
        monkeypatch.setattr(ConnectionPoolManager, "get_client", self._client)
        monkeypatch.setattr(agent_lifecycle, "APIClient", APIClient)
        monkeypatch.setattr(APIClient, "count_tokens", lambda *_args, **_kw: 17)
        core.model_config = ModelConfig(
            model="gpt-5.2",
            provider="openai",
            api_key="sk-offline",
            client_preference="native",
            streaming_enabled=True,
        )
        core.api_client = APIClient(core.model_config)
        manager = core.conversation_manager
        manager.core = core
        manager.model_config = core.model_config
        core.system_prompt = "Use the available tools for the assigned task."
        core.api_client.set_system_prompt(core.system_prompt)
        core.finalize_streaming_message = Mock(return_value=None)
        core.abort_streaming_message = Mock()
        core.engine = Engine(
            EngineSettings(streaming_default=True, retry_attempts=0, backoff_seconds=0),
            manager,
            core.api_client,
            core.tool_manager,
            ActionExecutor(
                core.tool_manager, core.project_manager, manager.conversation
            ),
        )
        # Remove the unit fixture's AsyncMock to restore real session ownership.
        del core.run_agent_prompt_in_session
        core.process = self.process

    async def _client(self, base_url: str) -> httpx.AsyncClient:
        assert base_url.endswith("/codex/responses"), base_url
        return self.client

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        context = get_current_execution_context()
        assert context is not None and context.agent_id and context.session_id
        actor = context.agent_id
        self.peak = max(self.peak, self.scheduler.stats()["active"])
        self.requests[actor].append(json.loads(request.content))
        self.sessions[actor].add(context.session_id)
        assert self.script[actor], f"Unplanned provider request for {actor}"
        response = self.script[actor].pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def process(
        self, *, input_data: dict[str, str], agent_id: str, **_scope: Any
    ) -> dict[str, Any]:
        """Bridge the core process entrypoint directly to the real Engine."""

        async def collect(text: str, *_args: Any, **_kwargs: Any) -> None:
            self.events[agent_id].append(text)

        return await self.core.engine.run_response(
            input_data["text"],
            agent_id=agent_id,
            max_iterations=8,
            streaming=True,
            stream_callback=collect,
        )

    async def run(self) -> dict[str, Any]:
        """Bound the test itself so a scheduler deadlock is always diagnosable."""
        return await asyncio.wait_for(
            self.process(
                input_data={"text": "Check the independent assignments."},
                agent_id="default",
            ),
            timeout=8,
        )

    async def close(self) -> None:
        """Release child and provider resources even when a test assertion fails."""
        await shutdown_agent_trees(self.core)
        await self.client.aclose()
