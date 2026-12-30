"""Parser and validation for Agent Skills `SKILL.md` files."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from penguin.skills.models import Skill
from penguin.skills.paths import read_skill_text

__all__ = [
    "SkillParseError",
    "parse_skill_file",
    "parse_skill_text",
    "split_frontmatter",
    "validate_skill_name",
]

_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class SkillParseError(ValueError):
    """Raised when a SKILL.md file is malformed or invalid."""


_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_MAX_DESCRIPTION_CHARS = 1024
_OPTIONAL_LIST_FIELDS = ("allowed-tools", "allowed_tools")


def _validate_metadata(text: str) -> None:
    """Keep YAML input and nested values safe to load, compare and serialize."""
    if len(text) > 16384:
        raise SkillParseError("Skill metadata exceeds limits or contains aliases")
    depth = 0
    for event in yaml.parse(text, Loader=_YAML_LOADER):
        if getattr(event, "anchor", None) is not None:
            raise SkillParseError("Skill metadata exceeds limits or contains aliases")
        if isinstance(event, yaml.events.CollectionStartEvent):
            depth += 1
            if depth > 24:
                raise SkillParseError("Skill metadata exceeds nesting limits")
        elif isinstance(event, yaml.events.CollectionEndEvent):
            depth -= 1


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split YAML frontmatter from markdown body."""
    if not text.startswith("---\n") and text != "---":
        raise SkillParseError("SKILL.md must start with YAML frontmatter")

    end = re.search(r"^---[ \t]*$", text[4:], flags=re.MULTILINE)
    if end is None:
        raise SkillParseError("SKILL.md frontmatter is missing a closing delimiter")

    raw_frontmatter = text[4 : 4 + end.start()]
    body_start = 4 + end.end()
    if body_start < len(text) and text[body_start] == "\n":
        body_start += 1

    try:
        _validate_metadata(raw_frontmatter)
        frontmatter = yaml.load(raw_frontmatter, Loader=_YAML_LOADER) or {}
    except (yaml.YAMLError, RecursionError) as exc:
        raise SkillParseError("Invalid YAML frontmatter") from exc

    if not isinstance(frontmatter, dict):
        raise SkillParseError("SKILL.md frontmatter must be a mapping")

    return frontmatter, text[body_start:]


def validate_skill_name(value: Any) -> str:
    """Validate a manifest or CLI name without treating it as a path."""
    if not isinstance(value, str) or not value.strip():
        raise SkillParseError("Skill frontmatter requires a non-empty string `name`")
    name = value.strip()
    if not _NAME_RE.match(name):
        raise SkillParseError(
            "Skill `name` requires 1-64 lowercase letters, digits or hyphens"
        )
    return name


def _validate_description(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SkillParseError(
            "Skill frontmatter requires a non-empty string `description`"
        )
    description = " ".join(value.strip().split())
    if len(description) > _MAX_DESCRIPTION_CHARS:
        raise SkillParseError(
            f"Skill `description` must be <= {_MAX_DESCRIPTION_CHARS} characters"
        )
    return description


def _validate_allowed_tools(frontmatter: dict[str, Any]) -> list[str]:
    tools_value = None
    for field_name in _OPTIONAL_LIST_FIELDS:
        if field_name in frontmatter:
            tools_value = frontmatter[field_name]
            break

    if tools_value is None:
        return []
    if not isinstance(tools_value, list) or not all(
        isinstance(item, str) and item.strip() for item in tools_value
    ):
        raise SkillParseError(
            "Skill `allowed-tools` must be a list of non-empty strings"
        )
    return [item.strip() for item in tools_value]


def parse_skill_file(path: str | Path, *, source: str = "project") -> Skill:
    """Read a manifest without following links to another file or directory."""
    skill_file = Path(path).expanduser().absolute()
    try:
        text = read_skill_text(skill_file)
    except (OSError, ValueError) as exc:
        raise SkillParseError("Expected a readable, unlinked SKILL.md file") from exc
    return parse_skill_text(text, skill_file, source=source)


def parse_skill_text(text: str, skill_file: Path, *, source: str) -> Skill:
    """Validate an in-memory manifest before publishing an installation."""
    frontmatter, body = split_frontmatter(text)
    name = validate_skill_name(frontmatter.get("name"))
    description = _validate_description(frontmatter.get("description"))
    allowed_tools = _validate_allowed_tools(frontmatter)

    return Skill(
        name=name,
        description=description,
        path=skill_file.parent,
        skill_file=skill_file,
        body=body.strip(),
        frontmatter=frontmatter,
        allowed_tools=allowed_tools,
        source=source,
    )
