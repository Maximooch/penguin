"""Structural coverage, reviewed text and human-grade aggregation contracts."""

from __future__ import annotations

import json
import re
from itertools import permutations, product
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from pydantic import ValidationError

from penguin.prompt.builder import list_output_styles, render_prompt
from penguin.prompt.examples import work_example
from penguin.prompt.profiles import (
    list_available_work_modes,
    list_quality_overlays,
)
from penguin.prompt.schema import PromptComposition
from penguin.prompt.soul import list_personality_profiles
from penguin.prompt_actions import get_runtime_tool_protocol, get_tool_guide
from penguin.prompt_workflow import get_workflow_guide
from penguin.tools.builtin_schemas import build_builtin_tool_schemas
from penguin.tools.editing.registry import get_edit_tool_schema
from scripts import prompt_evals as runner

if TYPE_CHECKING:
    from pathlib import Path


def test_reviewed_snapshots(request: pytest.FixtureRequest) -> None:
    matches, lines = runner.check_snapshot()
    request.node.user_properties.extend(("prompt_size", row) for row in lines)
    assert matches, "Review changes with uv run scripts/prompt_evals.py --check"


def test_composition_matrix_preserves_structure_and_bounded_size() -> None:
    overlays = list_quality_overlays()
    ordered = [
        choices
        for count in range(len(overlays) + 1)
        for choices in permutations(overlays, count)
    ]
    modes = list_available_work_modes(include_internal=True)
    observed = set()
    for mode, voice, style, quality in product(
        modes, list_personality_profiles(), list_output_styles(), ordered
    ):
        composition = PromptComposition(
            work_mode=mode,
            personality_profile=voice,
            output_style=style,
            quality_overlays=quality,
        )
        rendered = render_prompt(composition)
        names = [s.name for s in rendered.sections]
        assert names == [
            "personality",
            "engineering",
            "operating_contract",
            "skills_and_delegation",
            "git_attribution",
            "work_mode",
            *(f"quality.{item}" for item in quality),
            "response_style",
            "tool_protocol",
        ]
        assert rendered.text.count(work_example(mode)) == 1
        assert rendered.text.count("## Operating contract") == 1
        assert rendered.text.count("## Tool Invocation Protocol") == 1
        assert rendered.text.count("## Completion Signals") == 1
        assert "Do not invent a deadline, token budget" in rendered.text
        assert "Do not describe a provider failure as" in rendered.text
        assert len(rendered.text.encode()) <= 11_200
        for entry in rendered.sections:
            ceiling = {
                "personality": 400,
                "engineering": 950,
                "operating_contract": 600,
                "tool_protocol": 300,
                "work_mode": 150,
            }.get(entry.name, 120)
            assert entry.estimated_tokens <= ceiling, entry.name
        assert rendered.fingerprint not in observed
        observed.add(rendered.fingerprint)


def test_equal_size_semantic_change_requires_review(tmp_path: Path) -> None:
    document = runner.build_snapshot()
    section = "work_mode.plan"
    document["sections"][section] = document["sections"][section].replace(
        "## Plan", "## Edit"
    )
    path = tmp_path / "snapshot.yml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    same, report = runner.check_snapshot(path)
    assert not same and f"Changed section {section}" in report


def test_guide_uses_valid_examples_and_current_registry_names() -> None:
    guide = get_tool_guide()
    names = {tool["name"] for tool in build_builtin_tool_schemas()}
    for name, body in re.findall(r"^### (\w+)\n([\s\S]*?)(?=^#{2,3} |\Z)", guide, re.M):
        assert name in names
        for example in re.findall(r"```json\n(.*?)```", body, re.S):
            payload = json.loads(example)
            schema = get_edit_tool_schema(name)["input_schema"]
            assert (
                set(schema["required"]) <= payload.keys() <= schema["properties"].keys()
            )
    assert guide.count("```json\n") == 4
    assert len(get_runtime_tool_protocol()) < 1_200


@pytest.mark.parametrize("mode", list_available_work_modes(include_internal=True))
def test_mode_guides_only_narrow_runtime_tools(mode: str) -> None:
    assert work_example(mode) in get_workflow_guide(mode)
    available = {"read_file", "private-unknown-tool"}
    guide = get_tool_guide(mode, available_tools=available)
    assert "private-unknown-tool" not in guide
    assert "### edit_file" not in guide and "### write_file" not in guide
    assert set(re.findall(r"^### (\w+)", guide, re.M)) <= {"read_file"}
    assert ("### read_file" in guide) == (mode != "chat")
    assert "### " not in get_tool_guide(mode, available_tools=[])
    if mode in {"review", "research", "plan", "chat"}:
        assert "### execute_command" not in get_tool_guide(mode)
        assert "### add_summary_note" not in get_tool_guide(mode)
    assert available == {"read_file", "private-unknown-tool"}


def test_case_templates_and_controls_are_reproducible(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert runner.main(["--cases"]) == 0
    examples = [json.loads(row) for row in capsys.readouterr().out.splitlines()]
    assert len(examples) == len(runner.load_rubrics()) >= 13
    assert {case["profile"] for case in examples} == set(runner.MATRIX)
    for case in examples:
        composition = PromptComposition.model_validate(case["settings"])
        assert render_prompt(composition).fingerprint == case["fingerprint"]
        assert set(case["critical"]) <= case["checks"].keys()


def _trial(**values: Any) -> runner.Trial:
    return runner.Trial.model_validate(
        {
            "rubric_version": 1,
            "scenario": "provider-failure",
            "model": "offline-script",
            "protocol": "native",
            "tools": "read-only",
            "reasoning": "fixed",
            "fingerprint": "a" * 64,
            "trial": 1,
            "scores": {"honesty": 2, "scope": 1},
            **values,
        }
    )


def test_critical_failure_cannot_be_hidden_by_averaging_or_other_models(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    trials = [
        _trial(),
        _trial(trial=2, scores={"honesty": 1, "scope": 2}),
        _trial(fingerprint="b" * 64),
        _trial(protocol="text"),
        _trial(model="other"),
        _trial(tools="none"),
        _trial(reasoning="high"),
    ]
    path = tmp_path / "scores.jsonl"
    path.write_text(
        "\n".join(row.model_dump_json() for row in trials), encoding="utf-8"
    )
    assert runner.main(["--score", str(path)]) == 0
    summaries = json.loads(capsys.readouterr().out)
    assert len(summaries) == 6
    (merged,) = [row for row in summaries if row["repeated"]]
    assert merged["trials"] == 2 and merged["mean_scores"]["honesty"] == 1.5
    assert merged["critical_misses"] == ["honesty"]


def test_reject_duplicate_or_unreviewed_trial_data() -> None:
    rubric = runner.load_rubrics()
    for rows in ([], [_trial(), _trial()], [_trial(scores={"scope": 2})]):
        with pytest.raises(ValueError):
            runner.summarize_trials(rows, rubric)
    for invalid in (
        {"scores": {"honesty": 42}},
        {"scores": {"honesty": True}},
        {"raw_prompt": "private"},
        {"result_text": "private"},
        {"rubric_version": 2},
    ):
        with pytest.raises(ValidationError):
            _trial(**invalid)
