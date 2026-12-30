"""Request-only system instructions from a project's .penguin/workspace."""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from penguin.system.execution_context import get_current_execution_context
from penguin.system.state import Message, MessageCategory, Session

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["WorkspaceBootstrap", "main_session"]

logger = logging.getLogger(__name__)
_MAX_FILE_BYTES = 32 * 1024
_PUBLIC_FILES = ("SYSTEM.md", "CONTEXT.md", "TOOLS.md")
_AGENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
_main_session: ContextVar[str | None] = ContextVar("penguin_main_session", default=None)


@contextmanager
def main_session(session_id: str | None) -> Iterator[None]:
    """Allow private memory in a direct, local, default-agent conversation.

    Args:
        session_id: The selected local conversation, or None to keep memory
            disabled. Only the selected session can use this permission.
    """
    token = _main_session.set(session_id)
    try:
        yield
    finally:
        _main_session.reset(token)


class WorkspaceBootstrap:
    """Build a transient prompt without modifying saved or shared sessions."""

    def __init__(self, project_root: Path) -> None:
        self.project = project_root.resolve()
        self.directory = self.project / ".penguin" / "workspace"
        self._cache: dict[Path, tuple[tuple[int, int, int], str]] = {}
        for name in _PUBLIC_FILES:
            self._read(name)

    def invalidate(self) -> None:
        """Invalidate the read-through cache after a filesystem event."""
        self._cache.clear()

    def _read(self, name: str, *, private: bool = False) -> str:
        """Read bounded, regular UTF-8 files without following workspace links."""
        path = self.directory / name
        try:
            info = path.stat()
            if path.resolve(strict=True) != path or not path.is_file():
                return ""
            stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
            cached = self._cache.get(path)
            if not private and cached and cached[0] == stamp:
                return cached[1]
            with path.open("rb") as source:
                raw = source.read(_MAX_FILE_BYTES + 1)
            if len(raw) > _MAX_FILE_BYTES:
                logger.warning("Ignoring oversized bootstrap file %s", name)
                return ""
            text = raw.decode("utf-8-sig").strip()
            if not private:
                self._cache[path] = (stamp, text)
            return text
        except FileNotFoundError:
            self._cache.pop(path, None)
        except (OSError, UnicodeError, RuntimeError):
            logger.warning("Cannot load workspace file %s", name, exc_info=True)
        return ""

    def prepare(self, session: Session, agent_id: str) -> Session:
        """Insert a stable system message before context budgeting.

        Args:
            session: Authoritative session. It is never mutated here.
            agent_id: Owner of the conversation or request-scoped agent view.

        Returns:
            A shallow view with a new message list, or the unchanged session
            when no files apply. ContextEpoch copies it before trimming.
        """
        context = get_current_execution_context()
        if context and context.project_root:
            if Path(context.project_root).resolve() != self.project:
                return session
        agent = agent_id
        if agent == "default" and context and context.agent_id:
            agent = context.agent_id
        names = list(_PUBLIC_FILES)
        owner = _main_session.get()
        is_main = (
            bool(owner)
            and owner == session.id
            and (context is None or owner == context.session_id)
            and agent == agent_id == "default"
            and session.metadata.get("agent_id", "default") == "default"
            and not any(
                session.metadata.get(key)
                for key in ("parent_session_id", "parent_agent_id", "parentID")
            )
            # A local CLI can also inspect non-CLI sessions by their stored
            # ID. Never add its private notes to a relay or job transcript.
            and (not session.id.startswith("gw_") or session.id.startswith("gw_cli_"))
        )
        if is_main:
            names.append("MEMORY.md")
        if _AGENT_ID.fullmatch(agent):
            names.append(f"agents/{agent}.md")
        sections = []
        for name in names:
            content = self._read(name, private=name == "MEMORY.md")
            if content:
                label = f"Persona override for {agent}" if "/" in name else name
                sections.append(f"## {label}\n{content}")
        if not sections:
            return session
        message = Message(
            id="penguin_workspace_bootstrap",
            timestamp=session.created_at,
            role="system",
            category=MessageCategory.SYSTEM,
            content="# Workspace instructions\n\n" + "\n\n".join(sections),
        )
        # Preserve the global prompt's first slot and native call/result adjacency.
        index = next(
            (
                i
                for i, item in enumerate(session.messages)
                if item.category != MessageCategory.SYSTEM
            ),
            len(session.messages),
        )
        return replace(
            session,
            messages=[*session.messages[:index], message, *session.messages[index:]],
        )
