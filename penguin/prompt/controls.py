"""Typed, content-free controls shared by Penguin's session clients."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    WithJsonSchema,
    field_validator,
    model_serializer,
    model_validator,
)

from .builder import list_output_styles
from .profiles import (
    CapabilityProfile,
    QualityOverlay,
    WorkMode,
    get_quality_overlay,
    get_work_mode_profile,
    list_available_work_modes,
    list_quality_overlays,
)
from .schema import PromptComposition, PromptSection, ResponseStyle
from .soul import list_personality_profiles

__all__ = [
    "CapabilityStatus",
    "PromptConflict",
    "PromptDimensions",
    "PromptMissing",
    "PromptOptions",
    "PromptSelection",
    "PromptSettings",
    "PromptUnavailable",
    "PromptUpdate",
    "prompt_options",
]

Revision = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Profile = Literal["penguin", "minimal"]
_PublicWorkMode = Annotated[
    WorkMode, WithJsonSchema({"type": "string", "enum": list_available_work_modes()})
]


class PromptConflict(RuntimeError):
    """The session's prompt has changed since the caller read it."""


class PromptMissing(LookupError):
    """The selected session is absent from the requested agent's store."""


class PromptUnavailable(RuntimeError):
    """The session's prompt could not be read or committed safely."""


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class _WorkOption(_Contract):
    name: _PublicWorkMode
    description: str
    recommended_capability: CapabilityProfile


class _QualityOption(_Contract):
    name: QualityOverlay
    description: str


class PromptOptions(_Contract):
    """Advertise supported choices without rendering or exposing prompt text."""

    work_modes: tuple[_WorkOption, ...]
    quality_overlays: tuple[_QualityOption, ...]
    response_styles: tuple[ResponseStyle, ...]
    personality_profiles: tuple[Profile, ...]


def prompt_options() -> PromptOptions:
    """Offer only public modes, using the same registry as the renderer."""
    return PromptOptions(
        work_modes=tuple(
            _WorkOption(
                name=profile.name,
                description=profile.description,
                recommended_capability=profile.capability_profile,
            )
            for profile in map(get_work_mode_profile, list_available_work_modes())
        ),
        quality_overlays=tuple(
            _QualityOption(name=name, description=get_quality_overlay(name).description)
            for name in list_quality_overlays()
        ),
        response_styles=tuple(list_output_styles()),
        personality_profiles=tuple(list_personality_profiles()),
    )


class PromptDimensions(_Contract):
    """The public settings. Runtime authority and private overlays stay separate."""

    work_mode: WorkMode
    quality_overlays: tuple[QualityOverlay, ...]
    response_style: ResponseStyle
    personality_profile: Profile

    @classmethod
    def from_composition(cls, composition: PromptComposition) -> PromptDimensions:
        """Deliberately exclude system content and installation-owned fields."""
        return cls(
            work_mode=composition.work_mode,
            quality_overlays=composition.quality_overlays,
            response_style=composition.output_style,
            personality_profile=composition.personality_profile,
        )

    def apply(self, base: PromptComposition) -> PromptComposition:
        """Keep the installation's private overlay and deployment policy."""
        return PromptComposition.model_validate(
            {
                **base.model_dump(),
                "work_mode": self.work_mode.value,
                "quality_overlays": tuple(item.value for item in self.quality_overlays),
                "output_style": self.response_style,
                "personality_profile": self.personality_profile,
            }
        )


class PromptSelection(_Contract):
    """Modify independent dimensions. An empty overlay list clears the selection."""

    work_mode: _PublicWorkMode | None = None
    quality_overlays: tuple[QualityOverlay, ...] | None = Field(
        default=None, max_length=len(QualityOverlay)
    )
    response_style: ResponseStyle | None = None
    personality_profile: Profile | None = None

    @field_validator("work_mode")
    @classmethod
    def _public_mode(cls, mode: WorkMode | None) -> WorkMode | None:
        if mode is not None and not get_work_mode_profile(mode).user_visible:
            raise ValueError("Select a public work mode")
        return mode

    @field_validator("quality_overlays")
    @classmethod
    def _distinct(
        cls, items: tuple[QualityOverlay, ...] | None
    ) -> tuple[QualityOverlay, ...] | None:
        if items is not None and len(set(items)) != len(items):
            raise ValueError("Choose each quality overlay at most once")
        return items

    @model_validator(mode="after")
    def _provided(self) -> PromptSelection:
        if not self.model_fields_set or any(
            getattr(self, name) is None for name in self.model_fields_set
        ):
            raise ValueError("Supply one or more dimensions without null values")
        return self

    @model_serializer(mode="wrap")
    def _selection(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Represent omitted fields as absent in Python and HTTP payloads alike."""
        return {
            name: value
            for name, value in handler(self).items()
            if name in self.model_fields_set
        }

    def merge(self, current: PromptComposition) -> PromptComposition:
        """Patch only named fields, preserving all other preferences."""
        active = PromptDimensions.from_composition(current)
        selected = PromptDimensions.model_validate(
            {**active.model_dump(), **self.model_dump(exclude_unset=True)}
        )
        return selected.apply(current)


class PromptUpdate(_Contract):
    """Require an explicit revision on every public mutation."""

    expected_revision: Revision
    changes: PromptSelection


class CapabilityStatus(_Contract):
    """Describe observed limitations without granting or testing any permission."""

    recommended: CapabilityProfile
    available: Literal["full", "read_only", "no_tools", "unknown"]
    mismatch: bool | None


class PromptSettings(_Contract):
    """A session projection safe to return without exposing raw instructions."""

    session_id: str
    agent_id: str
    revision: Revision
    dimensions: PromptDimensions
    capabilities: CapabilityStatus
    fingerprint: Revision
    sections: tuple[PromptSection, ...]
    custom: bool
