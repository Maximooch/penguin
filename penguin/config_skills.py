"""Typed skill discovery settings with explicit operator-controlled trust."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

__all__ = ["SkillScanPaths", "SkillsConfig", "valid_project_scan_path"]


class _Settings(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True
    )


def _local_path(value: object) -> bool:
    """Reject remote, device, traversal and environment-dependent path syntax."""
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        return False
    windows = PureWindowsPath(value)
    return not (
        any(ord(char) < 32 for char in value)
        or "$" in value
        or "%" in value
        or value.startswith(("\\", "//"))
        or ":" in value[len(windows.drive) :]
        or bool(windows.drive and not windows.is_absolute())
        or ".." in windows.parts
        or any(part.endswith((" ", ".")) for part in windows.parts)
        or (value.startswith("~") and not value.startswith(("~/", "~\\")))
    )


def valid_project_scan_path(value: object) -> bool:
    """Accept only static paths relative to the active project on every platform."""
    return bool(
        isinstance(value, str)
        and _local_path(value)
        and not value.startswith("~")
        and not PurePosixPath(value).anchor
        and not PureWindowsPath(value).anchor
    )


class SkillScanPaths(_Settings):
    """Discovery order is user, bundled, approved packages, trusted project."""

    user: tuple[str, ...] = (
        "~/.penguin/skills",
        "~/.agents/skills",
        "~/.claude/skills",
    )
    bundled: tuple[str, ...] = ("bundled_skills",)
    project: tuple[str, ...] = (".penguin/skills", ".agents/skills")

    @field_validator("user", "bundled", "project", mode="before")
    @classmethod
    def _validate_paths(cls, value: Any, info: ValidationInfo) -> tuple[str, ...]:
        def check(item: object) -> bool:
            if not isinstance(item, str) or not _local_path(item):
                return False
            if info.field_name != "project":
                return True
            # Operators may provide a precomputed absolute path inside the active
            # checkout. Automatic project settings accept relative paths only.
            return valid_project_scan_path(item) or Path(item).is_absolute()

        if (
            not isinstance(value, (list, tuple))
            or len(value) > 64
            or not all(check(item) for item in value)
        ):
            raise ValueError("Use a list of local skill paths without traversal")
        return tuple(value)


class SkillsConfig(_Settings):
    """Limits and static package declarations never grant tool permissions."""

    enabled: bool = True
    trust_project_skills: bool = False
    include_bundled: bool = True
    packages: tuple[str, ...] = ()
    scan_paths: SkillScanPaths = Field(default_factory=SkillScanPaths)
    max_scan_depth: int = Field(default=6, ge=0, le=32)
    max_skill_dirs: int = Field(default=2000, ge=1, le=10000)

    @field_validator("packages", mode="before")
    @classmethod
    def _validate_packages(cls, value: Any) -> tuple[str, ...]:
        if (
            not isinstance(value, (list, tuple))
            or len(value) > 64
            or not all(
                isinstance(name, str)
                and re.fullmatch(r"[A-Za-z0-9](?:[._-]?[A-Za-z0-9]){0,127}", name)
                for name in value
            )
        ):
            raise ValueError("Use a list of installed distribution names")
        return tuple(dict.fromkeys(value))

    @classmethod
    def from_config(cls, config: Any) -> SkillsConfig:
        """Validate raw YAML or read the typed section from a runtime config."""
        if isinstance(config, cls):
            return config
        raw = (
            config.get("skills", {})
            if isinstance(config, Mapping)
            else getattr(config, "skills", {})
        )
        if raw is False or raw is None:
            return cls(enabled=False)
        return cls.model_validate(raw)
