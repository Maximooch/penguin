"""Contract checks for the public model examples, without a live provider."""

from __future__ import annotations

import ast
import inspect
import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from penguin.agent.persona_runtime import model_config_for_agent_settings
from penguin.config import Config
from penguin.core_runtime.agent_lifecycle_facade import AgentLifecycleCoreFacade
from penguin.llm.provider_transform import native_tool_format
from penguin.multi.admission import validate_spawn_request
from scripts import recommended_models as generator

_ROOT = Path(__file__).resolve().parents[1]
_DOCS = _ROOT / "docs" / "docs"
_CATALOG = generator.load_catalog()
_PROFILES = [*_CATALOG.models, *_CATALOG.teams]


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DEFAULT_MODEL",
        "DEFAULT_PROVIDER",
        "CLIENT_PREFERENCE",
        "PROVIDER",
        "MODEL",
        "API_BASE",
        "TEMPERATURE",
        "MAX_TOKENS",
        "MAX_OUTPUT_TOKENS",
        "MAX_CONTEXT_WINDOW_TOKENS",
        "CONTEXT_WINDOW",
        "MAX_HISTORY_TOKENS",
    ):
        monkeypatch.delenv("PENGUIN_" + name, raising=False)


def _check_model(actual: Any, expected: generator.Model) -> None:
    assert actual.model == expected.model
    assert actual.provider == expected.provider
    assert actual.client_preference == expected.client_preference
    assert actual.max_output_tokens == expected.max_output_tokens
    assert (
        native_tool_format(actual)
        == {
            "openrouter": "openai_chat",
            "openai": "openai_responses",
            "anthropic": "anthropic",
        }[expected.provider]
    )


@pytest.mark.parametrize("name", _PROFILES)
def test_every_published_fragment_loads_with_the_real_runtime(
    name: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert generator.main(["--config", name]) == 0
    fragment = capsys.readouterr().out
    document = (_DOCS / "recommended-models.md").read_text(encoding="utf-8")
    assert f"### {name}\n\n```yaml\n{fragment}```" in document
    path = tmp_path / "config.yml"
    path.write_text(fragment, encoding="utf-8")
    config = Config.load_config(path)
    team = _CATALOG.teams.get(name)
    _check_model(config.model_config, _CATALOG.models[team.main if team else name])
    if not team:
        assert not config.agent_personas
        return

    assert set(config.agent_personas) == {"researcher", "reviewer"}
    for persona_name, persona in config.agent_personas.items():
        assert persona.permissions == {"mode": "read_only"}
        assert persona.default_tools == ["read_file", "grep_search"]
        assert not persona.activate_by_default
        resolved = model_config_for_agent_settings(
            persona.model,
            model_configs=config.model_configs,
            current_model_config=config.model_config,
        )
        assert resolved is not config.model_config
        _check_model(resolved, _CATALOG.models[getattr(team, persona_name)])


def test_subagent_example_binds_to_real_admission_signature() -> None:
    markdown = generator.render_docs(_CATALOG)
    code = markdown.split("```python\n")[1].split("```")[0]
    loop = ast.parse(code).body[0]
    assert isinstance(loop, ast.For)
    assert set(ast.literal_eval(loop.iter)) == {"researcher", "reviewer"}
    (call,) = (node for node in ast.walk(loop) if isinstance(node, ast.Call))
    assert isinstance(call.func, ast.Attribute)
    assert call.func.attr == "create_sub_agent"
    for name in ast.literal_eval(loop.iter):
        options = {
            keyword.arg: name
            if isinstance(keyword.value, ast.Name)
            else ast.literal_eval(keyword.value)
            for keyword in call.keywords
        }
        inspect.signature(AgentLifecycleCoreFacade.create_sub_agent).bind(
            None, name, **options
        )
        assert options["context_policy"] == "task"
        assert options["share_session"] is options["share_context_window"] is False
        validate_spawn_request(
            {"id": name, "parent": options.pop("parent_agent_id"), **options}
        )


def test_checked_in_page_sidebar_and_example_follow_catalog() -> None:
    assert generator.main(["--check"]) == 0
    sidebar = (_ROOT / "docs" / "sidebars.ts").read_text(encoding="utf-8")
    assert "id: 'recommended-models'" in sidebar
    docs = (_DOCS / "recommended-models.md").read_text(encoding="utf-8")
    examples = re.findall(r"```yaml\n(.*?)```", docs, flags=re.DOTALL)
    assert len(examples) == len(_PROFILES)
    for entry in _CATALOG.models.values():
        assert f"[`{entry.model}`]({entry.source})" in docs
    example = yaml.safe_load(
        (_ROOT / "penguin" / "config.example.yml").read_text(encoding="utf-8")
    )
    expected = _CATALOG.configuration("router-team")
    assert expected["model"].items() <= example["model"].items()
    for name, settings in expected["model_configs"].items():
        assert settings.items() <= example["model_configs"][name].items()
    for name, persona in expected["agents"].items():
        assert example["agents"][name]["model"] == persona["model"]
    for persona in example["agents"].values():
        if reference := persona.get("model", {}).get("id"):
            assert reference in example["model_configs"]


def test_quick_start_and_config_reference_point_to_the_catalog() -> None:
    router = _CATALOG.models["router-gpt"].model
    native = _CATALOG.models["openai-gpt"].model
    for guide in ("configuration.md", "getting_started.md"):
        text = (_DOCS / guide).read_text(encoding="utf-8")
        assert f"PENGUIN_DEFAULT_MODEL={router}" in text
        assert f"default: {native}" in text or f"default: {router}" in text
        assert "(./recommended-models.md)" in text
    content = (_DOCS / "recommended-models.md").read_text(encoding="utf-8")
    for link in re.findall(r"\]\((\./[^)]+)\)", content):
        assert (_DOCS / link.split("#", 1)[0]).is_file()


def test_public_json_is_deterministic_and_free_of_runtime_settings(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "private-credential")
    monkeypatch.setenv("PENGUIN_API_BASE", "private-endpoint")
    monkeypatch.setenv("PENGUIN_DEFAULT_MODEL", "other")
    assert generator.main(["--json"]) == 0
    output = capsys.readouterr().out
    assert output == _CATALOG.public_json()
    assert json.loads(output) == _CATALOG.model_dump(mode="json")
    assert generator.Catalog.model_validate_json(output) == _CATALOG
    assert "private-" not in output
    assert "api_key" not in output


@pytest.mark.parametrize(
    "problem",
    [
        "key",
        "url",
        "unknown",
        "provider",
        "client",
        "syntax",
        "duplicate",
        "profile",
        "cross_route",
        "tool",
        "tokens",
        "version",
        "date",
        "markdown",
    ],
)
def test_invalid_sources_fail_before_generation(problem: str) -> None:
    data = _CATALOG.model_dump()
    model = data["models"]["router-haiku"]
    team = data["teams"]["router-team"]
    if problem == "key":
        model["api_key"] = "private"
    elif problem == "url":
        model["source"] = "https://foreign.invalid/?credential=private"
    elif problem == "unknown":
        team["main"] = "missing"
    elif problem == "provider":
        model["provider"] = "anthropic"
    elif problem == "client":
        model["client_preference"] = "native"
    elif problem == "syntax":
        model["model"] = "other/../model"
    elif problem == "duplicate":
        data["models"]["second"] = deepcopy(model)
    elif problem == "profile":
        data["teams"]["router-gpt"] = deepcopy(team)
    elif problem == "cross_route":
        team["researcher"] = "openai-mini"
    elif problem == "tool":
        team["tools"] = ["execute_command"]
    elif problem == "tokens":
        model["max_output_tokens"] = -1
    elif problem == "version":
        data["schema_version"] = 2
    elif problem == "date":
        data.pop("reviewed_on")
    elif problem == "markdown":
        data["teams"]["<code>"] = data["teams"].pop("openai-team")
    with pytest.raises(ValidationError):
        generator.Catalog.model_validate(data)


def test_duplicate_yaml_keys_cannot_shadow_a_provider(tmp_path: Path) -> None:
    path = tmp_path / "catalog.yml"
    path.write_text("models:\n  x:\n    model: old\n    model: new\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unique"):
        generator.load_catalog(path)


def test_drift_check_never_mutates_and_write_is_explicit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "page.md"
    monkeypatch.setattr(generator, "_DOCS", path)
    assert generator.main(["--check"]) == 1
    assert not path.exists()
    assert generator.main(["--write"]) == 0
    assert generator.main(["--check"]) == 0
    path.write_text("manual edit", encoding="utf-8")
    assert generator.main(["--check"]) == 1
    assert path.read_text(encoding="utf-8") == "manual edit"
    with pytest.raises(SystemExit) as exc:
        generator.main(["--config", "unknown"])
    assert exc.value.code == 2
