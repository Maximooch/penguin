"""Parse an inline Markdown specification into a read-only planning preview."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from .exceptions import ValidationError
from .markdown import MAX_MARKDOWN_BYTES, validate_outline

__all__ = ["SpecificationPreview", "preview_markdown"]

_MAX_SECTIONS = 64
_MAX_ITEMS = 500
_MAX_LINES = 16_384
_MAX_LINE_LENGTH = 8_192
_HEADING = re.compile(r"(#{1,3})\s+(.+)")
_FENCE = re.compile(r"(\x60{3,}|~{3,})")
_BULLET = re.compile(r"[-*+]\s+(.+)")
_CHECK = re.compile(r"\[([ xX])\]\s+(.+)")
_SPEC = re.compile(r"^spec:\s*", re.IGNORECASE)
_RELATIONS = {"depends on": "depends_on", "blocks": "blocks"}


class _Item(BaseModel):
    """A list item and the checkbox as written, without any runtime state."""

    text: str
    checked: bool | None
    line: int


class _ProposedTask(BaseModel):
    """Source order and the original checkbox are hints for a human reviewer."""

    title: str
    checked: bool | None
    line: int
    priority: int


class _Relation(BaseModel):
    relation: Literal["depends_on", "blocks", "related"]
    text: str
    line: int


class _DomainGroup(BaseModel):
    name: str
    items: list[_Item]


class _SectionText(BaseModel):
    name: str
    markdown: str


class _Structure(BaseModel):
    title: str
    type: str
    description: str
    technical_context: str
    dependencies: list[_Relation]
    estimated_effort: str
    additional_sections: list[_SectionText]


class SpecificationPreview(BaseModel):
    """Inert source data. Display as text or use a sanitized Markdown renderer."""

    schema_version: Literal[1] = 1
    structure: _Structure
    acceptance_criteria: list[_Item]
    domain_model: list[_DomainGroup]
    tasks: list[_ProposedTask] = Field(min_length=1, max_length=_MAX_ITEMS)


@dataclass
class _Section:
    name: str
    lines: list[tuple[int, str]] = field(default_factory=list)

    def markdown(self) -> str:
        return "\n".join(line for _, line in self.lines).strip()


def _name(value: str) -> str:
    label = value.strip().removesuffix(":").strip()
    if not label or len(label) > 128:
        raise ValidationError("Expected a section name of at most 128 characters")
    return label


def _sections(content: str) -> tuple[str, dict[str, _Section]]:
    """Split headings outside fenced blocks without interpreting their contents."""
    if (
        not isinstance(content, str)
        or len(content) > MAX_MARKDOWN_BYTES
        or len(content.encode("utf-8")) > MAX_MARKDOWN_BYTES
        or "\0" in content
    ):
        raise ValidationError("Expected UTF-8 Markdown up to 512 KiB")
    lines = content.removeprefix("\ufeff").splitlines()
    if len(lines) > _MAX_LINES:
        raise ValidationError("Too many specification lines")
    title = ""
    sections: dict[str, _Section] = {}
    current = _Section("Introduction")
    intro = current
    fence = ""
    for number, raw in enumerate(lines, 1):
        if len(raw) > _MAX_LINE_LENGTH:
            raise ValidationError(f"Line {number} exceeds the length limit")
        line = raw.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = ""
        elif match := _FENCE.match(line):
            fence = match[1]
        elif raw.startswith("#") and (match := _HEADING.fullmatch(line)):
            if match[1] == "#":
                if title or sections or intro.markdown():
                    raise ValidationError("Expected one title at the beginning")
                title = _SPEC.sub("", match[2]).strip()
                if not title:
                    raise ValidationError("Empty specification title")
                continue
            if match[1] == "##":
                name = _name(match[2])
                key = name.casefold()
                if key in sections or len(sections) >= _MAX_SECTIONS:
                    raise ValidationError(
                        f"Duplicate or excessive section at line {number}"
                    )
                current = sections[key] = _Section(name)
                continue
        current.lines.append((number, raw))
    if fence:
        raise ValidationError("Unclosed fenced code block")
    if intro.markdown():
        if "introduction" in sections:
            raise ValidationError("Duplicate introduction")
        sections["introduction"] = intro
    return title, sections


def _item(number: int, raw: str) -> _Item:
    match = _BULLET.fullmatch(raw.rstrip())
    if not match:
        raise ValidationError(f"Expected a flat list item at line {number}")
    text = match[1].strip()
    check = _CHECK.fullmatch(text)
    if check:
        text = check[2].strip()
    elif text.startswith(("[ ]", "[x]", "[X]", "[]")):
        raise ValidationError(f"Invalid checkbox at line {number}")
    if not text or len(text) > 4096:
        raise ValidationError(f"Invalid list item at line {number}")
    return _Item(text=text, checked=check[1] != " " if check else None, line=number)


def _items(section: _Section) -> list[_Item]:
    items = []
    for number, raw in section.lines:
        if raw.strip():
            if len(items) >= _MAX_ITEMS:
                raise ValidationError("Too many items in specification section")
            items.append(_item(number, raw))
    return items


def _domain(section: _Section) -> list[_DomainGroup]:
    groups: list[_DomainGroup] = []
    names = set()
    count = 0
    for number, raw in section.lines:
        if not raw.strip():
            continue
        heading = raw.startswith("### ")
        if heading or not groups:
            name = _name(raw[4:]) if heading else "Domain Model"
            if name.casefold() in names or len(groups) >= _MAX_SECTIONS:
                raise ValidationError(f"Duplicate or excessive group at line {number}")
            names.add(name.casefold())
            groups.append(_DomainGroup(name=name, items=[]))
        if not heading:
            count += 1
            if count > _MAX_ITEMS:
                raise ValidationError("Too many domain items")
            groups[-1].items.append(_item(number, raw))
    return groups


def _relationship(item: _Item) -> _Relation:
    prefix, _, suffix = item.text.partition(":")
    relation = _RELATIONS.get(prefix.strip().casefold(), "related")
    text = suffix.strip() if relation != "related" else item.text
    if not text:
        raise ValidationError(f"Empty dependency at line {item.line}")
    return _Relation(relation=relation, text=text, line=item.line)


def preview_markdown(
    content: str, *, project_name: str | None = None
) -> SpecificationPreview:
    """Project source fields without resolving references or committing records."""
    title, sections = _sections(content)
    title = title or (project_name or "").strip()

    def take(name: str) -> _Section:
        return sections.pop(name, _Section(name))

    if "tasks" in sections and "requirements" in sections:
        raise ValidationError("Use one Requirements or Tasks section")
    source = take("tasks") if "tasks" in sections else take("requirements")
    requirements = _items(source)
    validate_outline(title, [item.text for item in requirements])
    criteria = _items(take("acceptance criteria"))
    domain = _domain(take("domain model"))
    structure = _Structure(
        title=title,
        type=take("type").markdown(),
        description=take("description").markdown(),
        technical_context=take("technical context").markdown(),
        dependencies=[_relationship(item) for item in _items(take("dependencies"))],
        estimated_effort=take("estimated effort").markdown(),
        additional_sections=[
            _SectionText(name=section.name, markdown=section.markdown())
            for section in sections.values()
        ],
    )
    return SpecificationPreview(
        structure=structure,
        domain_model=domain,
        acceptance_criteria=criteria,
        tasks=[
            _ProposedTask(
                title=item.text, line=item.line, checked=item.checked, priority=index
            )
            for index, item in enumerate(requirements)
        ],
    )
