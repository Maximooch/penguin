"""Validate and register installed ToolSpecs without executing discovered Markdown."""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.skills.packages import verified_copy
from penguin.tools.spec_registry import ToolSpec

if TYPE_CHECKING:
    from penguin.skills.manager import SkillManager

__all__ = ["register_installed"]

logger = logging.getLogger(__name__)


class _Registration:
    """Stage tool declarations until the complete manifest has been checked."""

    def __init__(self, occupied: set[str]) -> None:
        self.occupied = occupied
        self.tools: dict[str, ToolSpec] = {}

    def register_tool_spec(self, spec: ToolSpec) -> None:
        """Collect one new handler, never replacing built-ins or existing aliases."""
        if not isinstance(spec, ToolSpec) or not callable(spec.handler):
            raise ValueError("Expected a ToolSpec with a handler")
        if (
            spec.name in self.occupied
            or spec.name in self.tools
            or spec.name.startswith("mcp__")
            or spec.aliases
        ):
            raise ValueError("Duplicate, reserved or aliased tool")
        # Materialize every provider-facing schema before mutating ToolManager.
        json.dumps(spec.to_schema(), allow_nan=False)
        self.tools[spec.name] = spec


def _unload(prefix: str) -> None:
    """Remove this worker's isolated module names at shutdown."""
    for name in list(sys.modules):
        if name == prefix or name.startswith(prefix + "."):
            sys.modules.pop(name, None)


def _load(path: Path, manager: Any, stack: ExitStack) -> bool:
    """Import only a clean snapshot with an operator-owned matching receipt."""
    package = Path(stack.enter_context(TemporaryDirectory())).resolve()
    manifest = verified_copy(path, package)
    if manifest is None:
        return False
    module_name = f"_penguin_skill_{uuid4().hex}"
    spec = importlib.util.spec_from_file_location(
        module_name, package / "__init__.py", submodule_search_locations=[str(package)]
    )
    if spec is None or spec.loader is None:
        raise ImportError("Cannot create skill module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    stack.callback(_unload, module_name)
    spec.loader.exec_module(module)
    registration = _Registration(
        {tool["name"] for tool in manager.tools} | set(manager.get_tool_aliases())
    )
    module.register(registration)
    if set(manifest.tools) != registration.tools.keys():
        raise ValueError("Declared and registered tool names differ")
    for tool in registration.tools.values():
        manager.register_tool_spec(tool)
    return True


def register_installed(
    manager: Any, skills: SkillManager, resources: ExitStack
) -> list[str]:
    """Honor SkillManager's trust and discovery order, isolating broken packages.

    Args:
        manager: The daemon's ToolManager.
        skills: Already discovered user, bundled and trusted project skills.
        resources: Worker-lifetime cleanup for clean import trees.

    Returns:
        Names of successfully registered packages.
    """
    loaded = []
    for item in skills.catalog():
        path = Path(item.path)
        if item.source == "bundled" or not (path / "skill.yml").is_file():
            continue
        try:
            with ExitStack() as package:
                if _load(path, manager, package):
                    resources.enter_context(package.pop_all())
                    loaded.append(item.name)
        except (Exception, SystemExit) as exc:
            logger.warning("Skipping skill %s (%s)", item.name, type(exc).__name__)
    return loaded
