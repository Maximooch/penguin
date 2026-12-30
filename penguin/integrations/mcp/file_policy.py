"""Additional restrictions for the authenticated MCP HTTP file catalog."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from penguin.security.protected_paths import ProtectedPaths
from penguin.system.session_paths import is_indirect_path
from penguin.tools.core.source_files import WORKSPACE_STORES

if TYPE_CHECKING:
    from penguin.tools.tool_manager import ToolManager

__all__ = ["FileInspectionPolicy"]

_PROTECTED = {
    ".aws",
    ".env*",
    ".git",
    ".gnupg",
    ".netrc",
    ".npmrc",
    ".penguin",
    ".pypirc",
    ".ssh",
    "id_ed25519",
    "id_rsa",
}


class FileInspectionPolicy:
    """Match secrets, runtime data and operator exclusions at every depth."""

    def __init__(self, manager: ToolManager, root: Path) -> None:
        self.root = root
        self.workspace = Path(manager.workspace_root).resolve()
        config = manager.config
        policy = (
            config.get("security")
            if isinstance(config, dict)
            else getattr(config, "security", None)
        )
        if callable(getattr(policy, "to_dict", None)):
            policy = policy.to_dict()
        denied = (policy or {}).get("denied_paths") or ()
        self.protected = ProtectedPaths((*_PROTECTED, *denied))

    def __call__(self, path: Path) -> bool:
        """Reject indirect or protected descendants before reading or listing."""
        try:
            if is_indirect_path(path) or path.resolve() != path:
                return False
            if not path.is_relative_to(self.root):
                return False
            if path.is_relative_to(self.workspace):
                if self.root != self.workspace and self.workspace.is_relative_to(
                    self.root
                ):
                    return False
                nested = path.relative_to(self.workspace).parts
                if nested and nested[0].casefold() in WORKSPACE_STORES:
                    return False
            return not self.protected.denies(path, (self.root,))
        except (OSError, RuntimeError, ValueError):
            return False
