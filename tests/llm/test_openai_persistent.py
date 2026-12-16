"""Astra persistent reasoning is a Penguin variant, not a wire effort."""

import pytest

from penguin.llm.adapters.openai import OpenAIAdapter
from penguin.llm.contracts import LLMProviderError
from penguin.llm.model_config import ModelConfig
from penguin.llm.reasoning_variants import openai_reasoning_efforts
from penguin.llm.runtime import apply_reasoning_variant_override
from penguin.web.services.opencode_provider import _model_variants_payload

MODEL = "gpt-6.3-astra"


def test_persistent_scope(monkeypatch):
    assert openai_reasoning_efforts("openai/" + MODEL) == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "persistent",
    )
    assert "persistent" not in openai_reasoning_efforts("gpt-6.2-astra")
    monkeypatch.setenv("PENGUIN_PROVIDER", "openai")
    monkeypatch.setenv("PENGUIN_CLIENT_PREFERENCE", "native")
    monkeypatch.setenv("PENGUIN_MODEL", MODEL)
    monkeypatch.setenv("PENGUIN_REASONING_EFFORT", " Persistent ")
    monkeypatch.delenv("PENGUIN_REASONING_ENABLED", raising=False)
    assert ModelConfig.from_env().get_reasoning_config()["effort"] == "persistent"


@pytest.mark.asyncio
@pytest.mark.parametrize("oauth", [False, True])
async def test_persistent_request(monkeypatch, oauth):
    levels = ["low", "max"]
    config = ModelConfig(
        model=MODEL,
        provider="openai",
        client_preference="native",
        api_key="test",
        supported_reasoning_levels=levels,
    )
    adapter = OpenAIAdapter(config)
    monkeypatch.setattr(
        adapter,
        "_peek_oauth_record_for_prepare",
        lambda: {"type": "oauth", "access": "test"} if oauth else None,
    )
    variants = _model_variants_payload(
        "openai", MODEL, True, {"supported_reasoning_levels": levels}
    )
    assert (
        tuple(variants)
        == adapter.get_capabilities().reasoning_efforts
        == ("low", "max", "persistent")
    )
    messages = [{"role": "user", "content": "test"}]
    apply_reasoning_variant_override(config, "persistent")
    for tools in ([], [{"type": "clock"}, {"type": "function", "name": "run"}]):
        prepared = await adapter.prepare_request(messages, tools=tools, stream=True)
        assert ("oauth" in prepared.route) == oauth
        body = prepared.body
        assert body["reasoning"]["experimental"] == {"persistent": {"deadline": "24h"}}
        assert "effort" not in body["reasoning"]
        assert body["tools"].count({"type": "clock"}) == 1
        assert len(body["tools"]) == (2 if tools else 1)
    with pytest.raises(ValueError, match="Conversations"):
        await adapter.prepare_request(messages, conversation="conv_test")
    apply_reasoning_variant_override(config, "max")
    fixed = (await adapter.prepare_request(messages)).body
    assert fixed["reasoning"]["effort"] == "max"
    assert "experimental" not in fixed["reasoning"] and not fixed.get("tools")
    with pytest.raises(LLMProviderError, match="reasoning_deadline_exceeded"):
        adapter._record_responses_incomplete(
            {"incomplete_details": {"reason": "reasoning_deadline_exceeded"}}
        )
    assert adapter.get_last_error().retryable is False
