"""Track selected skill context in one conversation without rewriting requests."""

from __future__ import annotations

from dataclasses import dataclass

from penguin.system.state import Message, MessageCategory, Session

__all__ = ["SkillSelection", "replace_activation"]


def _skill_name(row: Message) -> str | None:
    metadata = row.metadata or {}
    name = metadata.get("skill_name")
    if (
        row.category is MessageCategory.CONTEXT
        and metadata.get("type") == "skill_activation"
        and isinstance(name, str)
    ):
        return name
    return None


@dataclass(frozen=True)
class SkillSelection:
    """Only IDs omitted by the most recent model projection of this session."""

    session_key: int = 0
    omitted_ids: frozenset[str] = frozenset()

    @classmethod
    def observe(cls, source: Session, packet: Session) -> SkillSelection:
        if packet.id != source.id:
            return cls()
        activated = {row.id for row in source.messages if _skill_name(row)}
        if not activated:
            return cls()
        activated.difference_update(row.id for row in packet.messages)
        return cls(id(source), frozenset(activated))

    def missing(self, session: Session) -> set[str]:
        """Match only still-present markers, ignoring replacements or deactivations."""
        if id(session) != self.session_key or not self.omitted_ids:
            return set()
        return {
            name
            for row in session.messages
            if row.id in self.omitted_ids and (name := _skill_name(row))
        }


def replace_activation(
    session: Session,
    selection: SkillSelection,
    name: str,
    content: str | None,
) -> tuple[list[Message], str]:
    """Build an update without splitting a pending native tool exchange."""
    existing = [row for row in session.messages if _skill_name(row) == name]
    if content is None and not existing:
        return session.messages, "absent"
    if (
        content is not None
        and len(existing) == 1
        and existing[0].content == content
        and name not in selection.missing(session)
    ):
        return session.messages, "unchanged"
    updated = [row for row in session.messages if _skill_name(row) != name]
    if content is None:
        return updated, "removed"

    # A call can be recorded before its first result, or synthesized while
    # adding one. Leave a trailing assistant and all of its tool results adjacent.
    position = len(updated)
    while position and updated[position - 1].role == "tool":
        position -= 1
    if position and updated[position - 1].role == "assistant":
        position -= 1
    else:
        position = len(updated)
    updated.insert(
        position,
        Message(
            role="user",
            content=content,
            category=MessageCategory.CONTEXT,
            metadata={
                "source": f"skill:{name}",
                "type": "skill_activation",
                "skill_name": name,
                "visibility": "internal",
            },
            agent_id=session.metadata.get("agent_id"),
        ),
    )
    return updated, "reactivated" if existing else "loaded"
