"""Validate the optional model examples and render documentation or public JSON."""

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = ["Catalog", "Model", "Team", "load_catalog", "main", "render_docs"]

_ROOT = Path(__file__).resolve().parents[1]
_SOURCE = _ROOT / "recommended-models.yml"
_DOCS = _ROOT / "docs" / "docs" / "recommended-models.md"
_Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,47}$")]
_PERSONAS = {
    "researcher": "Find relevant evidence and report the file paths.",
    "reviewer": "Review the proposed change and report concrete issues.",
}


class _Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Model(_Settings):
    """A provider-qualified selection and an operator-chosen reply budget."""

    provider: Literal["anthropic", "openai", "openrouter"]
    client_preference: Literal["native", "openrouter"]
    model: str = Field(max_length=100)
    purpose: Literal["development", "focused"]
    max_output_tokens: int = Field(ge=1, le=65_536)
    source: str

    @model_validator(mode="after")
    def validate_route(self) -> "Model":
        """Only allow model IDs and matching documentation links in the export."""
        if self.provider == "openrouter":
            pattern = r"[a-z0-9-]+/[a-z0-9][a-z0-9.-]*"
            expected = f"https://openrouter.ai/{self.model}"
        elif self.provider == "openai":
            pattern = r"gpt-[a-z0-9][a-z0-9.-]*"
            expected = f"https://developers.openai.com/api/docs/models/{self.model}"
        else:
            pattern = r"claude-[a-z0-9][a-z0-9-]*"
            slug = self.model.removeprefix("claude-")
            expected = f"https://platform.claude.com/docs/en/models/{slug}/overview"
        if not re.fullmatch(pattern, self.model) or ".." in self.model:
            raise ValueError("Model ID does not match the selected route")
        if self.source != expected:
            raise ValueError("Use the provider model page for this exact ID")
        if (self.provider == "openrouter") != (self.client_preference == "openrouter"):
            raise ValueError("The model ID and client must use the same route")
        return self

    def settings(self) -> dict[str, str | int]:
        """Return just the settings Penguin accepts in a model override."""
        return {
            "provider": self.provider,
            "client_preference": self.client_preference,
            "max_output_tokens": self.max_output_tokens,
        }


class Team(_Settings):
    """Two read-only personas available to a coordinator by explicit request."""

    main: _Name
    researcher: _Name
    reviewer: _Name


class Catalog(_Settings):
    """The reviewed versioned catalog, independent of local configuration."""

    schema_version: int = Field(ge=1, le=1)
    reviewed_on: date
    models: dict[_Name, Model] = Field(min_length=1)
    teams: dict[_Name, Team] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_references(self) -> "Catalog":
        """Reject ambiguous aliases, dangling references and cross-route teams."""
        identities = {(entry.provider, entry.model) for entry in self.models.values()}
        if (
            len(identities) != len(self.models)
            or self.models.keys() & self.teams.keys()
        ):
            raise ValueError("Duplicate model or profile")
        for team in self.teams.values():
            names = set(team.model_dump().values())
            if names - self.models.keys():
                raise ValueError("Team references an unknown model")
            if len({self.models[name].provider for name in names}) != 1:
                raise ValueError("Each team must select one billing provider")
        return self

    def configuration(self, profile: str) -> dict[str, Any]:
        """Build an opt-in config fragment, without keys, paths or auto-activation."""
        team = self.teams.get(profile)
        selected = self.models[team.main if team else profile]
        config: dict[str, Any] = {
            "model": {"default": selected.model, **selected.settings()}
        }
        if team:
            models = [self.models[name] for name in team.model_dump().values()]
            config["model_configs"] = {
                entry.model: entry.settings() for entry in models
            }
            config["agents"] = {
                name: {
                    "description": description,
                    "model": {"id": self.models[getattr(team, name)].model},
                    "default_tools": ["read_file", "grep_search"],
                    "permissions": {"mode": "read_only"},
                }
                for name, description in _PERSONAS.items()
            }
        return config

    def public_json(self) -> str:
        """Export the validated versioned source without runtime state."""
        data = self.model_dump(mode="json")
        return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


class _UniqueKeys(yaml.SafeLoader):
    """Reject overwritten YAML keys at every nesting level."""

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[str, Any]:
        names = set()
        for key, _ in node.value:
            if not isinstance(key, yaml.ScalarNode) or key.value in names:
                raise ValueError("Expected unique scalar keys in the model catalog")
            names.add(key.value)
        return super().construct_mapping(node, deep=deep)


def load_catalog(path: Path = _SOURCE) -> Catalog:
    """Read the checked-in source without importing Penguin or any provider SDK."""
    data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeys)
    return Catalog.model_validate(data)


def _yaml(catalog: Catalog, name: str) -> str:
    return yaml.safe_dump(catalog.configuration(name), sort_keys=False, width=88)


def render_docs(catalog: Catalog) -> str:
    """Build a deterministic page with ready-to-copy single and team examples."""
    lines = [
        "# Recommended models",
        "",
        "This page is generated from `recommended-models.yml`. Choose a route",
        "your account can access. These examples are optional.",
        "Penguin reads your own settings at startup. It never loads this catalog",
        "automatically or creates the agents shown below.",
        "",
        f"The provider pages were checked on {catalog.reviewed_on} UTC. They document",
        "model IDs. Access, retention, prices and availability depend on your account",
        "and may change. The suggested roles and reply limits are Penguin examples.",
        "They have been checked offline for configuration compatibility. Live quality",
        "and cost have not been benchmarked.",
        "",
        "## Choose a route",
        "",
        "| Profile | Model ID and source | Billing provider | Use | Reply cap |",
        "| --- | --- | --- | --- | ---: |",
    ]
    for name, entry in catalog.models.items():
        use = "Code changes" if entry.purpose == "development" else "Focused research"
        lines.append(
            f"| `{name}` | [`{entry.model}`]({entry.source}) | "
            f"{entry.provider} | {use} | {entry.max_output_tokens:,} |"
        )
    lines.extend(
        [
            "",
            "Native OpenAI and Anthropic routes use provider-local IDs. OpenRouter",
            "uses namespaced IDs and routes the input to upstream providers. Review",
            "each model in a team before sending project data.",
            "",
            "Set credentials in [setup](./getting_started.md). For API keys,",
            "choose `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `OPENROUTER_API_KEY`",
            "for the selected provider. Keep secrets outside the catalog and examples.",
            "",
            "## Single model",
            "",
            "Merge one fragment into your [user configuration](./configuration.md).",
            "Check for environment overrides and a matching `model_configs` entry",
            "if Penguin selects a different route or reply cap.",
        ]
    )
    for name in catalog.models:
        lines.extend(
            ["", f"### {name}", "", "```yaml", _yaml(catalog, name).rstrip(), "```"]
        )
    lines.extend(
        [
            "",
            "## Multi-agent teams",
            "",
            "Each team configures the main model and two read-only personas.",
            "The persona's `model.id` points to a complete entry in `model_configs`.",
            "This keeps the provider and reply budget explicit. Reply limits apply",
            "to individual generations. They do not cap the total cost of a task.",
            "Merge only one team and review any existing personas with the same names.",
        ]
    )
    for name in catalog.teams:
        lines.extend(
            ["", f"### {name}", "", "```yaml", _yaml(catalog, name).rstrip(), "```"]
        )
    lines.extend(
        [
            "",
            "## Subagents",
            "",
            "After loading a team, use the named personas when creating children.",
            "In a running integration with a configured `core`, the following creates",
            "two children with separate sessions and context windows.",
            "",
            "```python",
            'for name in ("researcher", "reviewer"):',
            "    core.create_sub_agent(",
            "        name,",
            '        parent_agent_id="default",',
            "        persona=name,",
            "        share_session=False,",
            "        share_context_window=False,",
            '        context_policy="task",',
            "    )",
            "```",
            "",
            "Creation does not submit a model request. Give each child its own task",
            "and the specific files or evidence it needs. The parent must permit the",
            "requested operations. See [subagents](./advanced/sub_agents.md).",
            "",
            "## Maintaining the catalog",
            "",
            "Edit `recommended-models.yml` at the repository root. Verify the IDs",
            "against the linked provider pages and update `reviewed_on`. From the same",
            "directory, use the offline generator to print a fragment, export the",
            "versioned public JSON, regenerate this page or check for drift.",
            "",
            "```bash",
            "uv run scripts/recommended_models.py --config "
            + next(iter(catalog.teams)),
            "uv run scripts/recommended_models.py --json",
            "uv run scripts/recommended_models.py --write",
            "uv run scripts/recommended_models.py --check",
            "```",
        ]
    )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Validate inputs before printing examples or updating the generated page."""
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check", action="store_true", help="Fail if the page is stale")
    modes.add_argument("--write", action="store_true", help="Regenerate the page")
    modes.add_argument("--json", action="store_true", help="Print the public catalog")
    modes.add_argument("--config", metavar="PROFILE", help="Print one YAML fragment")
    args = parser.parse_args(argv)
    catalog = load_catalog()
    if args.json:
        sys.stdout.write(catalog.public_json())
    elif args.config is not None:
        if args.config not in catalog.models and args.config not in catalog.teams:
            parser.error(
                "Unknown profile. Choose a model or team in recommended-models.yml"
            )
        sys.stdout.write(_yaml(catalog, args.config))
    elif args.write:
        _DOCS.write_text(render_docs(catalog), encoding="utf-8", newline="\n")
    elif not _DOCS.is_file() or _DOCS.read_text(encoding="utf-8") != render_docs(
        catalog
    ):
        sys.stderr.write("Run uv run scripts/recommended_models.py --write\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
