"""Offline parity between native SDK and subscription Responses requests."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import AsyncOpenAI

from penguin.llm.adapters.openai import OpenAIAdapter
from penguin.llm.codex_routing import CURRENT_CODEX_ROUTING, CodexRouting
from penguin.llm.model_config import ModelConfig
from penguin.llm.runtime import prepare_native_tool_kwargs
from penguin.system.execution_context import ExecutionContext, execution_context_scope
from penguin.web.services import opencode_provider, provider_catalog

from .codex_oauth_fixtures import (
    FakeCodexTransport,
    FakeResponse,
    codex_completed_text,
    install_oauth_codex_test_auth,
)

try:
    import httpx2 as sdk_httpx
except ImportError:
    import httpx as sdk_httpx


MESSAGES = [{"role": "user", "content": "What changed?"}]


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "OPENAI_OAUTH_ACCESS_TOKEN",
        "OPENAI_BASE_URL",
        "OPENAI_ACCOUNT_ID",
        "PENGUIN_OPENAI_TRANSPORT",
        "PENGUIN_PARALLEL_TOOLS",
        "PENGUIN_PARALLEL_TOOL_CALLS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        "penguin.llm.adapters.openai.get_provider_credential", lambda _: None
    )


def _config(**options: Any) -> ModelConfig:
    return ModelConfig(
        provider="openai",
        model="gpt-5.2",
        client_preference="native",
        api_key="sk-test",
        reasoning_enabled=True,
        reasoning_effort="high",
        **options,
    )


def _tools(config: ModelConfig, *names: str) -> dict[str, Any]:
    tools = [
        {"type": "function", "name": name, "parameters": {"type": "object"}}
        for name in names
    ]
    return prepare_native_tool_kwargs(
        config, SimpleNamespace(get_responses_tools=lambda: tools)
    )


def _load_catalog(monkeypatch: pytest.MonkeyPatch, **item: Any) -> dict[str, Any]:
    auth = {"type": "oauth", "access": "access", "accountId": "account"}
    monkeypatch.setattr(provider_catalog, "_OPENAI_CODEX_MODELS_CACHE", {})
    monkeypatch.setattr(
        provider_catalog, "get_provider_credentials", lambda: {"openai": auth}
    )

    def send(_client: Any, url: str, **kwargs: Any) -> httpx.Response:
        assert kwargs["headers"]["Authorization"] == "Bearer access"
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"models": [{"slug": "gpt-5.2", "visibility": "list", **item}]},
        )

    monkeypatch.setattr(httpx.Client, "get", send)
    return provider_catalog.codex_oauth_provider_models(auth)["openai"]["gpt-5.2"]


@pytest.mark.parametrize("subscription", [False, True], ids=["sdk", "subscription"])
@pytest.mark.usefixtures("isolate_codex_pool")
@pytest.mark.asyncio
async def test_advertised_options_reach_wire_without_reasoning_levels(
    monkeypatch: pytest.MonkeyPatch, subscription: bool
) -> None:
    _load_catalog(
        monkeypatch,
        support_verbosity=True,
        default_verbosity="low",
        supports_reasoning_summaries=True,
        supports_reasoning_summary_parameter=False,
        supports_parallel_tool_calls=True,
    )
    config = _config()
    provider_catalog.apply_cached_codex_model_metadata(config)
    assert config.supports_reasoning_summaries is False
    assert config.reasoning_effort == "high"
    kwargs = _tools(config, "read_file", "list_files")
    assert kwargs["parallel_tool_calls"] is True
    kwargs["text"] = {"verbosity": "high", "discard": "invalid option"}
    adapter = OpenAIAdapter(config)
    expected = {
        "parallel_tool_calls": True,
        "reasoning": {"effort": "high"},
        "text": {"verbosity": "high"},
    }
    sent: list[dict[str, Any]] = []

    async def capture(request: Any) -> Any:
        sent.append(json.loads(request.content))
        return sdk_httpx.Response(
            200,
            json={
                "id": "resp_test",
                "status": "completed",
                "model": "gpt-5.2",
                "object": "response",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "ok", "annotations": []}
                        ],
                    }
                ],
            },
        )

    if subscription:
        install_oauth_codex_test_auth(monkeypatch)
        transport = FakeCodexTransport(
            [FakeResponse(200, lines=codex_completed_text("ok"))]
        )
        monkeypatch.setattr(httpx, "AsyncClient", transport.async_client_class())
    else:
        adapter._client = AsyncOpenAI(
            api_key="sk-test",
            max_retries=0,
            http_client=sdk_httpx.AsyncClient(
                transport=sdk_httpx.MockTransport(capture)
            ),
        )
    token = CURRENT_CODEX_ROUTING.set(CodexRouting("session-private"))
    try:
        prepared = await adapter.prepare_request(MESSAGES, **kwargs)
        result = await adapter.create_completion(MESSAGES, **kwargs)
    finally:
        CURRENT_CODEX_ROUTING.reset(token)
        if not subscription:
            await adapter.client.close()
    if subscription:
        sent = [request["json"] for request in transport.requests]
    assert result == "ok"
    assert len(sent) == 1
    key = prepared.body["prompt_cache_key"]
    assert len(key) == 64 and "session-private" not in key
    for body in (prepared.body, sent[0]):
        assert {field: body[field] for field in expected} == expected
        assert body["prompt_cache_key"] == key
    capabilities = adapter.get_capabilities()
    assert capabilities.prompt_cache
    assert capabilities.provider_data["supports_prompt_cache_key"] is True
    assert capabilities.provider_data["supports_reasoning_summaries"] is False
    assert capabilities.provider_data["supports_parallel_tool_calls"] is True


@pytest.mark.asyncio
async def test_cache_affinity_survives_turns_and_separates_concurrent_sessions() -> (
    None
):
    adapter = OpenAIAdapter(_config())

    async def prepare(session: str | None, request: str) -> str | None:
        context = ExecutionContext(session_id=session, request_id=request)
        with execution_context_scope(context):
            await asyncio.sleep(0)
            prepared = await adapter.prepare_request(MESSAGES)
            return prepared.body.get("prompt_cache_key")

    left, right, repeat = await asyncio.gather(
        prepare("left", "one"), prepare("right", "one"), prepare("left", "two")
    )
    assert left and right and left != right and left == repeat
    assert await prepare(None, "one") is None
    assert (await adapter.prepare_request(MESSAGES, conversation="left")).body[
        "prompt_cache_key"
    ] == left
    adapter.model_config.api_base = "https://proxy.invalid/v1"
    assert await prepare("left", "one") is None
    assert not adapter.get_capabilities().prompt_cache


@pytest.mark.parametrize(
    ("supports", "names", "env", "expected"),
    [
        (True, ("read_file",), "0", False),
        (True, ("read_file",), "4", True),
        (False, ("read_file",), "true", False),
        (None, ("read_file",), "true", None),
        (True, ("read_file", "write_file"), "4", False),
        (True, ("execute_command",), "4", False),
        (True, ("mcp_unknown",), "4", False),
        (True, (), "4", None),
    ],
)
@pytest.mark.asyncio
async def test_parallelism_requires_model_and_safe_tools(
    monkeypatch: pytest.MonkeyPatch,
    supports: bool | None,
    names: tuple[str, ...],
    env: str,
    expected: bool | None,
) -> None:
    monkeypatch.setenv("PENGUIN_PARALLEL_TOOLS", env)
    config = _config(supports_parallel_tool_calls=supports)
    kwargs = _tools(config, *names)
    assert kwargs.get("parallel_tool_calls") is expected
    # A caller trying to force parallelism cannot bypass the final safety check.
    kwargs["parallel_tool_calls"] = True
    body = (await OpenAIAdapter(config).prepare_request(MESSAGES, **kwargs)).body
    assert body.get("parallel_tool_calls") is expected


@pytest.mark.parametrize("subscription", [False, True])
@pytest.mark.asyncio
async def test_hosted_clock_disables_parallel_request_after_tool_preparation(
    monkeypatch: pytest.MonkeyPatch, subscription: bool
) -> None:
    if subscription:
        install_oauth_codex_test_auth(monkeypatch)
    config = ModelConfig(
        model="gpt-6.3-astra",
        provider="openai",
        client_preference="native",
        api_key="sk-test",
        reasoning_enabled=True,
        reasoning_effort="persistent",
        supports_parallel_tool_calls=True,
        supports_reasoning_summaries=False,
    )
    kwargs = _tools(config, "read_file")
    assert kwargs["parallel_tool_calls"] is True
    body = (await OpenAIAdapter(config).prepare_request(MESSAGES, **kwargs)).body
    assert {"type": "clock"} in body["tools"]
    assert body["parallel_tool_calls"] is False
    assert "summary" not in body["reasoning"]
    assert "experimental" in body["reasoning"]


@pytest.mark.asyncio
async def test_explicit_summary_opt_out_sends_only_responses_reasoning_fields() -> None:
    config = _config(supports_reasoning_summaries=True, reasoning_exclude=True)
    body = (await OpenAIAdapter(config).prepare_request(MESSAGES)).body
    assert body["reasoning"] == {"effort": "high"}


@pytest.mark.parametrize("subscription", [False, True])
@pytest.mark.asyncio
async def test_output_format_is_independent_of_catalog_verbosity(
    monkeypatch: pytest.MonkeyPatch, subscription: bool
) -> None:
    if subscription:
        install_oauth_codex_test_auth(monkeypatch)
    config = _config(supports_verbosity=True, default_verbosity="low")
    adapter = OpenAIAdapter(config)
    schema = {
        "name": "answer",
        "strict": True,
        "schema": {"type": "object", "properties": {}},
    }
    original = deepcopy(schema)
    request = await adapter.prepare_request(
        MESSAGES,
        verbosity="high",
        response_format={"type": "json_schema", "json_schema": schema},
    )
    assert request.body["text"] == {"format": {"type": "json_schema", **schema}}
    assert "response_format" not in request.body
    assert schema == original
    assert (await adapter.prepare_request(MESSAGES)).body["text"] == {
        "verbosity": "low"
    }
    config.verbosity = "medium"
    assert (await adapter.prepare_request(MESSAGES)).body["text"] == {
        "verbosity": "medium"
    }
    assert (await adapter.prepare_request(MESSAGES, verbosity="high")).body["text"] == {
        "verbosity": "high"
    }
    config.supports_verbosity = False
    assert (
        "text"
        not in (
            await adapter.prepare_request(MESSAGES, text={"verbosity": "high"})
        ).body
    )
    assert (
        await adapter.prepare_request(
            MESSAGES, text={"format": {"type": "json_object"}}
        )
    ).body["text"] == {"format": {"type": "json_object"}}


def test_only_advertised_model_options_reach_provider_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conf = _load_catalog(
        monkeypatch,
        supports_verbosity=True,
        default_verbosity="MEDIUM",
        supports_reasoning_summary_parameter=True,
        parallel_tool_calls=True,
        additional_speed_tiers=["fast", "ultrafast", "sensitive-value"],
        private="secret",
    )
    expected = {
        "supports_verbosity": True,
        "default_verbosity": "medium",
        "supports_reasoning_summaries": True,
        "supports_parallel_tool_calls": True,
        "service_tiers": ["fast", "ultrafast"],
    }
    for render in (
        opencode_provider._config_model_payload,
        opencode_provider._provider_list_model_payload,
    ):
        assert render("gpt-5.2", "openai", conf)["options"] == expected
        assert render("gpt-5.2", "openrouter", conf)["options"] == {}
    assert opencode_provider._model_options("openai", {"source": "codex"}) == {}


def test_invalid_flags_and_levels_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    _load_catalog(
        monkeypatch,
        support_verbosity="true",
        default_verbosity="low",
        supports_parallel_tool_calls=1,
        additional_speed_tiers=42,
        service_tiers="fast",
    )
    config = _config()
    provider_catalog.apply_cached_codex_model_metadata(config)
    assert config.supports_parallel_tool_calls is None
    assert config.supports_verbosity is None
    assert config.default_verbosity is None


def test_model_specific_options_have_no_effect_on_other_providers() -> None:
    settings = {
        "gpt-5.2": {
            "support_verbosity": True,
            "default_verbosity": "low",
            "verbosity": "high",
            "supports_parallel_tool_calls": True,
        }
    }
    config = ModelConfig.for_model("gpt-5.2", provider="openai", model_configs=settings)
    assert config.get_config()["verbosity"] == "high"
    assert config.supports_verbosity is True
    other = ModelConfig.for_model(
        "gpt-5.2", provider="openrouter", model_configs=settings
    )
    assert other.supports_verbosity is None
    assert other.supports_parallel_tool_calls is None
    assert "verbosity" not in other.get_config()
