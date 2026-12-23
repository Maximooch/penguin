"""Declarative ``ToolSpec`` registry for Penguin tools.

Consolidates tool schema, permissions, concurrency class, profile membership,
aliases, and handler dispatch into a single typed definition so adding or
auditing a tool no longer requires editing four separate locations inside
``penguin/tools/tool_manager.py``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from penguin.tools.arbiter import (
    ToolConcurrencyClass,
    classify_tool_concurrency,
)
from penguin.tools.tool_profile import CORE_TOOL_PROFILE_NAMES

__all__ = [
    "ToolRisk",
    "ToolSpec",
    "ToolSpecRegistry",
]

ToolRisk = Literal["low", "medium", "high"]
ToolSpecHandler = Callable[[dict[str, Any], dict[str, Any]], Any]

_CORE_SET = frozenset(CORE_TOOL_PROFILE_NAMES)


@dataclass(frozen=True)
class ToolSpec:
    """Single source of truth for one Penguin tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolSpecHandler | None = None
    concurrency: ToolConcurrencyClass = ToolConcurrencyClass.EXCLUSIVE_BODY
    mutates_state: bool = True
    requires_approval: bool = True
    parallel_safe: bool = False
    long_running: bool = False
    streams_output: bool = False
    risk: ToolRisk = "medium"
    profiles: frozenset[str] = field(default_factory=lambda: frozenset({"full"}))
    aliases: tuple[str, ...] = ()

    def to_permissions(self) -> dict[str, Any]:
        """Return the ``x-penguin-permissions`` metadata block."""
        return {
            "mutates_state": self.mutates_state,
            "requires_approval": self.requires_approval,
            "parallel_safe": self.parallel_safe,
            "long_running": self.long_running,
            "streams_output": self.streams_output,
            "risk": self.risk,
            "concurrency": self.concurrency.value,
        }

    def to_schema(self) -> dict[str, Any]:
        """Export the canonical tool schema dict used by LLM adapters."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": dict(self.input_schema),
            "x-penguin-permissions": self.to_permissions(),
        }

    def to_runtime_metadata(self) -> dict[str, Any]:
        """Export scheduler/runtime metadata used by ``ToolManager``."""
        return self.to_permissions()

    @classmethod
    def from_legacy_schema(
        cls,
        schema: Mapping[str, Any],
        *,
        aliases: Sequence[str] = (),
        handler: ToolSpecHandler | None = None,
    ) -> ToolSpec:
        """Build a ``ToolSpec`` from a legacy ``ToolManager`` schema dict."""
        name = str(schema.get("name") or "").strip()
        perms = schema.get("x-penguin-permissions")
        perm_dict = perms if isinstance(perms, Mapping) else {}
        tier, _ = classify_tool_concurrency(name, {})
        mutates = bool(
            perm_dict.get(
                "mutates_state", tier != ToolConcurrencyClass.READ_ONLY
            )
        )
        requires_approval = bool(
            perm_dict.get("requires_approval", mutates)
        )
        parallel_safe = bool(
            perm_dict.get(
                "parallel_safe", tier == ToolConcurrencyClass.READ_ONLY
            )
        )
        raw_risk = str(perm_dict.get("risk") or ("low" if not mutates else "medium"))
        risk: ToolRisk = (
            raw_risk if raw_risk in {"low", "medium", "high"} else "medium"
        )
        profiles = {"full"}
        if name in _CORE_SET:
            profiles.add("core")
        return cls(
            name=name,
            description=str(schema.get("description") or ""),
            input_schema=dict(schema.get("input_schema") or {"type": "object", "properties": {}}),
            handler=handler,
            concurrency=tier,
            mutates_state=mutates,
            requires_approval=requires_approval,
            parallel_safe=parallel_safe,
            long_running=bool(perm_dict.get("long_running", False)),
            streams_output=bool(perm_dict.get("streams_output", False)),
            risk=risk,
            profiles=frozenset(profiles),
            aliases=tuple(aliases),
        )


class ToolSpecRegistry:
    """In-memory registry of declarative ``ToolSpec`` definitions."""

    def __init__(self, specs: Iterable[ToolSpec] = ()) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._aliases: dict[str, str] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        """Register or replace a ``ToolSpec`` and its aliases."""
        name = spec.name.strip()
        if not name:
            raise ValueError("ToolSpec.name must be non-empty")
        self._specs[name] = spec
        for alias in spec.aliases:
            cleaned = str(alias or "").strip()
            if cleaned and cleaned != name:
                self._aliases[cleaned] = name

    def canonical_name(self, name: str) -> str:
        """Resolve an alias to its canonical tool name."""
        current = str(name or "").strip()
        seen: set[str] = set()
        while current in self._aliases and current not in seen:
            seen.add(current)
            current = self._aliases[current]
        return current

    def get(self, name: str) -> ToolSpec | None:
        """Look up a ``ToolSpec`` by canonical name or alias."""
        return self._specs.get(self.canonical_name(name))

    def has_handler(self, name: str) -> bool:
        """Return True if a declarative handler is registered for ``name``."""
        spec = self.get(name)
        return spec is not None and spec.handler is not None

    def dispatch(
        self,
        name: str,
        tool_input: dict[str, Any],
        context: dict[str, Any],
    ) -> Any:
        """Invoke a registered declarative handler."""
        spec = self.get(name)
        if spec is None or spec.handler is None:
            raise KeyError(f"No declarative handler for tool: {name}")
        return spec.handler(tool_input, context)

    def names(self, *, profile: str | None = None) -> list[str]:
        """Return registered canonical tool names, optionally filtered by profile."""
        if profile is None:
            return list(self._specs.keys())
        return [
            name
            for name, spec in self._specs.items()
            if profile in spec.profiles
        ]

    def schemas(self, *, profile: str | None = None) -> list[dict[str, Any]]:
        """Return schema dicts for registered tools."""
        return [
            spec.to_schema()
            for spec in self._specs.values()
            if profile is None or profile in spec.profiles
        ]

    def runtime_metadata(self, name: str) -> dict[str, Any]:
        """Return runtime metadata for ``name``, or empty dict if unknown."""
        spec = self.get(name)
        return spec.to_runtime_metadata() if spec is not None else {}

    @classmethod
    def from_legacy_schemas(
        cls,
        schemas: Sequence[Mapping[str, Any]],
        *,
        aliases: Mapping[str, str] | None = None,
    ) -> ToolSpecRegistry:
        """Construct a registry populated from existing legacy schema dicts."""
        reverse_aliases: dict[str, list[str]] = {}
        for alias, canonical in (aliases or {}).items():
            reverse_aliases.setdefault(canonical, []).append(alias)
        registry = cls()
        for schema in schemas:
            name = str(schema.get("name") or "").strip()
            if not name:
                continue
            registry.register(
                ToolSpec.from_legacy_schema(
                    schema,
                    aliases=reverse_aliases.get(name, ()),
                )
            )
        return registry
