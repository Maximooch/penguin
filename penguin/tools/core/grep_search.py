"""Regex search over a selected source tree or a caller-owned conversation."""

from __future__ import annotations

import logging
import os
import re
from collections import OrderedDict, deque
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal

from penguin.system.context_hygiene import context_priority, excluded_context
from penguin.system.execution_context import get_current_execution_context_dict
from penguin.tools.core.file_reads import pin_source_directory, read_source_text
from penguin.tools.core.source_files import (
    SOURCE_LANGUAGES,
    WORKSPACE_STORES,
    skip_directory,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

__all__ = ["GrepSearch", "SearchScope", "search_owner", "search_scope"]

logger = logging.getLogger(__name__)

SearchScope = Literal["files", "conversation", "both"]
_Owner = tuple[str, str]
_TEXT_SUFFIXES = frozenset(SOURCE_LANGUAGES) | {
    ".ini",
    ".json",
    ".md",
    ".mdx",
    ".rst",
    ".toml",
    ".txt",
    ".xml",
    ".yaml",
    ".yml",
}
_MAX_MATCHES = 50
_MAX_CONTEXT = 2_000
_MAX_MESSAGE_CHARS = 4_096


def search_owner(context: Mapping[str, Any] | None = None) -> _Owner:
    """Keep an active session and agent authoritative over nested callers."""
    live = get_current_execution_context_dict()
    ctx = live or context or {}
    return (
        str(ctx.get("session_id") or ctx.get("conversation_id") or ""),
        str(live.get("agent_id") or (context or {}).get("agent_id") or "default"),
    )


def search_scope(scope: str | None, search_files: bool | None) -> SearchScope:
    """Translate the legacy flag when the caller omitted the explicit scope."""
    if scope is None:
        return "conversation" if search_files is False else "files"
    if scope not in ("files", "conversation", "both"):
        raise ValueError("scope must be files, conversation, or both")
    return scope


def _excerpt(text: str, start: int, limit: int) -> str:
    if len(text) <= limit:
        return text
    beginning = max(0, start - limit // 2)
    return text[beginning : beginning + limit]


def _matching_lines(
    path: Path,
    lines: list[str],
    patterns: list[re.Pattern[str]],
    context_lines: int,
) -> Iterator[dict[str, Any]]:
    for index, line in enumerate(lines):
        for pattern in patterns:
            match = pattern.search(line)
            if match is None:
                continue
            before = lines[max(0, index - context_lines) : index]
            after = lines[index + 1 : index + 1 + context_lines]
            snippet = _excerpt(
                "\n".join([*before, line, *after]),
                sum(len(previous) + 1 for previous in before) + match.start(),
                _MAX_CONTEXT,
            )
            yield {
                "type": "file",
                "path": str(path),
                "line": index + 1,
                "content": snippet,
                "context": snippet,
                "match": _excerpt(line, match.start(), _MAX_CONTEXT).strip(),
            }
            break


def _file_matches(
    root: Path,
    patterns: list[re.Pattern[str]],
    context_lines: int,
    allowed: Callable[[Path], bool] | None,
    workspace: Path | None,
) -> Iterator[dict[str, Any]]:
    """Walk in stable order and stop opening files once the caller has enough."""
    if workspace and any(
        root.is_relative_to(workspace / store) for store in WORKSPACE_STORES
    ):
        return
    for directory, folders, filenames in os.walk(root):
        base = Path(directory)
        folders[:] = sorted(
            (
                name
                for name in folders
                if not skip_directory(base / name, selected_root=root)
                and base / name != workspace
                and not (base == workspace and name.casefold() in WORKSPACE_STORES)
            ),
            key=lambda name: (context_priority(base / name), name),
        )
        if not filenames:
            continue
        try:
            with pin_source_directory(base) as opener:
                for filename in sorted(filenames):
                    path = base / filename
                    if excluded_context(path, selected_root=root):
                        continue
                    if path.suffix.lower() not in _TEXT_SUFFIXES or filename.startswith(
                        "."
                    ):
                        continue
                    try:
                        if allowed is not None and not allowed(path):
                            continue
                        lines = read_source_text(path, opener=opener).splitlines()
                    except (OSError, UnicodeError, ValueError) as exc:
                        logger.debug(
                            "Skipping unreadable grep source (%s)", type(exc).__name__
                        )
                        continue
                    yield from _matching_lines(path, lines, patterns, context_lines)
        except OSError as exc:
            logger.debug("Skipping unreadable grep directory (%s)", type(exc).__name__)


class GrepSearch:
    """Search current files by default. Conversation access must be explicit."""

    def __init__(self, root_dir: str | Path = ".") -> None:
        self.root_dir = root_dir
        self._messages: OrderedDict[_Owner, deque[dict[str, str]]] = OrderedDict()
        self._lock = Lock()

    @property
    def messages(self) -> list[dict[str, str]]:
        """Return a copy of explicitly added messages for the current owner."""
        return self._snapshot(search_owner())

    def _snapshot(self, owner: _Owner) -> list[dict[str, str]]:
        with self._lock:
            return [message.copy() for message in self._messages.get(owner, ())]

    def add_message(
        self, message: Mapping[str, Any], *, owner: _Owner | None = None
    ) -> None:
        """Accept bounded explicit text from standalone callers, isolated by owner."""
        content = message.get("content")
        role = message.get("role", "user")
        if not isinstance(content, str) or role not in ("user", "assistant"):
            return
        key = owner or search_owner()
        with self._lock:
            history = self._messages.setdefault(key, deque(maxlen=100))
            history.append({"role": role, "content": content[:_MAX_MESSAGE_CHARS]})
            self._messages.move_to_end(key)
            if len(self._messages) > 32:
                self._messages.popitem(last=False)

    def search(
        self,
        patterns: str | list[str],
        k: int = 5,
        case_sensitive: bool = False,
        search_files: bool | None = None,
        context_lines: int = 2,
        *,
        scope: str | None = None,
        root_dir: str | Path | None = None,
        workspace: Path | None = None,
        allowed: Callable[[Path], bool] | None = None,
        owner: _Owner | None = None,
        messages: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return at most k snippets, with file matches first for a mixed search."""
        selected = search_scope(scope, search_files)
        queries = [patterns] if isinstance(patterns, str) else patterns
        if not queries or not all(isinstance(p, str) and p for p in queries):
            raise ValueError("A nonempty regular expression is required")
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            regexes = [re.compile(pattern, flags) for pattern in queries]
        except (re.error, OverflowError, RecursionError) as exc:
            raise ValueError("Invalid regular expression") from exc
        limit = min(_MAX_MATCHES, max(1, int(k)))
        matches = []
        if selected in ("files", "both"):
            root = Path(root_dir or self.root_dir).expanduser().absolute()
            nearby = min(10, max(0, int(context_lines)))
            for item in _file_matches(root, regexes, nearby, allowed, workspace):
                matches.append(item)
                if len(matches) >= limit:
                    return matches
        if selected in ("conversation", "both"):
            if messages is None:
                messages = (
                    item["content"]
                    for item in reversed(self._snapshot(owner or search_owner()))
                )
            for content in messages:
                for regex in regexes:
                    for match in regex.finditer(content):
                        snippet = _excerpt(content, match.start(), _MAX_CONTEXT)
                        matches.append(
                            {
                                "type": "message",
                                "content": snippet,
                                "context": snippet,
                                "match": match.group()[:_MAX_CONTEXT],
                            }
                        )
                        if len(matches) >= limit:
                            return matches
        return matches
