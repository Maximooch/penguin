"""Validated bounds and deterministic literal ranking for conversation history."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from types import SimpleNamespace
from typing import Any

from penguin.system.conversation import is_human_visible_message

__all__ = [
    "ArchiveQuery",
    "MessageWindow",
    "archive_text",
    "bounded_limit",
    "dialog_text",
    "visible",
]

_DIALOG_ROLES = frozenset({"user", "assistant"})
_PAGE_SIZE = 30
_MAX_RADIUS = (_PAGE_SIZE - 1) // 2
_EXCERPT_MARGIN = 160


def bounded_limit(value: Any, default: int = 10) -> int:
    """Keep the original archive API's bounded, positive page size."""
    try:
        return min(max(int(value), 1), _PAGE_SIZE)
    except (OverflowError, ValueError, TypeError):
        return default


def _index(value: Any, field: str) -> int:
    if type(value) is int and value >= 0:
        return value
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and len(value) <= 18
    ):
        return int(value)
    raise ValueError(f"Invalid {field}")


def _instant(value: Any, *, day_end: bool = False) -> datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        if len(value) == 10:
            day = date.fromisoformat(value)
            return datetime.combine(
                day, time.max if day_end else time.min, timezone.utc
            )
        stamp = datetime.fromisoformat(
            value[:-1] + "+00:00" if value.endswith("Z") else value
        )
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _bound(value: str | None, name: str) -> datetime | None:
    if value is None or value == "":
        return None
    stamp = _instant(value, day_end=name == "date_to")
    if stamp is None:
        raise ValueError(f"Invalid {name}, expected an ISO date or timestamp")
    return stamp


def visible(message: dict[str, Any]) -> bool:
    """Use the same visibility rule as normal transcript delivery."""
    return is_human_visible_message(
        SimpleNamespace(
            category=message.get("category"), metadata=message.get("metadata")
        )
    )


def archive_text(content: Any) -> str:
    """Keep visible text and avoid indexing image data or hidden reasoning."""
    if isinstance(content, str):
        return content
    parts = content if isinstance(content, list) else (content,)
    return "\n".join(
        part["text"]
        for part in parts
        if isinstance(part, dict)
        and part.get("type") in (None, "text", "input_text", "output_text")
        and isinstance(part.get("text"), str)
    )


def dialog_text(message: Any) -> str | None:
    """Only index text that the local literal lookup is allowed to return."""
    if not isinstance(message, dict):
        return None
    role = message.get("role")
    if (
        not isinstance(role, str)
        or role not in _DIALOG_ROLES
        or message.get("category", "DIALOG") != "DIALOG"
        or not visible(message)
    ):
        return None
    return archive_text(message.get("content"))


def _original_offset(text: str, folded: str, offset: int) -> int:
    # Casefold can expand letters such as ß. Map the hit to the original
    # string before clipping so the excerpt still contains the match.
    if len(text) == len(folded):
        return offset
    position = 0
    for index, character in enumerate(text):
        position += len(character.casefold())
        if position > offset:
            return index
    return len(text)


@dataclass(frozen=True, slots=True)
class ArchiveQuery:
    """One literal match policy shared by JSON reads and optional index hits."""

    needle: str
    case_sensitive: bool
    roles: frozenset[str]
    start: datetime | None
    end: datetime | None

    @classmethod
    def parse(
        cls,
        query: str,
        *,
        case_sensitive: bool,
        roles: list[str] | None,
        date_from: str | None,
        date_to: str | None,
    ) -> ArchiveQuery:
        """Reject invalid filters before reading any archive files."""
        if not isinstance(query, str) or not query.strip() or len(query) > 256:
            raise ValueError("query must be 1-256 characters")
        if not isinstance(case_sensitive, bool):
            raise ValueError("case_sensitive must be a boolean")
        if roles is not None and (
            not isinstance(roles, list)
            or not roles
            or not all(
                isinstance(role, str) and role in _DIALOG_ROLES for role in roles
            )
        ):
            raise ValueError("roles must select user or assistant")
        start = _bound(date_from, "date_from")
        end = _bound(date_to, "date_to")
        if start is not None and end is not None and start > end:
            raise ValueError("date_from must not follow date_to")
        return cls(
            query if case_sensitive else query.casefold(),
            case_sensitive,
            frozenset(roles) if roles else _DIALOG_ROLES,
            start,
            end,
        )

    def match(self, message: Any, created_at: Any) -> tuple[float, int, str] | None:
        """Rank by occurrence count, breaking close matches by text density."""
        text = dialog_text(message)
        if text is None or message["role"] not in self.roles:
            return None
        if self.start is not None or self.end is not None:
            timestamp = _instant(message.get("timestamp") or created_at)
            if timestamp is None:
                return None
            if self.start is not None and timestamp < self.start:
                return None
            if self.end is not None and timestamp > self.end:
                return None
        haystack = text if self.case_sensitive else text.casefold()
        offset = haystack.find(self.needle)
        if offset < 0:
            return None
        count = haystack.count(self.needle)
        score = count + (count * len(self.needle)) / len(haystack)
        index = _original_offset(text, haystack, offset)
        excerpt = text[
            max(0, index - _EXCERPT_MARGIN) : index + len(self.needle) + _EXCERPT_MARGIN
        ]
        return round(score, 6), count, excerpt


@dataclass(frozen=True, slots=True)
class MessageWindow:
    """A half-open page using the same raw message indices returned by search."""

    start: int
    end: int

    @classmethod
    def select(
        cls,
        size: int,
        *,
        message_start: int,
        message_end: int | None,
        around_message: int | None,
        context_messages: int,
        limit: int | None,
    ) -> MessageWindow:
        """Center a slice or page forward from an explicit offset."""
        start = _index(message_start, "message_start")
        if around_message is None:
            end = (
                _index(message_end, "message_end") if message_end is not None else size
            )
            if message_end is not None and end < start:
                raise ValueError("message_end must not precede message_start")
            return cls(start, min(size, end, start + bounded_limit(limit)))
        if start or message_end is not None:
            raise ValueError("around_message cannot be combined with a range")
        anchor = _index(around_message, "around_message")
        if anchor >= size:
            raise ValueError("around_message is outside the saved transcript")
        radius = min(_index(context_messages, "context_messages"), _MAX_RADIUS)
        width = min(2 * radius + 1, bounded_limit(limit, _PAGE_SIZE))
        start = max(0, anchor - radius, anchor - (width - 1) // 2)
        end = min(size, start + width, anchor + radius + 1)
        return cls(max(0, anchor - radius, end - width), end)
