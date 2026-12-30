"""Validated ITUV limits shared by Blueprint import and workflow workers."""

from __future__ import annotations

from typing import Any

from .exceptions import ValidationError

__all__ = [
    "PHASE_LIMITS_KEY",
    "default_phase_limits",
    "phase_limit",
    "validate_phase_limits",
]

PHASE_LIMITS_KEY = "blueprint_phase_timebox_sec"


def default_phase_limits() -> dict[str, int]:
    """Return a fresh copy of the default operator limits, in seconds."""
    return {"implement": 600, "test": 300, "use": 180, "verify": 120}


def validate_phase_limits(value: object) -> dict[str, int]:
    """Reject misspellings, booleans and other invalid timeboxes before import."""
    if not isinstance(value, dict):
        raise ValidationError("Expected an ITUV phase-to-seconds mapping")
    allowed = default_phase_limits()
    for name, seconds in value.items():
        if name not in allowed:
            raise ValidationError("Expected one of implement, test, use or verify")
        if type(seconds) is not int or not 1 <= seconds <= 2**31 - 1:
            raise ValidationError(f"{name} requires positive whole seconds")
    return dict(value)


def phase_limit(
    metadata: dict[str, Any], phase: str, operator_seconds: int | None = None
) -> int | None:
    """Apply an author-specified cap without raising the worker's own ceiling."""
    limits = validate_phase_limits(metadata.get(PHASE_LIMITS_KEY, {}))
    authored = limits.get(phase)
    if operator_seconds is None:
        return authored
    validate_phase_limits({phase: operator_seconds})
    return min(authored, operator_seconds) if authored is not None else operator_seconds
