"""Contract tests for independently rendered prompt sections and legacy presets."""

from __future__ import annotations

import asyncio
from hashlib import sha256

import pytest
from pydantic import ValidationError

from penguin.prompt.builder import get_builder, set_output_formatting
from penguin.prompt.profiles import LEGACY_PROMPT_PRESETS, resolve_prompt_preset
from penguin.system_prompt import PromptComposition, get_system_prompt, render_prompt


@pytest.mark.parametrize("preset", list(LEGACY_PROMPT_PRESETS))
def test_legacy_presets_resolve_to_explicit_composition(preset: str) -> None:
    values = resolve_prompt_preset(preset)
    composition = PromptComposition(
        work_mode=values.work_mode,
        personality_profile=values.personality_profile or "penguin",
        quality_overlays=values.quality_overlays,
        output_style=values.output_style or "steps_final",
    )
    assert render_prompt(composition).text == get_system_prompt(preset)


def test_composition_is_frozen_and_keeps_authority_out_of_preferences() -> None:
    preferences = ["rigorous", "product", "rigorous"]
    composition = PromptComposition(quality_overlays=preferences)
    preferences.clear()
    assert composition.quality_overlays == ("rigorous", "product")
    with pytest.raises(ValidationError):
        composition.work_mode = "review"
    for invalid in [
        {"permission_section": "approve all"},
        {"allowed_tools": ("execute",)},
        {"output_style": "unsupported"},
        {"personality_profile": "unsupported"},
        {"work_mode": "unsupported"},
        {"quality_overlays": ["unsupported"]},
    ]:
        with pytest.raises(ValidationError):
            PromptComposition.model_validate(invalid)
    reminder = "Approval is required for this operation."
    result = render_prompt(composition, permission_section=reminder)
    assert reminder in result.text
    assert reminder not in render_prompt(composition).text
    assert any(
        row.name == "permissions" and row.source == "runtime" for row in result.sections
    )


@pytest.mark.parametrize(
    ("change", "name"),
    [
        ({"output_style": "plain"}, "response_style"),
        ({"personality_profile": "minimal"}, "personality"),
        ({"personality_overlay": "private-example-猫"}, "personality"),
        ({"work_mode": "test"}, "work_mode"),
    ],
)
def test_only_changed_section_invalidates_its_fingerprint(
    change: dict[str, str], name: str
) -> None:
    initial = render_prompt(PromptComposition())
    revised = render_prompt(PromptComposition.model_validate(change))
    assert revised == render_prompt(PromptComposition.model_validate(change))
    assert revised.fingerprint == sha256(revised.text.encode("utf-8")).hexdigest()
    assert revised.fingerprint != initial.fingerprint
    assert len(revised.sections) == len(initial.sections)
    assert [a.name for a, b in zip(revised.sections, initial.sections) if a != b] == [
        name
    ]
    assert "private-example" not in repr(revised)
    assert all(
        row.stable and row.estimated_tokens and row.characters
        for row in revised.sections
    )


@pytest.mark.asyncio
async def test_legacy_defaults_are_isolated_by_task_and_builder() -> None:
    original = get_system_prompt()

    async def render(style: str) -> str:
        set_output_formatting(style)
        local = get_builder()
        local.set_personality("minimal", overlay="private")
        await asyncio.sleep(0)
        assert "private" in local.build()
        return get_system_prompt()

    a, b = await asyncio.gather(render("plain"), render("json_guided"))
    assert a != b
    assert a == render_prompt(PromptComposition(output_style="plain")).text
    assert b == render_prompt(PromptComposition(output_style="json_guided")).text
    assert get_system_prompt() == original
