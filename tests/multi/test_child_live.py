"""One explicitly authorized, tool-free managed child call per live provider."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import httpx
import pytest

from penguin.core_runtime import agent_lifecycle
from penguin.llm.adapters.openrouter import OpenRouterGateway
from penguin.llm.api_client import APIClient, ConnectionPoolManager
from penguin.llm.contracts import ProviderRequestStatus
from penguin.llm.model_config import ModelConfig
from penguin.llm.retry import ProviderRetryPolicy
from penguin.llm.runtime import call_with_retry
from penguin.multi.aggregation import aggregate_result, child_turn
from penguin.multi.controller import shutdown_agent_trees
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.execution_context import get_current_execution_context
from tests.llm.openrouter_wire.sse import answer

from .responses_wire import block_network, reply

if TYPE_CHECKING:
    from pathlib import Path

_ROUTES = {
    "codex": "openai.codex_oauth.responses",
    "openrouter": "openrouter.chat_completions",
}


def _configure(monkeypatch: pytest.MonkeyPatch, route: str) -> ModelConfig:
    prefix = f"PENGUIN_LIVE_CHILD_{route.upper()}"
    if os.environ.get(prefix) != "1":
        pytest.skip(f"Set {prefix}=1 to authorize one managed child request")
    model = os.environ.get(f"{prefix}_MODEL", "").strip()
    token = os.environ.get(f"{prefix}_TOKEN", "").strip()
    if not model or not token:
        pytest.fail(f"Set {prefix}_MODEL and {prefix}_TOKEN explicitly")
    # Never consult the developer's saved accounts or use proxy overrides.
    monkeypatch.setattr(
        "penguin.llm.adapters.openai.get_provider_credential", lambda _: None
    )
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_ACCOUNT_ID",
        "OPENAI_BASE_URL",
        "OPENAI_OAUTH_REFRESH_TOKEN",
        "OPENAI_OAUTH_ACCESS_TOKEN",
        "OPENAI_OAUTH_EXPIRES_AT_MS",
        "PENGUIN_OPENAI_COMPACT_THRESHOLD",
        "OPENROUTER_API_KEY",
        "OPENROUTER_BASE_URL",
        "PENGUIN_OPENROUTER_BASE_URL",
        "OPENROUTER_SITE_URL",
        "OPENROUTER_SITE_TITLE",
        "PENGUIN_API_BASE",
    ):
        monkeypatch.delenv(key, raising=False)
    codex = route == "codex"
    if codex:
        monkeypatch.setenv("OPENAI_OAUTH_ACCESS_TOKEN", token)
        monkeypatch.setenv("PENGUIN_OPENAI_TRANSPORT", "http")
        if account := os.environ.get(f"{prefix}_ACCOUNT_ID", "").strip():
            monkeypatch.setenv("OPENAI_ACCOUNT_ID", account)
    else:
        monkeypatch.setenv("OPENROUTER_API_KEY", token)
    return ModelConfig(
        model=model,
        provider="openai" if codex else "openrouter",
        client_preference="native" if codex else "openrouter",
        reasoning_enabled=False,
        native_tools=False,
        streaming_enabled=False,
        max_output_tokens=256,
    )


async def _smoke(core: Any, monkeypatch: pytest.MonkeyPatch, route: str) -> None:
    core.model_config = _configure(monkeypatch, route)
    core.conversation_manager.model_config = core.model_config
    pool = ConnectionPoolManager()
    monkeypatch.setattr(
        ConnectionPoolManager, "get_instance", classmethod(lambda _cls: pool)
    )
    monkeypatch.setattr(agent_lifecycle, "APIClient", APIClient)
    del core.run_agent_prompt_in_session
    sent = []

    async def sample(
        *,
        input_data: dict[str, str],
        agent_id: str,
        conversation_id: str,
        **_scope: Any,
    ) -> dict[str, str]:
        ctx = get_current_execution_context()
        assert ctx and ctx.agent_id == agent_id and ctx.session_id == conversation_id
        client = core._agent_api_clients[agent_id]
        messages = [{"role": "user", "content": input_data["text"]}]
        prepared = await client.prepare_request(
            messages, stream=False, max_output_tokens=256
        )
        assert prepared.route == _ROUTES[route]
        assert not prepared.body.get("tools")
        if route == "openrouter":
            assert client.client_handler.base_url == "https://openrouter.ai/api/v1"
        assert not sent
        sent.append(agent_id)
        text = await call_with_retry(
            api_client=client,
            messages=messages,
            streaming=False,
            stream_callback=None,
            extra_kwargs={"max_output_tokens": 256},
            retry_policy=ProviderRetryPolicy(max_retries=0),
        )
        lifecycle = client.get_last_request_lifecycle()
        assert lifecycle and lifecycle.status == ProviderRequestStatus.COMPLETED
        assert text.strip()
        return {"status": "completed", "assistant_response": text}

    core.process = sample
    try:
        async with asyncio.timeout(90), child_turn(core):
            receipt = await AgentAdmissionService(core).spawn(
                {
                    "id": "reader",
                    "initial_prompt": "Reply with the single word OK.",
                    "system_prompt": "Answer briefly.",
                    "context_policy": "task",
                    "default_tools": [],
                    "model_output_max_tokens": 256,
                }
            )
            result = aggregate_result({"status": "completed"})
        assert sent == ["reader"]
        assert result["status"] == "completed"
        assert result["child_aggregation"]["successful"] == [receipt.task.task_id]
    finally:
        clients = list(getattr(core, "_agent_api_clients", {}).values())
        await shutdown_agent_trees(core)
        for client in clients:
            handler = client.client_handler
            sdk = handler.client if route == "openrouter" else handler._client
            if sdk is not None:
                await sdk.close()
        await pool.close_all()


@pytest.mark.live
@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
async def test_live_child_request(
    core: Any, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """Exercise only the chosen real provider. Either route may incur charges."""
    await _smoke(core, monkeypatch, route)


@pytest.mark.parametrize("route", _ROUTES)
def test_smoke_needs_separate_consent_and_credentials(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    prefix = f"PENGUIN_LIVE_CHILD_{route.upper()}"
    monkeypatch.delenv(prefix, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "ambient")
    monkeypatch.setenv("OPENAI_OAUTH_ACCESS_TOKEN", "ambient")
    with pytest.raises(pytest.skip.Exception):
        _configure(monkeypatch, route)
    monkeypatch.setenv(prefix, "1")
    monkeypatch.delenv(f"{prefix}_TOKEN", raising=False)
    with pytest.raises(pytest.fail.Exception, match="explicitly"):
        _configure(monkeypatch, route)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _ROUTES)
async def test_offline_smoke_uses_one_scoped_request_without_tools(
    core: Any, monkeypatch: pytest.MonkeyPatch, route: str, tmp_path: Path
) -> None:
    block_network(monkeypatch)
    # A fresh tokenizer cache can trigger an unrelated vocabulary download.
    # This test exercises the transport and child lifetime, not token estimates.
    monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path / "empty-vocabulary"))
    monkeypatch.setattr(APIClient, "count_tokens", lambda *_args, **_kw: 17)
    prefix = f"PENGUIN_LIVE_CHILD_{route.upper()}"
    monkeypatch.setenv(prefix, "1")
    monkeypatch.setenv(
        f"{prefix}_MODEL", "gpt-5.2" if route == "codex" else "synthetic/model"
    )
    monkeypatch.setenv(f"{prefix}_TOKEN", "synthetic-test-token")
    monkeypatch.setenv(f"{prefix}_ACCOUNT_ID", "synthetic-account")
    for key in (
        "OPENAI_BASE_URL",
        "OPENROUTER_BASE_URL",
        "PENGUIN_OPENROUTER_BASE_URL",
    ):
        monkeypatch.setenv(key, "https://unused.invalid")
    requests = []

    async def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return reply("OK") if route == "codex" else answer("OK")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:

        def gateway(model_config: ModelConfig, **kwargs: Any) -> OpenRouterGateway:
            return OpenRouterGateway(model_config, http_client=http, **kwargs)

        async def client(_pool: Any, _url: str) -> httpx.AsyncClient:
            return http

        monkeypatch.setattr(
            "penguin.llm.adapters.openrouter.OpenRouterGateway", gateway
        )
        monkeypatch.setattr(ConnectionPoolManager, "get_client", client)
        await _smoke(core, monkeypatch, route)
    (request,) = requests
    assert request.url.host == ("chatgpt.com" if route == "codex" else "openrouter.ai")
    assert request.headers["authorization"] == "Bearer synthetic-test-token"
    assert not json.loads(request.content).get("tools")


def test_offline_network_guard_catches_an_unmocked_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An SDK bypassing HTTP mocks cannot reach DNS or an outbound socket."""
    # Install a non-networking fallback first, even if the guard regresses.
    fallback = Mock(side_effect=AssertionError("unprotected transport"))
    monkeypatch.setattr(socket, "getaddrinfo", fallback)
    monkeypatch.setattr(socket.socket, "connect", fallback)
    block_network(monkeypatch)
    with pytest.raises(pytest.fail.Exception, match="Offline provider tests"):
        socket.getaddrinfo("example.invalid", 443)
    with (
        socket.socket() as sock,
        pytest.raises(pytest.fail.Exception, match="Offline provider tests"),
    ):
        sock.connect(("192.0.2.1", 443))
    fallback.assert_not_called()
