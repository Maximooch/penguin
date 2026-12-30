"""Validated prompt inputs and content-free rendering diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .profiles import normalize_quality_overlays, normalize_work_mode
from .soul import normalize_personality_profile

__all__ = [
    "PromptComposition",
    "PromptSection",
    "RenderedPrompt",
    "ResponseStyle",
    "describe_section",
]

ResponseStyle = Literal["steps_final", "plain", "json_guided", "explanatory"]


class PromptComposition(BaseModel):
    """Session-owned prompt preferences. Runtime authority is supplied separately."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_mode: str = "build"
    output_style: ResponseStyle = "steps_final"
    personality_profile: str = "penguin"
    personality_overlay: str = Field(default="", repr=False)
    quality_overlays: tuple[str, ...] = ()
    git_attribution_prompt: bool = Field(default=True, strict=True)

    @field_validator("work_mode")
    @classmethod
    def _work_mode(cls, value: str) -> str:
        return normalize_work_mode(value)

    @field_validator("personality_profile")
    @classmethod
    def _profile(cls, value: str) -> str:
        return normalize_personality_profile(value)

    @field_validator("personality_overlay")
    @classmethod
    def _overlay(cls, value: str) -> str:
        return value.strip()

    @field_validator("quality_overlays")
    @classmethod
    def _quality(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return normalize_quality_overlays(value)


@dataclass(frozen=True)
class PromptSection:
    """Account for one section without including its potentially private text."""

    name: str
    source: str
    characters: int
    estimated_tokens: int
    stable: bool
    content_hash: str


def describe_section(
    name: str, source: str, text: str, *, stable: bool = True
) -> PromptSection:
    """Use a cheap four-byte approximation for diagnostics, never admission."""

    raw = text.encode("utf-8")
    return PromptSection(
        name=name,
        source=source,
        characters=len(text),
        estimated_tokens=(len(raw) + 3) // 4,
        stable=stable,
        content_hash=sha256(raw).hexdigest(),
    )


@dataclass(frozen=True)
class RenderedPrompt:
    """An exact UTF-8 fingerprint and per-section diagnostics for the model input."""

    text: str = field(repr=False)
    sections: tuple[PromptSection, ...]
    fingerprint: str

    @classmethod
    def from_sections(cls, parts: list[tuple[str, str, str]]) -> RenderedPrompt:
        """Apply one whitespace policy to section hashes and the final rendering."""

        rows = [
            (name, source, body.strip()) for name, source, body in parts if body.strip()
        ]
        text = "\n\n".join(body for _, _, body in rows)
        return cls(
            text,
            tuple(describe_section(*row) for row in rows),
            sha256(text.encode("utf-8")).hexdigest(),
        )
