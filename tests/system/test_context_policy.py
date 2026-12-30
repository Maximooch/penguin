"""Context settings apply consistently to startup, model switches and overrides."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from penguin.config import Config
from penguin.config_context import ContextPolicy
from penguin.core_runtime.model_runtime import apply_new_model_config
from penguin.core_runtime.startup import build_initial_model_config
from penguin.llm.contracts import LLMProviderCapabilities
from penguin.llm.model_config import ModelConfig
from penguin.system.context_window import ContextWindowManager
from penguin.system.state import MessageCategory
from penguin.utils.errors import ContextWindowExceededError

if TYPE_CHECKING:
    from pathlib import Path


def model(size: int) -> ModelConfig:
    return ModelConfig(
        model="test-model",
        provider="test",
        max_context_window_tokens=size,
    )


@pytest.mark.parametrize(
    ("strategy", "ceiling", "target", "output_share"),
    [
        ("speed", 0.45, 24_000, 0.05),
        ("balanced", 0.70, 48_000, 0.05),
        ("coherence", 0.85, 96_000, 0.05),
        ("archival", 0.85, 850_000, 0.20),
    ],
)
def test_presets(
    strategy: str,
    ceiling: float,
    target: int,
    output_share: float,
) -> None:
    policy = ContextPolicy.model_validate({"strategy": strategy})
    manager = ContextWindowManager(model(1_000_000), policy=policy)
    assert manager.model_context_window_tokens == 1_000_000
    assert manager.max_context_window_tokens == target
    assert manager.get_budget(MessageCategory.SYSTEM_OUTPUT).max_category_tokens == int(
        target * output_share
    )
    assert policy.input_limit(10_000) == int(10_000 * ceiling)
    assert ContextPolicy.model_validate(policy.model_dump()) == policy


def test_default_ceiling_respects_provider_and_history_constraints() -> None:
    caps = LLMProviderCapabilities(
        provider="test",
        model="test-model",
        max_context_tokens=40_000,
        vision=True,
        resumable=True,
        prompt_cache=True,
        provider_data={"supports_explicit_cache_breakpoints": True},
    )
    client = SimpleNamespace(get_provider_capabilities=lambda: caps)
    manager = ContextWindowManager(model(80_000), api_client=client, config_obj={})
    assert manager.policy.strategy == "balanced"
    assert manager.model_context_window_tokens == 40_000
    assert manager.input_ceiling == 28_000
    assert manager.capabilities.supports_prompt_cache
    assert manager.capabilities.supports_explicit_cache_breakpoints
    assert manager.capabilities.supports_stateful_continuation
    assert manager.capabilities.supports_vision
    assert not manager.capabilities.supports_vision_prefix_cache
    limited = model(20_000)
    limited.max_history_tokens = 2000
    manager.configure_model(limited, client)
    assert manager.model_context_window_tokens == 20_000
    assert manager.max_context_window_tokens == 2000


def test_nested_overrides_do_not_change_preset_or_drop_context_loader_fields() -> None:
    data = {
        "context": {
            "strategy": "speed",
            "ceiling": 0.50,
            "target_prompt_tokens": None,
            "tool_outputs": {"max_old_result_chars": 300},
            "additional_paths": ["docs"],
        }
    }
    policy = ContextPolicy.from_config(data)
    assert policy.input_limit(1_000_000) == 500_000
    assert policy.tool_outputs.protect_recent_tokens == 4_000
    assert policy.tool_outputs.max_old_result_chars == 300
    assert policy.model_dump()["additional_paths"] == ["docs"]
    assert ContextPolicy(strategy="speed").tool_outputs.max_old_result_chars == 512
    assert data["context"]["tool_outputs"] == {"max_old_result_chars": 300}


@pytest.mark.parametrize(
    "raw",
    [
        {"strategy": "unknown"},
        {"ceiling": 0},
        {"ceiling": 1.5},
        {"ceiling": float("nan")},
        {"ceiling": True},
        {"target_prompt_tokens": -1},
        {"target_prompt_tokens": False},
        {"budgets": {"tool_outputs": 0.75}},
        {"budgets": {"system": -0.1}},
        {"tool_outputs": {"protect_recent_tokens": -1}},
        {"tool_outputs": {"max_turn_chars": 32}},
        {"tool_outputs": {"old_result_policy": "invent"}},
    ],
)
def test_reject_invalid_policy(raw: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ContextPolicy.model_validate(raw)


def test_yaml_round_trip_preserves_explicit_history_and_diagnostic_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("PENGUIN_DEFAULT_MODEL", "PENGUIN_PROVIDER"):
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / "config.yml"
    path.write_text(
        """model:
  default: test-model
  provider: test
  context_window: 64000
  max_history_tokens: 15000
context:
  strategy: balanced
  ceiling: 0.50
  target_prompt_tokens: 40000
  autoload_project_docs: false
""",
        encoding="utf-8",
    )
    config = Config.load_config(path)
    assert config.diagnostics.max_context_tokens == 400_000
    restored = ContextPolicy.from_config(config.to_dict())
    assert restored == config.context
    assert restored.model_dump()["autoload_project_docs"] is False
    initial = build_initial_model_config(
        config,
        model=None,
        provider=None,
        default_model="other",
        default_provider="other",
        model_config_factory=ModelConfig,
    )
    manager = ContextWindowManager(initial, config_obj=config)
    assert manager.model_context_window_tokens == 64_000
    assert manager.max_context_window_tokens == 15_000
    with path.open("a", encoding="utf-8") as handle:
        handle.write("diagnostics:\n  max_context_tokens: 123456\n")
    assert Config.load_config(path).diagnostics.max_context_tokens == 123_456


def test_request_managers_isolate_tokenizers_caps_and_category_borrowing() -> None:
    root = ContextWindowManager(model(80_000), config_obj={})
    client = SimpleNamespace(model_config=model(10_000), count_tokens=len)
    scoped = root.for_request(api_client=client, reserved_tokens=500)
    other = root.for_request(reserved_tokens=1_000)
    assert scoped.token_counter("hello") == 5
    assert scoped.input_ceiling == 7_000
    assert scoped.max_context_window_tokens == 6_500
    assert other.max_context_window_tokens == 47_000
    assert root.max_context_window_tokens == 48_000
    scoped.update_usage(MessageCategory.CONTEXT, 2000)
    assert scoped.auto_rebalance_budgets()
    assert not root.get_usage(MessageCategory.CONTEXT)
    assert not other.get_usage(MessageCategory.CONTEXT)
    root.max_context_window_tokens = 1_000
    assert root.for_request(reserved_tokens=100).total_budget == 900
    with pytest.raises(ContextWindowExceededError):
        root.for_request(reserved_tokens=1_000)


def test_switch_updates_tokenizer_and_reapplies_absolute_target() -> None:
    manager = ContextWindowManager(model(20_000), config_obj={})
    owner = SimpleNamespace(
        system_prompt="fixed",
        conversation_manager=SimpleNamespace(context_window=manager),
    )
    client = SimpleNamespace(count_tokens=len, set_system_prompt=lambda _: None)
    apply_new_model_config(
        owner,
        model(200_000),
        context_window_tokens=170_000,
        api_client_factory=lambda **_: client,
    )
    assert manager.max_context_window_tokens == 48_000
    assert manager.token_counter("after") == 5


def test_agents_share_policy_with_independent_budgets(tmp_path: Path) -> None:
    from penguin.system.conversation_manager import ConversationManager

    policy = ContextPolicy(strategy="speed", autoload_project_docs=False)
    manager = ConversationManager(
        model_config=model(100_000),
        context_policy=policy,
        workspace_path=tmp_path,
        auto_save_interval=0,
    )
    try:
        manager._ensure_agent("other")
        child = manager.agent_context_windows["other"]
        assert child is not manager.context_window
        assert child.policy is manager.context_window.policy is policy
        assert child.max_context_window_tokens == 24_000
    finally:
        # Auto-save is disabled for the root and the child.
        for store in manager.agent_session_managers.values():
            store.flush_pending_saves()
