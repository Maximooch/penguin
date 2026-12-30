"""Model selection and startup ownership for direct and interactive commands."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest

from penguin.cli.bootstrap import build_runtime, compatible_config
from penguin.cli.model_runtime import project_reasoning_config, resolve_cli_model
from penguin.config import Config
from penguin.llm.model_config import ModelConfig

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "PENGUIN_API_BASE",
        "PENGUIN_DEFAULT_PROVIDER",
        "PENGUIN_DEFAULT_MODEL",
        "PENGUIN_CLIENT_PREFERENCE",
        "PENGUIN_MAX_OUTPUT_TOKENS",
        "PENGUIN_MAX_TOKENS",
        "PENGUIN_MAX_HISTORY_TOKENS",
    ):
        monkeypatch.delenv(name, raising=False)


def select(config: Any, target: str | None = None, **kw: Any) -> ModelConfig:
    return resolve_cli_model(
        config,
        model_override=target,
        default_model="test",
        default_provider="openrouter",
        **kw,
    )


@pytest.mark.parametrize("override", [None, "gpt-5.6-sol"])
@pytest.mark.parametrize("enabled", [True, False, None])
def test_unchanged_model_is_private_and_preserves_intent(
    enabled: bool | None, override: str | None
) -> None:
    source = ModelConfig(
        model="gpt-5.6-sol",
        provider="openai",
        client_preference="native",
        reasoning_enabled=enabled,
        supported_reasoning_levels=["low", "medium"],
        streaming_enabled=True,
        api_key="source-secret",
        use_responses_api=True,
        supports_verbosity=True,
        temperature=0,
        native_tools=True,
    )
    copy = select(Config(model_config=source), override, no_streaming=True)
    assert copy is not source
    assert copy.model == source.model
    assert copy.reasoning_enabled == source.reasoning_enabled
    assert copy._reasoning_enabled_explicit == (enabled is not None)
    assert copy._reasoning_effort_explicit is False
    assert copy.use_responses_api and copy.supports_verbosity and copy.native_tools
    assert copy.api_key == "source-secret"
    assert copy.temperature == 0
    assert not copy.streaming_enabled and source.streaming_enabled
    copy.supported_reasoning_levels.append("high")
    assert "high" not in source.supported_reasoning_levels


@pytest.mark.parametrize(
    ("provider", "source_id", "target", "expected"),
    [
        ("openai", "gpt-4o", "gpt-5.6-sol", True),
        ("openai", "gpt-5.6-sol", "gpt-4o", False),
        ("openrouter", "openai/gpt-4o", "anthropic/claude-sonnet-4.5", True),
        ("openrouter", "anthropic/claude-sonnet-4.5", "openai/gpt-4o", False),
        ("anthropic", "anthropic/claude-sonnet-4.5", "claude-3-haiku", False),
    ],
)
def test_override_recomputes_capabilities(
    provider: str, source_id: str, target: str, expected: bool
) -> None:
    source = ModelConfig(
        model=source_id,
        provider=provider,
        client_preference="native" if provider != "openrouter" else "openrouter",
        api_base="https://route.invalid",
        api_key="private",
        max_output_tokens=123,
        native_tools=True,
        supports_reasoning=not expected,
        reasoning_effort="high",
        service_tier="priority",
        streaming_enabled=False,
    )
    output = select(Config(model_config=source), target)
    assert (output.provider, output.model) == (provider, target)
    assert output.supports_reasoning is expected
    assert output.reasoning_enabled is expected
    assert output.native_tools is not True and output.reasoning_effort != "high"
    assert output.max_output_tokens != 123
    assert output.api_key == "private" and output.api_base == "https://route.invalid"
    assert not output.streaming_enabled


@pytest.mark.parametrize("effort", ["high", "unknown", None])
def test_named_target_controls_route_limits_and_reasoning(
    effort: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PENGUIN_API_BASE", "https://source.invalid")
    source = ModelConfig(
        model="original",
        provider="openrouter",
        api_key="router-secret",
        api_base="https://source.invalid",
        streaming_enabled=False,
    )
    config = Config(
        model_config=source,
        model_configs={
            "next": {
                "provider": "openai",
                "max_output_tokens": 4321,
                "streaming_enabled": True,
                "use_responses_api": True,
                "supported_reasoning_levels": ["low", "medium", "high"],
                "reasoning": {"effort": effort},
                "native_tools": True,
            }
        },
    )
    target = select(config, "next")
    assert target.provider == "openai" and target.client_preference == "native"
    assert target.api_base is None and target.api_key is None
    assert target.max_output_tokens == 4321
    assert target.streaming_enabled and target.use_responses_api and target.native_tools
    assert target.reasoning_effort == ("high" if effort == "high" else "medium")
    assert not select(config, "next", no_streaming=True).streaming_enabled


@pytest.mark.parametrize("target", ["ollama/ollama/custom:tag", "local/model"])
def test_local_selector_drops_cloud_state(target: str) -> None:
    source = ModelConfig(
        model="gpt-5",
        provider="openai",
        api_key="source-secret",
        api_base="https://cloud.invalid",
        native_tools=True,
        use_responses_api=True,
    )
    local = select(Config(model_config=source), target)
    assert local.provider == target.split("/", 1)[0]
    assert local.model == target.split("/", 1)[1]
    assert local.client_preference == "native"
    assert local.api_key is None and local.api_base is None
    assert not local.native_tools and not local.use_responses_api
    assert select(Config(model_config=local)).model == local.model


@pytest.mark.parametrize("explicit", [None, 8000])
def test_projection_knows_which_budget_was_inferred(
    tmp_path: Path, explicit: int | None
) -> None:
    path = tmp_path / "config.yml"
    path.write_text(
        "model:\n  provider: openrouter\n  default: anthropic/claude-sonnet-4.5\n"
        + ("  reasoning:\n    max_tokens: 8000\n" if explicit else ""),
        encoding="utf-8",
    )
    config = Config.load_config(path)
    resolved = select(config)
    assert resolved.get_reasoning_config() == {"max_tokens": explicit or 2000}
    assert project_reasoning_config(resolved)["reasoning_max_tokens"] == explicit
    assert config.model.get("reasoning_max_tokens") == explicit


def test_legacy_config_does_not_mutate_or_publish_secrets() -> None:
    raw = {
        "model": {
            "default": "openai/gpt-5",
            "provider": "openrouter",
            "temperature": 0,
            "reasoning": {"enabled": False},
            "max_tokens": 345,
            "api_key": "secret",
        },
        "api": {"base_url": "https://base.invalid"},
    }
    original = deepcopy(raw)
    for config in (raw, SimpleNamespace(model=lambda: raw["model"], api=raw["api"])):
        resolved = select(config)
        assert resolved.api_base == "https://base.invalid"
        assert not resolved.reasoning_enabled
        assert resolved.temperature == 0 and resolved.max_output_tokens == 345
        assert resolved.api_key is None
    adapted = compatible_config(raw)
    assert not adapted.diagnostics.enabled and adapted.model.temperature == 0
    assert raw == original


def factories() -> dict[str, Any]:
    config = Config(
        model_config=ModelConfig(
            model="gpt-4o",
            provider="openai",
            client_preference="native",
            api_key="test-private",
        ),
        fast_startup=True,
    )
    return {
        "load_config": Mock(return_value=config),
        "ensure_env": Mock(),
        "default_model": "fallback",
        "default_provider": "openai",
        "model_override": "gpt-5.6-sol",
        "no_streaming": True,
        "fast_startup": False,
        "client_factory": Mock(
            return_value=SimpleNamespace(
                set_system_prompt=Mock(),
                aclose=AsyncMock(),
            )
        ),
        "tool_factory": Mock(
            return_value=SimpleNamespace(
                close_memory_provider=AsyncMock(),
                close_mcp=Mock(),
            )
        ),
        "core_factory": Mock(
            return_value=SimpleNamespace(
                conversation_manager=SimpleNamespace(close=Mock()),
            )
        ),
        "interface_factory": Mock(),
        "register_core": Mock(),
        "system_prompt": "test",
        "log_error": Mock(),
    }


async def test_startup_publishes_a_coherent_selection() -> None:
    options = factories()
    startup = await build_runtime(**options)
    assert startup.model.model == "gpt-5.6-sol"
    assert startup.model is startup.config.model_config
    assert options["load_config"].return_value.model_config.model == "gpt-4o"
    assert options["core_factory"].call_args.kwargs["model_config"] is startup.model
    assert options["client_factory"].call_args.kwargs["model_config"] is startup.model
    tool_settings = options["tool_factory"].call_args.args[0]
    assert tool_settings["model"]["default"] == "gpt-5.6-sol"
    assert "test-private" not in repr(tool_settings)
    assert options["tool_factory"].call_args.kwargs["fast_startup"]
    options["register_core"].assert_called_once_with(startup.core)
    startup.client.aclose.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        "load_config",
        "ensure_env",
        "client_factory",
        "tool_factory",
        "core_factory",
        "interface_factory",
        "register_core",
    ],
)
async def test_failure_unwinds_only_acquired_services(failure: str) -> None:
    options = factories()
    options[failure].side_effect = ValueError("startup failed")
    with pytest.raises(ValueError, match="startup failed"):
        await build_runtime(**options)
    if failure not in {"load_config", "ensure_env", "client_factory"}:
        options["client_factory"].return_value.aclose.assert_awaited_once()
    if failure in {"core_factory", "interface_factory", "register_core"}:
        options["tool_factory"].return_value.close_memory_provider.assert_awaited_once()
        options["tool_factory"].return_value.close_mcp.assert_called_once()
    if failure != "register_core":
        options["register_core"].assert_not_called()
