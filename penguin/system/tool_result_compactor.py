"""Deterministic model-facing tool previews. All source rows stay in the session."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.system.state import MessageCategory
from penguin.tools.output_artifacts import output_ref, restore_output_artifact
from penguin.tools.output_handles import (
    current_output_owner,
    get_default_output_handle_store,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from penguin.config_context import ToolOutputPolicy
    from penguin.system.state import Message, Session
    from penguin.tools.output_handles import ToolOutputHandleStore

__all__ = ["ToolResultCompactor"]

_HIGHLIGHT = re.compile(
    r"\b(?:error|failed|failure|fatal|traceback|exception|def|class|function)\b"
    r"|\b[0-9a-f]{7,64}\b|(?:[/\\][\w.-]+)+\.\w+",
    re.IGNORECASE,
)
_OMISSION = "\n[…]\n"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _excerpt(text: str, limit: int) -> str:
    """Keep ends and a few complete diagnostic, path, symbol or hash lines."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit < 3 * len(_OMISSION):
        return text[:limit]
    highlights = []
    remaining = limit // 2
    for line in text.splitlines():
        if len(line) + 1 > remaining or not _HIGHLIGHT.search(line):
            continue
        highlights.append(line)
        remaining -= len(line) + 1
        if len(highlights) == 5 or remaining <= 0:
            break
    middle = "\n".join(highlights)
    separators = 2 if middle else 1
    ends = max(0, limit - len(middle) - separators * len(_OMISSION))
    head = text[: ends // 2]
    tail = text[-(ends - len(head)) :] if ends else ""
    return _OMISSION.join(part for part in (head, middle, tail) if part)


def _allocate(lengths: list[int], budget: int) -> list[int]:
    """Split a hard turn cap equally, redistributing unused space from short rows."""
    limits = [0] * len(lengths)
    for remaining, index in enumerate(
        sorted(range(len(lengths)), key=lengths.__getitem__)
    ):
        amount = min(lengths[index], budget // (len(lengths) - remaining))
        limits[index] = amount
        budget -= amount
    return limits


@dataclass
class _Observation:
    row: Message
    raw: str
    name: str
    digest: str
    stored_ref: str | None
    preview_only: bool
    duplicate: bool = False

    @property
    def call_id(self) -> str:
        return str(self.row.metadata.get("tool_call_id") or self.row.id)


class ToolResultCompactor:
    """Shorten old observations and bound each contiguous batch of tool replies.

    Operate only on detached packet rows. Earlier rows remain frozen on append.
    Retained previews and references never replace the original durable output.
    """

    def __init__(
        self,
        source: Session,
        policy: ToolOutputPolicy,
        counter: Callable[[Any], int],
        *,
        artifact_dir: Path | None = None,
        store: ToolOutputHandleStore | None = None,
    ) -> None:
        self.policy = policy
        self.counter = counter
        self.owner = current_output_owner(source.id)
        self.store = store or get_default_output_handle_store()
        self.artifact_dir = artifact_dir
        self.records = {
            str(record["call_id"]): record
            for record in source.tool_result_records
            if isinstance(record, dict) and record.get("call_id")
        }

    def _observe(self, row: Message) -> _Observation:
        metadata = row.metadata or {}
        name = str(metadata.get("action_type") or metadata.get("name") or "tool")
        record = self.records.get(str(metadata.get("tool_call_id")), {})
        ref = None
        if record.get("truncated") is True:
            ref = restore_output_artifact(
                record,
                directory=self.artifact_dir,
                owner=self.owner,
                store=self.store,
            )
        return _Observation(
            row=row,
            raw=row.content,
            name=name,
            digest=str(record["output_hash"]) if ref else _digest(row.content),
            stored_ref=ref,
            preview_only=bool(record.get("truncated") and not ref),
        )

    def _register(self, text: str, digest: str) -> str:
        ref = output_ref(digest)
        existing = self.store.lookup(ref, owner=self.owner)
        if existing is None or existing.output_hash != digest:
            self.store.register(ref, text, output_hash=digest, owner=self.owner)
        return ref

    def _preview(self, item: _Observation, limit: int, mode: str) -> str:
        if item.name == "read_ref":
            # The request already carries the handle and exact slice arguments.
            # Never wrap a read_ref slice in a nested reference.
            hint = "[Repeat read_ref with a smaller limit for omitted text.]"
        else:
            ref = item.stored_ref or self._register(item.raw, item.digest)
            hint = f"read_ref(handle='{ref}')"
        status = str(item.row.metadata.get("status") or "completed")
        label = f"{item.name[:48]} {status[:24]}"
        if item.duplicate:
            label += " duplicate"
        elif mode == "placeholder":
            label += " omitted"
        if item.preview_only:
            label += " saved preview only"
        summary = f"[{label}, {len(item.raw)} chars, sha256={item.digest[:16]}]"
        if len(summary) + 1 + len(hint) > limit:
            summary = f"[{label}]"
        if len(summary) + 1 + len(hint) > limit:
            summary = ""
        header = f"{summary} {hint}".strip()
        if mode in {"artifact_only", "placeholder"} or item.duplicate:
            return header
        body = _excerpt(item.raw, limit - len(header) - 1)
        return f"{header}\n{body}" if body else header

    def _manifest(self, group: list[_Observation], limit: int) -> None:
        """Use a single ordered recovery reference if individual hints cannot fit."""
        entries = []
        for item in group:
            entry = {"call": item.call_id}
            if item.name == "read_ref":
                entry["repeat"] = "Use the original read_ref arguments."
            elif item.stored_ref:
                entry["ref_id"] = item.stored_ref
            else:
                entry["output"] = item.raw
            entries.append(json.dumps(entry, sort_keys=True, ensure_ascii=False))
        if all(item.name == "read_ref" for item in group):
            hint = "[Repeat read_ref calls individually with smaller limits.]"
        else:
            payload = "\n".join(entries)
            ref = self._register(payload, _digest(payload))
            hint = (
                f"[{len(group)} tool replies in call order. read_ref(handle='{ref}')]"
            )
        remaining = limit - len(hint)
        for index, item in enumerate(group):
            if index == 0:
                item.row.content = hint
            else:
                item.row.content = "[see first]"[
                    : max(0, remaining // (len(group) - index))
                ]
                remaining -= len(item.row.content)
            item.row.metadata["output_shortened"] = True

    def _bound_group(self, group: list[_Observation], recent: bool) -> None:
        mode = "keep" if recent else self.policy.old_result_policy
        hide_text = mode in {"artifact_only", "placeholder"}
        lengths = [max(64 if hide_text else 0, len(item.raw)) for item in group]
        limits = [
            length if mode == "keep" else min(length, self.policy.max_old_result_chars)
            for length in lengths
        ]
        cap = self.policy.max_turn_chars
        if cap is not None and sum(limits) > cap:
            limits = _allocate(limits, cap)
            if any(size < min(length, 64) for size, length in zip(limits, lengths)):
                self._manifest(group, cap)
                return
        for item, limit in zip(group, limits):
            if (
                not hide_text
                and limit == len(item.raw)
                and (
                    mode == "keep"
                    or (mode == "digest" and not item.duplicate)
                    or limit < 64
                )
            ):
                continue
            item.row.content = self._preview(item, limit, mode)[:limit]
            item.row.metadata["output_shortened"] = True

    def apply(self, messages: list[Message], *, historical: bool) -> frozenset[str]:
        """Bound model-facing rows and return the recent soft-budget exceptions."""
        groups: list[list[_Observation]] = []
        current: list[_Observation] = []
        kept = []
        recent_ids = set()
        for row in messages:
            metadata = row.metadata or {}
            if row.role == "assistant" and row.content in (
                "",
                "[Empty response from model]",
            ):
                if metadata.get("tool_calls"):
                    row.content = ""
                elif row.content or metadata.get("tool_only_turn"):
                    continue
            kept.append(row)
            if row.role == "tool" and isinstance(row.content, str):
                if not current:
                    groups.append(current)
                current.append(self._observe(row))
            else:
                current = []
                if (
                    row.category is MessageCategory.SYSTEM_OUTPUT
                    and metadata.get("type") == "tool_image_artifact"
                    and not metadata.get("image_replaced")
                ):
                    recent_ids.add(row.id)
        messages[:] = kept

        # Protect complete recent batches by token cost, never by a fixed count.
        recent_tokens = 0
        protected = self.policy.protect_recent_tokens
        seen = set()
        for group in reversed(groups):
            cost = sum(self.counter(item.raw) for item in group)
            recent = not historical or (
                protected > 0 and recent_tokens + cost <= protected
            )
            recent_tokens += cost
            if recent:
                recent_ids.update(item.row.id for item in group)
            for item in reversed(group):
                item.duplicate = not recent and item.digest in seen
                seen.add(item.digest)
        # Register newest results last so they survive bounded-store eviction.
        for group in groups:
            self._bound_group(group, group[0].row.id in recent_ids)
        return frozenset(recent_ids)
