"""Runtime and mapping configuration share one schema and token policy."""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import pytest
import yaml

from penguin import config_schema
from penguin.config import Config, DiagnosticsConfig, SecurityConfig
from penguin.config_access import public_model_settings, setting
from penguin.llm.model_config import ModelConfig


@pytest.fixture(autouse=True)
def model_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DEFAULT_MODEL",
        "DEFAULT_PROVIDER",
        "CLIENT_PREFERENCE",
        "PROVIDER",
        "MODEL",
        "TEMPERATURE",
        "MAX_OUTPUT_TOKENS",
        "MAX_TOKENS",
        "MAX_CONTEXT_WINDOW_TOKENS",
        "CONTEXT_WINDOW",
        "MAX_HISTORY_TOKENS",
    ):
        monkeypatch.delenv("PENGUIN_" + name, raising=False)


@pytest.mark.parametrize(
    "source",
    [
        "",
        "{}",
        "diagnostics: null",
        "diagnostics: {}",
        "output: {}",
        "diagnostics:\n  max_context_tokens: null",
    ],
)
def test_all_construction_paths_preserve_runtime_default(
    tmp_path: Path, source: str
) -> None:
    path = tmp_path / "config.yml"
    path.write_text(source, encoding="utf-8")
    config = Config.load_config(path)
    assert Config is config_schema.Config
    assert SecurityConfig is config_schema.SecurityConfig
    assert config.diagnostics == DiagnosticsConfig() == Config().diagnostics
    assert config.get("diagnostics")["max_context_tokens"] == 400_000
    assert config.get("extra_setting", False) is False


def test_diagnostics_example_matches_schema() -> None:
    path = Path(__file__).resolve().parents[1] / "penguin" / "config.example.yml"
    example = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert example["diagnostics"] == DiagnosticsConfig().to_dict()


def test_dictionary_and_typed_settings_remain_independent(tmp_path: Path) -> None:
    path = tmp_path / "config.yml"
    path.write_text(
        """
model:
  default: offline-example
  provider: sample
  temperature: 0
  max_output_tokens: 123
  context_window: 51200
  streaming_enabled: false
diagnostics:
  enabled: 'false'
  max_context_tokens: 123456
output:
  show_tool_results: false
performance:
  fast_startup: true
mcp:
  servers:
    sample:
      command: fake
""",
        encoding="utf-8",
    )
    config = Config.load_config(path)
    exported = config.to_dict()
    assert config.diagnostics.max_context_tokens == 123456
    assert not config.diagnostics.enabled
    assert config.get("diagnostics") == exported["diagnostics"]
    assert config.get("output")["show_tool_results"] is False
    assert config.get("performance")["fast_startup"] is True
    assert setting(exported, "temperature", 1) == setting(config, "temperature", 1) == 0
    assert config.model == exported["model"] == config.get("model")
    assert config.model["default"] == "offline-example"
    assert config.model["streaming_enabled"] is False
    assert config.model["max_output_tokens"] == 123
    assert config.model_config.max_context_window_tokens == 51200
    assert "get" not in config.model
    exported["mcp"]["servers"]["sample"]["command"] = "changed"
    assert config.mcp["servers"]["sample"]["command"] == "fake"
    json.dumps(exported)


@pytest.mark.parametrize("invalid", [-1, 0, True, 1.5, "broken"])
def test_malformed_diagnostics_limit_is_not_a_context_override(invalid: object) -> None:
    with pytest.raises(ValueError, match=r"diagnostics\.max_context_tokens"):
        DiagnosticsConfig.from_dict({"max_context_tokens": invalid})


def test_public_model_projection_omits_credentials_and_detaches_nested_values() -> None:
    model = ModelConfig(
        provider="sample",
        model="sample",
        api_key="fixture",
        supported_reasoning_levels=["low", "high"],
    )
    projected = public_model_settings(model)
    assert "fixture" not in json.dumps(projected)
    projected["supported_reasoning_levels"].append("unexpected")
    assert "unexpected" not in model.supported_reasoning_levels
    assert public_model_settings({"default": "test", "api_key": "fixture"}) == {
        "default": "test"
    }


@pytest.mark.parametrize("factory", ["env", "model"])
def test_token_aliases_warn_only_when_selected(
    monkeypatch: pytest.MonkeyPatch, factory: str
) -> None:
    def build() -> ModelConfig:
        if factory == "env":
            return ModelConfig.from_env()
        return ModelConfig.for_model("sample", provider="sample", model_configs={})

    monkeypatch.setenv("PENGUIN_MAX_TOKENS", "512")
    monkeypatch.setenv("PENGUIN_CONTEXT_WINDOW", "20480")
    with pytest.warns(DeprecationWarning) as found:
        old = build()
    assert {str(item.message).split()[0] for item in found} == {
        "PENGUIN_MAX_TOKENS",
        "PENGUIN_CONTEXT_WINDOW",
    }
    assert (old.max_output_tokens, old.max_context_window_tokens) == (512, 20480)
    monkeypatch.setenv("PENGUIN_MAX_OUTPUT_TOKENS", "1024")
    monkeypatch.setenv("PENGUIN_MAX_CONTEXT_WINDOW_TOKENS", "32768")
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        current = build()
    assert (current.max_output_tokens, current.max_context_window_tokens) == (
        1024,
        32768,
    )


def test_named_limits_take_precedence_over_generic_overrides(tmp_path: Path) -> None:
    path = tmp_path / "config.yml"
    path.write_text(
        """
model:
  default: sample
  provider: sample
  max_output_tokens: 3200
  context_window: 20000
model_configs:
  sample:
    max_tokens: 2048
    context_window: 16384
""",
        encoding="utf-8",
    )
    resolved = Config.load_config(path).model_config
    assert resolved.max_output_tokens == 2048
    assert resolved.max_context_window_tokens == 16384
