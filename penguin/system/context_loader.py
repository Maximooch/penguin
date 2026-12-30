"""Read only approved documents from the configured workspace and project."""

from __future__ import annotations

import logging
import os
import stat
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any

import yaml

from penguin.security.scoped_paths import execution_roots
from penguin.system.context_hygiene import context_priority, excluded_context
from penguin.system.execution_context import get_current_execution_context
from penguin.tools.core.file_reads import open_no_follow, pin_source_directory
from penguin.tools.core.source_files import SKIP_DIRECTORIES, SOURCE_LANGUAGES

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from penguin.system.conversation import ConversationSystem
    from penguin.system.state import Message

__all__ = ["ContextDocument", "ContextFiles", "SimpleContextLoader"]
logger = logging.getLogger(__name__)

_PROJECT_INSTRUCTIONS = ("PENGUIN.md", "AGENTS.md", "README.md")
_PROJECT_FILES = (*_PROJECT_INSTRUCTIONS, "ARCHITECTURE.md", "CONTRIBUTING.md")
_CONFIG = "context_config.yml"
_MAX_CONFIG_BYTES = 64 * 1024
_MAX_DOCUMENT_BYTES = 256 * 1024
_MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024
_MAX_CORE_FILES = 32
_MAX_LIST_FILES = 256
_DOC_EXTENSIONS = {".txt", ".md", ".mdx", ".markdown", ".rst", ".yaml", ".yml"}
_RESTRICTED = SKIP_DIRECTORIES | {
    "agents",
    "conversations",
    "memory_db",
    "notes",
    "checkpoints",
    "snapshots",
    "credentials",
    "secrets",
    "private",
    "auth",
    "tokens",
}


@dataclass(frozen=True)
class ContextDocument:
    """A bounded reference with a model-safe, root-relative source name."""

    source: str
    text: str = field(repr=False)


def _allowed_name(relative: Path, *, explicit: bool) -> bool:
    if (
        relative.anchor
        or not relative.parts
        or len(relative.parts) > 32
        or len(str(relative)) > 512
        or relative.name.casefold() == _CONFIG
    ):
        return False
    for part in relative.parts:
        if (
            not part.isprintable()
            or part.startswith(".")
            or part.rstrip(" .") != part
            or any(char in part for char in ':\\*?"<>|')
            or part.casefold() in _RESTRICTED
            or PureWindowsPath(part).is_reserved()
        ):
            return False
    if relative.stem.casefold() in {
        "auth",
        "credentials",
        "secrets",
        "private",
        "tokens",
    }:
        return False
    extension = relative.suffix.casefold()
    return extension in _DOC_EXTENSIONS or (explicit and extension in SOURCE_LANGUAGES)


def _regular_file(descriptor: int, limit: int) -> os.stat_result:
    details = os.fstat(descriptor)
    if (
        not stat.S_ISREG(details.st_mode)
        or details.st_nlink != 1
        or details.st_size > limit
    ):
        raise OSError("Context input must be a bounded ordinary file")
    return details


def _read_text(path: Path, limit: int) -> str:
    with open_no_follow(path) as descriptor:
        before = _regular_file(descriptor, limit)
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        after = _regular_file(descriptor, limit)
        if (
            len(data) != after.st_size
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or b"\x00" in data
        ):
            raise OSError("Context file changed or contains binary data")
    return data.decode("utf-8-sig")


@dataclass(frozen=True)
class ContextFiles:
    """Fixed roots and a live permission check for scoped conversations."""

    workspace: Path
    project: Path | None = None
    folder: str = "context"
    authorize: Callable[[Path], bool] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.workspace.is_absolute() or (
            self.project is not None and not self.project.is_absolute()
        ):
            raise ValueError("Context roots must be absolute")
        if (
            not self.folder
            or self.folder.startswith(".")
            or not self.folder.isprintable()
            or any(c in self.folder for c in ":/\\")
        ):
            raise ValueError("Expected a single context directory name")

    @property
    def directory(self) -> Path:
        """Return the operator's context directory."""
        return self.workspace / self.folder

    def _allowed(self, path: Path) -> bool:
        roots = execution_roots()
        if roots is not None and not any(path.is_relative_to(root) for root in roots):
            return False
        scope = get_current_execution_context()
        if (
            scope
            and scope.workspace_root
            and Path(scope.workspace_root) != self.workspace
        ):
            return False
        return self.authorize is None or self.authorize(path)

    def _read(self, path: Path, limit: int) -> str | None:
        try:
            if self._allowed(path):
                return _read_text(path, limit)
        except (ValueError, OSError, RuntimeError):
            # Paths and parser diagnostics may disclose private user data.
            logger.debug("Skipping unavailable or unsafe context input")
        return None

    def configured(self) -> tuple[Path, ...]:
        """Read a bounded list of relative documents from operator configuration."""
        config = self._read(self.directory / _CONFIG, _MAX_CONFIG_BYTES)
        if not config:
            return ()
        try:
            data = yaml.safe_load(config)
        except (yaml.YAMLError, ValueError, RecursionError):
            logger.warning("Ignoring invalid context file configuration")
            return ()
        names = data.get("core_files") if isinstance(data, dict) else None
        if not isinstance(names, list):
            return ()
        eligible = dict.fromkeys(
            Path(name)
            for name in names[:_MAX_CORE_FILES]
            if isinstance(name, str)
            and _allowed_name(Path(name), explicit=False)
            and not excluded_context(Path("context") / name)
        )
        return tuple(
            sorted(eligible, key=lambda path: context_priority(Path("context") / path))
        )

    def instructions(self) -> ContextDocument | None:
        """Use the first project instruction document, falling back to workspace."""
        for root in dict.fromkeys((self.project, self.workspace)):
            if root is None:
                continue
            for name in _PROJECT_INSTRUCTIONS:
                text = self._read(root / name, _MAX_DOCUMENT_BYTES)
                if text and text.strip():
                    return ContextDocument(name, text)
        return None

    def references(self, *, instructions: bool) -> Iterator[ContextDocument]:
        """Discover only operator-listed references and the chosen instruction file."""
        if instructions:
            document = self.instructions()
            if document:
                yield document
        for relative in self.configured():
            text = self._read(self.directory / relative, _MAX_DOCUMENT_BYTES)
            if text and text.strip():
                yield ContextDocument(f"{self.folder}/{relative.as_posix()}", text)

    def attachment(self, name: str) -> ContextDocument | None:
        """Resolve a deliberate attachment without ambient cwd or Git fallbacks."""
        if not isinstance(name, str) or not name or not name.isprintable():
            return None
        path = Path(name)
        for root in (self.directory, self.project, self.workspace):
            if root is None:
                continue
            if path.is_absolute():
                if not path.is_relative_to(root):
                    continue
                relative = path.relative_to(root)
            elif root == self.directory and path.parts[:1] == (self.folder,):
                relative = Path(*path.parts[1:])
            else:
                relative = path
            if not _allowed_name(relative, explicit=True):
                continue
            if (
                root == self.workspace
                and root != self.project
                and relative.as_posix() not in _PROJECT_FILES
            ):
                continue
            label = relative.as_posix()
            if root == self.directory:
                label = f"{self.folder}/{label}"
            text = self._read(root / relative, _MAX_ATTACHMENT_BYTES)
            if text is not None:
                return ContextDocument(label, text)
        return None

    def available(self) -> list[dict[str, Any]]:
        """List bounded regular files without exposing resolved host paths."""
        candidates: list[tuple[Path, str, str]] = []
        try:
            if self._allowed(self.directory):
                with (
                    pin_source_directory(self.directory),
                    os.scandir(self.directory) as entries,
                ):
                    for entry in islice(entries, _MAX_LIST_FILES):
                        if _allowed_name(
                            Path(entry.name), explicit=True
                        ) and not excluded_context(Path("context") / entry.name):
                            candidates.append(
                                (
                                    self.directory / entry.name,
                                    f"{self.folder}/{entry.name}",
                                    "workspace_context",
                                )
                            )
        except (OSError, ValueError, RuntimeError):
            logger.debug("Context directory is unavailable")
        for root in dict.fromkeys((self.project, self.workspace)):
            if root:
                candidates.extend(
                    (root / name, name, "project_root") for name in _PROJECT_FILES
                )
        result = {}
        configured = set(self.configured())
        for path, source, location in candidates:
            try:
                if source in result or not self._allowed(path):
                    continue
                with open_no_follow(path) as descriptor:
                    info = _regular_file(descriptor, _MAX_ATTACHMENT_BYTES)
                result[source] = {
                    "path": source,
                    "name": path.name,
                    "location": location,
                    "size": info.st_size,
                    "modified": datetime.fromtimestamp(info.st_mtime).isoformat(),
                    "is_core": location == "workspace_context"
                    and Path(path.name) in configured,
                }
            except (OSError, ValueError, RuntimeError, OverflowError):
                continue
        return sorted(result.values(), key=lambda item: item["path"])


class SimpleContextLoader:
    """Compatibility entry point for deliberate context attachments."""

    def __init__(
        self,
        context_manager: ConversationSystem,
        context_folder: str = "context",
        *,
        workspace: Path | None = None,
        project: Path | None = None,
        authorize: Callable[[Path], bool] | None = None,
    ) -> None:
        if workspace is None:
            from penguin.config import WORKSPACE_PATH

            workspace = Path(WORKSPACE_PATH)
        self.context_manager = context_manager
        self.source = ContextFiles(
            workspace.absolute(),
            project.absolute() if project else None,
            context_folder,
            authorize,
        )

    @property
    def core_files(self) -> list[str]:
        """Return configured names without opening the documents."""
        return [path.as_posix() for path in self.source.configured()]

    def load_core_context(self) -> list[str]:
        """Return the eligible names. Model packet assembly now owns retrieval."""
        return self.core_files

    def load_file(self, file_path: str) -> Message | None:
        """Attach an approved file to this conversation explicitly."""
        document = self.source.attachment(file_path)
        if document is None:
            return None
        return self.context_manager.add_context(document.text, source=document.source)

    def list_available_files(self) -> list[dict[str, Any]]:
        """List operator context documents and named project files."""
        return self.source.available()
