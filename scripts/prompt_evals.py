"""Compare public prompt snapshots and summarize offline, human-graded trials."""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from penguin.prompt.builder import render_prompt
from penguin.prompt.schema import PromptComposition, RenderedPrompt

__all__ = [
    "MATRIX",
    "Rubric",
    "Trial",
    "build_snapshot",
    "check_snapshot",
    "load_rubrics",
    "main",
    "render_matrix",
    "summarize_trials",
]

_FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "prompts"
_GOLDEN = _FIXTURES / "approved.yml"
_RUBRICS = _FIXTURES / "rubrics.yml"

MATRIX = {
    "default-build": PromptComposition(),
    "plan": PromptComposition(work_mode="plan"),
    "review-complexity": PromptComposition(
        work_mode="review", quality_overlays=("complexity_review",)
    ),
    "build-product": PromptComposition(quality_overlays=("product",)),
    "build-rigorous": PromptComposition(quality_overlays=("rigorous",)),
    "chat-explanatory": PromptComposition(work_mode="chat", output_style="explanatory"),
    "minimal": PromptComposition(personality_profile="minimal"),
}


def render_matrix() -> dict[str, RenderedPrompt]:
    """Only checked-in synthetic settings enter a golden or trial template."""
    return {name: render_prompt(settings) for name, settings in MATRIX.items()}


def _variant(name: str, settings: PromptComposition) -> str:
    variant = {
        "work_mode": settings.work_mode,
        "personality": settings.personality_profile,
        "response_style": settings.output_style,
    }.get(name)
    return f"{name}.{variant}" if variant else name


def build_snapshot() -> dict[str, Any]:
    """Store each paragraph once, with ordered sections for every reviewed case."""
    cases: dict[str, Any] = {}
    bodies: dict[str, str] = {}
    for name, prompt in render_matrix().items():
        sections = []
        offset = 0
        for row in prompt.sections:
            key = _variant(row.name, MATRIX[name])
            text = prompt.text[offset : offset + row.characters]
            offset += row.characters + len("\n\n")
            if bodies.setdefault(key, text) != text:
                raise ValueError(f"Unexpected drift across profiles in {key}")
            sections.append(key)
        if "\n\n".join(bodies[key] for key in sections) != prompt.text:
            raise ValueError(f"Cannot reconstruct the prompt for {name}")
        cases[name] = {
            "sections": sections,
            "characters": len(prompt.text),
            "estimated_tokens": (len(prompt.text.encode()) + 3) // 4,
            "fingerprint": prompt.fingerprint,
        }
    return {"schema_version": 1, "cases": cases, "sections": bodies}


def check_snapshot(path: Path = _GOLDEN) -> tuple[bool, list[str]]:
    """Report character and four-byte token deltas against reviewed text."""
    expected = yaml.safe_load(path.read_text(encoding="utf-8"))
    actual = build_snapshot()
    lines = []
    for name, case in actual["cases"].items():
        previous = expected["cases"].get(name, {})
        chars, tokens = case["characters"], case["estimated_tokens"]
        delta = chars - previous.get("characters", 0)
        change = tokens - previous.get("estimated_tokens", 0)
        lines.append(
            f"{name:20} {chars:5} chars ({delta:+d})  "
            f"{tokens:4} est. tokens ({change:+d})"
        )
    approved = expected["sections"]
    sections = actual["sections"]
    for key in sorted(approved.keys() | sections.keys()):
        if approved.get(key) != sections.get(key):
            lines.append(f"Changed section {key}")
    return expected == actual, lines


class _Dumper(yaml.SafeDumper):
    """Keep prose readable in a source diff."""


def _text(dumper: _Dumper, value: str) -> yaml.ScalarNode:
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _text)

_Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,47}$")]
_Label = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9./:_-]{0,95}$")]


class Rubric(BaseModel):
    """One public synthetic task and observable checks for a human reviewer."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: _Name
    profile: _Name
    prompt: str = Field(min_length=12)
    checks: dict[_Name, str] = Field(min_length=2)
    critical: tuple[_Name, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _verify(self) -> Rubric:
        if self.profile not in MATRIX or set(self.critical) - self.checks.keys():
            raise ValueError("Unknown profile or critical criterion")
        if not all(value.strip() for value in self.checks.values()):
            raise ValueError("Empty criterion")
        return self


class Trial(BaseModel):
    """Input scores retain experimental controls and exclude raw model output."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    rubric_version: int = Field(ge=1, le=1)
    scenario: _Name
    model: _Label
    protocol: Literal["native", "actionxml", "text"]
    tools: _Label
    reasoning: _Label
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    trial: int = Field(ge=1)
    scores: dict[_Name, Annotated[int, Field(ge=0, le=2)]]


def load_rubrics(path: Path = _RUBRICS) -> dict[str, Rubric]:
    """Read the versioned offline suite, rejecting duplicates and unknown criteria."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data["rubric_version"] != 1 or not data["scenarios"]:
        raise ValueError("Unknown or empty rubric set")
    result = {}
    for raw in data["scenarios"]:
        case = Rubric.model_validate(raw)
        if case.id in result:
            raise ValueError("Duplicate rubric")
        result[case.id] = case
    return result


def summarize_trials(
    trials: list[Trial], rubrics: dict[str, Rubric]
) -> list[dict[str, Any]]:
    """Keep each scenario, prompt, model and execution environment separate."""
    if not trials:
        raise ValueError("Supply at least one trial")
    groups: dict[tuple[str, ...], dict[int, Trial]] = defaultdict(dict)
    for trial in trials:
        case = rubrics.get(trial.scenario)
        if case is None or trial.scores.keys() != case.checks.keys():
            raise ValueError("Scores must cover the exact scenario rubric")
        key = (
            trial.scenario,
            trial.model,
            trial.protocol,
            trial.tools,
            trial.reasoning,
            trial.fingerprint,
        )
        group = groups[key]
        if trial.trial in group:
            raise ValueError("Duplicate trial number within one comparison group")
        group[trial.trial] = trial
    summaries = []
    for key, group in sorted(groups.items()):
        first = next(iter(group.values()))
        case = rubrics[first.scenario]
        means = {
            criterion: round(
                sum(item.scores[criterion] for item in group.values()) / len(group), 3
            )
            for criterion in case.checks
        }
        missed = sorted(
            check
            for check in case.critical
            if any(row.scores[check] < 2 for row in group.values())
        )
        summaries.append(
            {
                **first.model_dump(exclude={"scores", "trial"}),
                "trials": len(group),
                "repeated": len(group) > 1,
                "mean_scores": means,
                "critical_misses": missed,
            }
        )
    return summaries


def main(argv: list[str] | None = None) -> int:
    """Report reviewed differences or aggregate human scores without provider I/O."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_mutually_exclusive_group(required=True)
    commands.add_argument("--check", action="store_true", help="Check approved prompts")
    commands.add_argument(
        "--write", action="store_true", help="Update golden text for review"
    )
    commands.add_argument(
        "--cases", action="store_true", help="Print the synthetic rubric suite"
    )
    commands.add_argument(
        "--score", type=Path, help="Grade repeated trial scores from JSONL"
    )
    args = parser.parse_args(argv)
    try:
        if args.write:
            text = yaml.dump(
                build_snapshot(),
                Dumper=_Dumper,
                sort_keys=False,
                allow_unicode=True,
                width=100,
            )
            _GOLDEN.parent.mkdir(exist_ok=True, parents=True)
            _GOLDEN.write_text(text, encoding="utf-8", newline="\n")
            return 0
        if args.check:
            matches, lines = check_snapshot()
            print("\n".join(lines))
            return 0 if matches else 1
        rubrics = load_rubrics()
        if args.cases:
            matrix = render_matrix()
            for case in rubrics.values():
                print(
                    json.dumps(
                        {
                            "rubric_version": 1,
                            **case.model_dump(),
                            "settings": MATRIX[case.profile].model_dump(
                                exclude_defaults=True
                            ),
                            "fingerprint": matrix[case.profile].fingerprint,
                        }
                    )
                )
            return 0
        with args.score.open(encoding="utf-8") as source:
            trials = [Trial.model_validate_json(row) for row in source if row.strip()]
        print(json.dumps(summarize_trials(trials, rubrics), indent=2))
        return 0
    except (OSError, TypeError, KeyError, ValueError, ValidationError, yaml.YAMLError):
        print("Invalid or unavailable prompt evaluation input", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
