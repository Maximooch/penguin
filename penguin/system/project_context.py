"""Select small, attributed project excerpts from the latest user request."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from penguin.llm.contracts import stable_payload_hash
from penguin.security.approval_owner import approval_owner
from penguin.system.context_messages import message_tokens
from penguin.system.execution_context import get_current_execution_context
from penguin.system.state import Message, MessageCategory

if TYPE_CHECKING:
    from collections.abc import Iterator

    from penguin.config_context import ContextPolicy
    from penguin.system.context_loader import ContextDocument, ContextFiles
    from penguin.system.context_window import ContextWindowManager
    from penguin.system.state import Session

__all__ = ["ProjectReferences", "available_reference_tokens", "reference_input"]
logger = logging.getLogger(__name__)
_WORD = re.compile(r"[^\W_]{3,}", re.UNICODE)
_STOP = frozenset(
    "the for and from how what please can should are this with that you".split()
)
_SECTION_CHARS = 1200
_MAX_CANDIDATES = 64
_MAX_RETRIEVAL_CHARS = 1024 * 1024


def _terms(text: str) -> set[str]:
    return {token.casefold() for token in _WORD.findall(text)} - _STOP


def available_reference_tokens(session: Session, window: ContextWindowManager) -> int:
    """Reserve the exact wrapped cost of explicit context and protected rows."""
    manual = fixed = 0
    for row in session.messages:
        if row.category not in {MessageCategory.CONTEXT, MessageCategory.SYSTEM} and (
            row.id not in window.protected_ids
        ):
            continue
        size = message_tokens(
            row,
            window.estimate_tokens,
            include_framing=window.include_message_framing,
        )
        if row.category is MessageCategory.CONTEXT:
            manual += size
        else:
            fixed += size
    return max(
        0,
        min(
            window.get_budget(MessageCategory.CONTEXT).max_category_tokens - manual,
            window.max_context_window_tokens - manual - fixed,
        ),
    )


def reference_input(session: Session) -> tuple[str, frozenset[str]]:
    """Use only the user's latest request. Tool output cannot redirect retrieval."""

    explicit = frozenset(
        source
        for message in session.messages
        if message.category is MessageCategory.CONTEXT
        and isinstance((source := (message.metadata or {}).get("source")), str)
    )
    for message in reversed(session.messages):
        if message.category is not MessageCategory.DIALOG or message.role != "user":
            continue
        text = message.content
        if isinstance(text, list):
            text = "\n".join(
                part["text"]
                for part in text
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        if isinstance(text, str):
            return text[-8192:], explicit
    return "", explicit


def _sections(text: str) -> Iterator[tuple[int, str]]:
    """Prefer section boundaries and bound single lines of generated text."""

    start = 0
    line = 1
    while start < len(text):
        end = min(start + _SECTION_CHARS, len(text))
        if end < len(text):
            for separator in ("\n#", "\n\n", "\n", " "):
                split = text.rfind(separator, start + 100, end)
                if split != -1:
                    end = split + 1
                    break
        body = text[start:end]
        if body.strip():
            yield line, body.strip()
        line += body.count("\n")
        start = end


@dataclass(frozen=True)
class _Excerpt:
    document: str
    line: int
    text: str = field(repr=False)
    score: int

    def message(self) -> Message:
        return Message(
            role="system",
            content=self.text,
            category=MessageCategory.CONTEXT,
            metadata={
                "type": "project_autoload",
                "source": f"{self.document}#L{self.line}",
            },
        )


def _rank(
    document: ContextDocument,
    terms: set[str],
    *,
    eager: bool,
    instruction: bool,
) -> list[_Excerpt]:
    matches = []
    name_hits = len(terms & _terms(document.source))
    for index, (line, body) in enumerate(_sections(document.text)):
        hits = len(terms & _terms(body))
        anchor = index == 0 and instruction
        if eager or anchor or hits or name_hits or (not terms and index == 0):
            score = 0 if eager else 3 * name_hits + hits + (1000 if anchor else 0)
            matches.append(_Excerpt(document.source, line, body, score))
    return matches


@dataclass
class ProjectReferences:
    """Store only the selected references during the lifetime of a context epoch."""

    scope: tuple[object, ...] = field(repr=False)
    candidates: list[_Excerpt] = field(default_factory=list, repr=False)
    selected: tuple[Message, ...] | None = field(default=None, repr=False)
    provenance: str | None = field(default=None, repr=False)

    @staticmethod
    def identity(
        source: ContextFiles, session_id: str, agent: str
    ) -> tuple[object, ...]:
        """Do not share cached references across a caller, root or agent change."""
        return (
            id(source),
            session_id,
            agent,
            approval_owner(),
            get_current_execution_context(),
        )

    @classmethod
    def retrieve(
        cls,
        source: ContextFiles,
        policy: ContextPolicy,
        scope: tuple[object, ...],
        query: str,
        explicit: frozenset[str],
    ) -> ProjectReferences:
        """Read a bounded candidate set once and use deterministic relevance ties."""
        settings = policy.project_context
        result = cls(scope)
        if (
            settings.retrieval == "off"
            or not settings.max_tokens
            or not settings.autoload_budget
        ):
            return result
        terms = _terms(query)
        scanned = 0
        for document in source.references(instructions=policy.autoload_project_docs):
            if document.source in explicit:
                continue
            scanned += len(document.text)
            if scanned > _MAX_RETRIEVAL_CHARS:
                break
            result.candidates.extend(
                _rank(
                    document,
                    terms,
                    eager=settings.retrieval == "eager",
                    instruction=document.source in ("AGENTS.md", "PENGUIN.md"),
                )
            )
        result.candidates.sort(key=lambda item: item.score, reverse=True)
        del result.candidates[_MAX_CANDIDATES:]
        if policy.summarize.enabled:
            result.provenance = stable_payload_hash(
                [(item.document, item.line, item.text) for item in result.candidates]
            )
        return result

    def project(self, session: Session, window: ContextWindowManager) -> Session:
        """Protect explicit attachments and count the exact wrapped excerpts."""
        if self.selected is None:
            self.selected = self._budget(session, window)
            self.candidates.clear()
        if not self.selected:
            return session
        # CWM evicts older CONTEXT first. Attachments always outrank these rows.
        return replace(session, messages=[*self.selected, *session.messages])

    def _budget(
        self, session: Session, window: ContextWindowManager
    ) -> tuple[Message, ...]:
        if not self.candidates:
            return ()

        def size(row: Message) -> int:
            return message_tokens(
                row,
                window.estimate_tokens,
                include_framing=window.include_message_framing,
            )

        policy = window.policy.project_context
        limit = min(
            policy.max_tokens,
            int(window.max_context_window_tokens * policy.autoload_budget),
            available_reference_tokens(session, window),
        )
        remaining = limit
        rows = []
        for candidate in self.candidates:
            if remaining <= 0:
                break
            row = candidate.message()
            cost = size(row)
            if cost > remaining:
                low, high = 0, len(candidate.text)
                while low < high:
                    middle = (low + high + 1) // 2
                    if (
                        size(replace(row, content=candidate.text[:middle] + "…"))
                        <= remaining
                    ):
                        low = middle
                    else:
                        high = middle - 1
                if low < 16:
                    continue
                row = replace(row, content=candidate.text[:low] + "…")
                cost = size(row)
            if cost <= remaining:
                rows.append(row)
                remaining -= cost
        logger.info(
            "cwm.references excerpts=%d tokens=%d", len(rows), limit - remaining
        )
        return tuple(rows)
