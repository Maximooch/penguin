"""Elastic multi-core execution over a single Penguin agent body.

Instead of a static hierarchy of persona-based subagents, a single Penguin
agent behaves like an elastic P-core / E-core CPU hivemind:

- Starts on **1 core** (``C0``) for low-overhead serial work.
- **Scales up** to interchangeable ephemeral cores (``C1..CN``) on demand
  across compute tiers (``L0`` reflex, ``L1`` decision, ``L2`` motor/flash,
  ``L3`` prefrontal/frontier) for parallel tool waves, eager mid-stream reads,
  DAG waves, watchdog monitoring, and opt-in speculative/executive pulses.
- **Scales back down** to 1 core as soon as the burst completes.

All cores share:
- One ``SharedBlackboard`` (versioned, TTL-decaying, provenance-tagged working
  memory kept separate from ``Session.messages`` so KV prompt caching stays
  intact).
- One ``ResourceArbiter`` (``READ_ONLY`` / ``SCOPED_WRITE`` / ``EXCLUSIVE_BODY``).
- One ``SpeculativePatchBuffer`` (copy-on-write staging with conflict detection
  and write-triggered blackboard path invalidation).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Literal, Optional
import uuid

from penguin.llm.stream_handler import MultiStreamMux
from penguin.llm.tool_call_accumulator import ToolCallAccumulator
from penguin.tools.arbiter import (
    ResourceArbiter,
    ToolConcurrencyClass,
    classify_tool_concurrency,
    execute_tool_calls_concurrent,
)
from penguin.tools.runtime import (
    ToolCall,
    ToolExecutionPolicy,
    ToolExecutor,
    ToolResult,
)

__all__ = [
    "BlackboardDelta",
    "BlackboardEntry",
    "BlackboardEvent",
    "CoreRole",
    "CoreTier",
    "ElasticCore",
    "ElasticCoreScheduler",
    "ElasticMetrics",
    "ElasticPolicy",
    "ElasticWaveTracker",
    "SharedBlackboard",
    "SpeculativeDraft",
    "SpeculativePatchBuffer",
    "StagedPatch",
    "SteeringNote",
    "StreamTurnChunk",
    "WatchdogVerdict",
    "clear_session_blackboard",
    "clear_session_elastic_emitter",
    "clear_session_patch_buffer",
    "elastic_cores_enabled",
    "elastic_llm_cores_enabled",
    "get_session_blackboard",
    "get_session_elastic_emitter",
    "get_session_patch_buffer",
    "set_session_elastic_emitter",
]

logger = logging.getLogger(__name__)

CoreTier = Literal["L0", "L1", "L2", "L3"]
ElasticEventCallback = Callable[[str, dict[str, Any]], Awaitable[None] | None]


def elastic_cores_enabled() -> bool:
    """Return True when Elastic Core scheduling + live wave telemetry is enabled."""
    raw = os.getenv("PENGUIN_ELASTIC_CORES")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    from penguin.core_runtime.elastic_governor import resolve_elastic_config

    return bool(resolve_elastic_config().enabled)


def elastic_llm_cores_enabled() -> bool:
    """Return True when opt-in Phase B extra LLM cores are enabled."""
    raw = os.getenv("PENGUIN_ELASTIC_LLM_CORES")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    from penguin.core_runtime.elastic_governor import resolve_elastic_config

    return bool(resolve_elastic_config().llm_cores_enabled)


class CoreRole(str, Enum):
    """Optional internal wake-trigger tag (backward compatibility alias).

    Production cores are interchangeable P-core / E-core compute units
    identified by ``core_id`` and ``tier`` rather than fixed personas.
    """

    PRIMARY = "primary"
    WATCHDOG = "watchdog"
    SPECULATIVE = "speculative"
    EXECUTIVE = "executive"


@dataclass(frozen=True)
class ElasticCore:
    """Snapshot of one interchangeable compute core inside an elastic wave."""

    core_id: str
    tier: CoreTier = "L2"
    activity: str = ""
    status: Literal["running", "waiting", "done", "aborted"] = "running"
    lock_class: str = "read_only"
    lock_scope: str = ""
    started_at_ms: float = 0.0
    elapsed_ms: float = 0.0
    eager: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "core_id": self.core_id,
            "tier": self.tier,
            "activity": self.activity,
            "status": self.status,
            "lock_class": self.lock_class,
            "lock_scope": self.lock_scope,
            "started_at_ms": round(self.started_at_ms, 2),
            "elapsed_ms": round(self.elapsed_ms, 2),
            "eager": self.eager,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ElasticPolicy:
    """Scaling and concurrency policy for ``ElasticCoreScheduler``."""

    max_cores: int = 4
    eager_read_only: bool = True
    concurrent_tool_batches: bool = True
    watchdog_enabled: bool = True
    speculative_enabled: bool = True
    executive_enabled: bool = True
    stall_threshold_ms: float = 40.0
    executive_burst_threshold: int = 3
    max_tool_concurrency: int = 8


@dataclass(frozen=True)
class BlackboardEntry:
    """One provenance-tagged, TTL-bounded entry on ``SharedBlackboard``.

    ``verified=True`` is reserved for deterministic L0/tool observations
    (file reads, exit codes, watchdog aborts, ``read_ref`` handles).
    ``verified=False`` marks LLM-inferred hypotheses to prevent memory poisoning.
    """

    key: str
    value: Any
    revision: int
    core_id: str
    tier: CoreTier = "L2"
    confidence: float = 1.0
    verified: bool = True
    ttl_seconds: Optional[float] = 300.0
    created_at: float = field(default_factory=time.monotonic)
    handle_id: Optional[str] = None

    def is_expired(self, now: Optional[float] = None) -> bool:
        if self.ttl_seconds is None:
            return False
        current = time.monotonic() if now is None else now
        return (current - self.created_at) >= self.ttl_seconds

    def ttl_remaining_ms(self, now: Optional[float] = None) -> Optional[float]:
        if self.ttl_seconds is None:
            return None
        current = time.monotonic() if now is None else now
        return max(0.0, (self.ttl_seconds - (current - self.created_at)) * 1000.0)

    def preview(self, max_chars: int = 200) -> str:
        text = str(self.value)
        if len(text) <= max_chars:
            return text
        return f"{text[:max_chars]}..."

    def to_dict(self, now: Optional[float] = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "key": self.key,
            "value_preview": self.preview(),
            "revision": self.revision,
            "core_id": self.core_id,
            "tier": self.tier,
            "confidence": round(self.confidence, 3),
            "verified": self.verified,
        }
        rem = self.ttl_remaining_ms(now)
        if rem is not None:
            payload["ttl_remaining_ms"] = round(rem, 1)
        if self.handle_id:
            payload["handle_id"] = self.handle_id
        return payload


@dataclass(frozen=True)
class BlackboardEvent:
    """Compact structured event posted to the shared blackboard."""

    revision: int
    timestamp_ms: float
    core_id: str
    kind: str
    summary: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SteeringNote:
    """Non-blocking guidance posted onto the shared blackboard."""

    revision: int
    core_id: str
    note: str
    priority: str = "normal"


@dataclass(frozen=True)
class BlackboardDelta:
    """Incremental view of blackboard updates since a core's last revision."""

    from_revision: int
    to_revision: int
    new_facts: dict[str, Any]
    new_steering_notes: list[SteeringNote]
    new_events: list[BlackboardEvent]
    new_entries: dict[str, BlackboardEntry] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not (self.new_facts or self.new_steering_notes or self.new_events)

    def format_for_prompt(
        self,
        *,
        max_items: int = 8,
        max_chars: int = 600,
        staged_patches: Optional[Sequence["StagedPatch"]] = None,
        high_signal_only: bool = False,
    ) -> str:
        """Render a compact, KV-cache-safe tail note for turn-boundary injection."""
        entries_items = list(self.new_entries.items())
        if high_signal_only:
            entries_items = [
                (k, e)
                for k, e in entries_items
                if (
                    not e.verified
                    or e.core_id.startswith("E")
                    or k.startswith(
                        ("watchdog:", "ecore:", "prefetch:", "fanout:", "diagnosis:", "patch:")
                    )
                )
            ]
        invalidated_events = [
            ev for ev in self.new_events if ev.kind == "path_invalidated"
        ]
        patches = list(staged_patches or [])
        if not (entries_items or self.new_steering_notes or patches or (invalidated_events and not high_signal_only)):
            return ""
        lines: list[str] = [
            f"[SharedBlackboard delta rev {self.from_revision}->{self.to_revision}]"
        ]
        for note in self.new_steering_notes[:4]:
            lines.append(f"- steering[{note.priority}] ({note.core_id}): {note.note}")
        for key, entry in entries_items[:max_items]:
            tag = "verified" if entry.verified else f"hypothesis:{entry.confidence:.2f}"
            handle = f" ref={entry.handle_id}" if entry.handle_id else ""
            lines.append(
                f"- {key} ({tag}, {entry.core_id}/{entry.tier}{handle}): {entry.preview(120)}"
            )
        for patch in patches[:3]:
            lines.append(
                f"- staged_patch id={patch.patch_id} path={patch.path} "
                f"precond_rev={patch.precondition_revision} author={patch.author_core} "
                f"(use apply_speculative_patch to commit or discard)"
            )
        rendered = "\n".join(lines)
        if max_chars > 0 and len(rendered) > max_chars:
            return rendered[: max(0, max_chars - 3)].rstrip() + "..."
        return rendered


class SharedBlackboard:
    """Versioned, TTL-bounded, provenance-tagged working memory for one session.

    Deliberately separate from ``Session.messages`` so concurrent cores never
    mutate each other's provider message histories or invalidate KV caches.
    """

    def __init__(
        self,
        *,
        session_id: str = "",
        max_events: int = 256,
        default_ttl_seconds: Optional[float] = 300.0,
    ) -> None:
        self.session_id = session_id
        self._lock = asyncio.Lock()
        self._revision: int = 0
        self._entries: dict[str, BlackboardEntry] = {}
        self._steering_notes: list[SteeringNote] = []
        self._events: list[BlackboardEvent] = []
        self._consumer_revisions: dict[str, int] = {}
        self._subscribers: list[Callable[[str, dict[str, Any]], Any]] = []
        self._max_events = max_events
        self._default_ttl_seconds = default_ttl_seconds
        self._t0 = time.perf_counter()

    @property
    def revision(self) -> int:
        """Current monotonically increasing blackboard revision."""
        return self._revision

    def subscribe(self, callback: Callable[[str, dict[str, Any]], Any]) -> None:
        """Register a non-blocking observer notified on blackboard mutations."""
        if callback not in self._subscribers:
            self._subscribers.append(callback)

    def unsubscribe(self, callback: Callable[[str, dict[str, Any]], Any]) -> None:
        """Remove a previously registered observer."""
        if callback in self._subscribers:
            self._subscribers.remove(callback)

    def _notify_subscribers(self, event_type: str, payload: dict[str, Any]) -> None:
        for cb in list(self._subscribers):
            try:
                res = cb(event_type, payload)
                if asyncio.iscoroutine(res):
                    try:
                        asyncio.get_running_loop().create_task(res)
                    except RuntimeError:
                        res.close()
            except Exception:
                logger.debug("Blackboard subscriber failed", exc_info=True)

    def _evict_expired_locked(self, now: Optional[float] = None) -> int:
        current = time.monotonic() if now is None else now
        expired_keys = [
            key
            for key, entry in self._entries.items()
            if entry.is_expired(current)
        ]
        for key in expired_keys:
            self._entries.pop(key, None)
        return len(expired_keys)

    async def set_fact(
        self,
        core_id: str,
        key: str,
        value: Any,
        *,
        tier: CoreTier = "L2",
        confidence: float = 1.0,
        verified: bool = True,
        ttl_seconds: Optional[float] = None,
        handle_id: Optional[str] = None,
    ) -> int:
        """Record or update a provenance-tagged shared fact and return revision."""
        effective_ttl = (
            self._default_ttl_seconds if ttl_seconds is None else ttl_seconds
        )
        # Keep payloads compact: clip giant raw strings unless stored by handle.
        stored_value = value
        if isinstance(value, str) and len(value) > 512:
            stored_value = f"{value[:512]}... ({len(value)} chars)"
        async with self._lock:
            self._evict_expired_locked()
            self._revision += 1
            entry = BlackboardEntry(
                key=key,
                value=stored_value,
                revision=self._revision,
                core_id=core_id,
                tier=tier,
                confidence=max(0.0, min(1.0, float(confidence))),
                verified=bool(verified),
                ttl_seconds=effective_ttl,
                handle_id=handle_id,
            )
            self._entries[key] = entry
            self._append_event_locked(
                core_id=core_id,
                kind="fact",
                summary=f"{key} updated",
                metadata={
                    "key": key,
                    "verified": entry.verified,
                    "tier": entry.tier,
                    "handle_id": entry.handle_id,
                },
            )
            payload = {"sessionID": self.session_id, **entry.to_dict()}
            rev = self._revision
        self._notify_subscribers("elastic.blackboard.updated", payload)
        return rev

    async def get_entry(self, key: str) -> Optional[BlackboardEntry]:
        """Return a live (non-expired) ``BlackboardEntry`` for ``key``."""
        async with self._lock:
            self._evict_expired_locked()
            return self._entries.get(key)

    async def invalidate_prefix(
        self, prefix: str, *, core_id: str = "arbiter"
    ) -> list[str]:
        """Remove all facts starting with ``prefix`` (e.g. after a file write)."""
        removed: list[str] = []
        async with self._lock:
            for key in list(self._entries):
                if key.startswith(prefix):
                    self._entries.pop(key, None)
                    removed.append(key)
            if removed:
                self._revision += 1
                self._append_event_locked(
                    core_id=core_id,
                    kind="invalidate",
                    summary=f"invalidated {len(removed)} key(s) under {prefix}",
                    metadata={"prefix": prefix, "keys": removed},
                )
        if removed:
            self._notify_subscribers(
                "elastic.blackboard.updated",
                {
                    "sessionID": self.session_id,
                    "key": prefix,
                    "invalidated": removed,
                    "core_id": core_id,
                    "revision": self._revision,
                },
            )
        return removed

    async def invalidate_path(
        self, path: str, *, core_id: str = "arbiter"
    ) -> list[str]:
        """Invalidate cached file facts associated with ``path`` after mutation."""
        cleaned = str(path or "").strip()
        if not cleaned:
            return []
        try:
            normalized = str(Path(cleaned).expanduser().resolve())
        except Exception:
            normalized = cleaned
        base = Path(cleaned).name
        removed: list[str] = []
        for candidate in {f"file:{cleaned}", f"file:{normalized}", f"file:{base}"}:
            removed.extend(await self.invalidate_prefix(candidate, core_id=core_id))
        return removed

    async def add_steering_note(
        self,
        core_id: str,
        note: str,
        *,
        priority: str = "normal",
    ) -> SteeringNote:
        """Append a non-blocking steering note onto the blackboard."""
        async with self._lock:
            self._revision += 1
            item = SteeringNote(
                revision=self._revision,
                core_id=core_id,
                note=note,
                priority=priority,
            )
            self._steering_notes.append(item)
            self._append_event_locked(
                core_id=core_id,
                kind="steering",
                summary=note,
                metadata={"priority": priority},
            )
        self._notify_subscribers(
            "elastic.blackboard.updated",
            {
                "sessionID": self.session_id,
                "key": f"steering:{item.revision}",
                "value_preview": note[:200],
                "core_id": core_id,
                "priority": priority,
                "verified": False,
                "revision": item.revision,
            },
        )
        return item

    async def record_event(
        self,
        core_id: str,
        kind: str,
        summary: str,
        *,
        metadata: Optional[dict[str, Any]] = None,
    ) -> BlackboardEvent:
        """Record a lifecycle or tool event on the shared blackboard."""
        async with self._lock:
            self._revision += 1
            return self._append_event_locked(
                core_id=core_id,
                kind=kind,
                summary=summary,
                metadata=metadata or {},
            )

    def _append_event_locked(
        self,
        *,
        core_id: str,
        kind: str,
        summary: str,
        metadata: dict[str, Any],
    ) -> BlackboardEvent:
        event = BlackboardEvent(
            revision=self._revision,
            timestamp_ms=(time.perf_counter() - self._t0) * 1000.0,
            core_id=core_id,
            kind=kind,
            summary=summary,
            metadata=metadata,
        )
        self._events.append(event)
        if len(self._events) > self._max_events:
            self._events = self._events[-self._max_events :]
        return event

    async def delta_since(
        self, since_revision: int, *, verified_only: bool = False
    ) -> BlackboardDelta:
        """Return only non-expired facts, notes, and events newer than ``since_revision``."""
        async with self._lock:
            self._evict_expired_locked()
            new_entries = {
                key: entry
                for key, entry in self._entries.items()
                if entry.revision > since_revision
                and (not verified_only or entry.verified)
            }
            new_facts = {key: entry.value for key, entry in new_entries.items()}
            new_notes = [
                note
                for note in self._steering_notes
                if note.revision > since_revision
            ]
            new_events = [
                ev for ev in self._events if ev.revision > since_revision
            ]
            return BlackboardDelta(
                from_revision=since_revision,
                to_revision=self._revision,
                new_facts=new_facts,
                new_steering_notes=new_notes,
                new_events=new_events,
                new_entries=new_entries,
            )

    async def consume_tail_delta_for_prompt(
        self,
        consumer_id: str = "C0",
        *,
        patch_buffer: Optional["SpeculativePatchBuffer"] = None,
        max_items: int = 6,
        max_chars: int = 600,
        high_signal_only: bool = True,
    ) -> str:
        """Atomically read unread high-signal blackboard updates and advance cursor.

        Designed for KV-cache-safe tail injection onto the newest tool result
        at a turn boundary so earlier prefix messages are never modified.
        """
        async with self._lock:
            since_rev = self._consumer_revisions.get(consumer_id, 0)
            self._evict_expired_locked()
            new_entries = {
                key: entry
                for key, entry in self._entries.items()
                if entry.revision > since_rev
            }
            new_facts = {key: entry.value for key, entry in new_entries.items()}
            new_notes = [
                note for note in self._steering_notes if note.revision > since_rev
            ]
            new_events = [ev for ev in self._events if ev.revision > since_rev]
            delta = BlackboardDelta(
                from_revision=since_rev,
                to_revision=self._revision,
                new_facts=new_facts,
                new_steering_notes=new_notes,
                new_events=new_events,
                new_entries=new_entries,
            )
            self._consumer_revisions[consumer_id] = self._revision

        staged = patch_buffer.list_staged() if patch_buffer is not None else []
        if delta.is_empty and not staged:
            return ""
        return delta.format_for_prompt(
            max_items=max_items,
            max_chars=max_chars,
            staged_patches=staged,
            high_signal_only=high_signal_only,
        )

    async def recent_events(self, limit: int = 20) -> list[BlackboardEvent]:
        """Return the most recent blackboard events."""
        async with self._lock:
            return list(self._events[-limit:])

    async def snapshot(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return live non-expired entries ordered newest-first."""
        now = time.monotonic()
        async with self._lock:
            self._evict_expired_locked(now)
            entries = sorted(
                self._entries.values(), key=lambda e: -e.revision
            )[:limit]
            return [entry.to_dict(now) for entry in entries]


_SESSION_BLACKBOARDS_LOCK = threading.Lock()
_SESSION_BLACKBOARDS: dict[str, SharedBlackboard] = {}
_SESSION_PATCH_BUFFERS: dict[str, "SpeculativePatchBuffer"] = {}
_SESSION_ELASTIC_EMITTERS: dict[
    str, tuple[Optional[asyncio.AbstractEventLoop], ElasticEventCallback]
] = {}


def set_session_elastic_emitter(
    session_id: str,
    emit_event: Optional[ElasticEventCallback],
    *,
    loop: Optional[asyncio.AbstractEventLoop] = None,
) -> None:
    """Bind the active loop-safe ``elastic.*`` UI emitter for ``session_id``."""
    key = str(session_id or "default").strip() or "default"
    with _SESSION_BLACKBOARDS_LOCK:
        if emit_event is None:
            _SESSION_ELASTIC_EMITTERS.pop(key, None)
            return
        resolved_loop = loop
        if resolved_loop is None:
            try:
                resolved_loop = asyncio.get_running_loop()
            except RuntimeError:
                resolved_loop = None
        _SESSION_ELASTIC_EMITTERS[key] = (resolved_loop, emit_event)


def get_session_elastic_emitter(
    session_id: str,
) -> Optional[tuple[Optional[asyncio.AbstractEventLoop], ElasticEventCallback]]:
    """Return the bound ``(loop, emit_callback)`` for ``session_id``, if any."""
    key = str(session_id or "default").strip() or "default"
    with _SESSION_BLACKBOARDS_LOCK:
        return _SESSION_ELASTIC_EMITTERS.get(key)


def clear_session_elastic_emitter(session_id: str) -> None:
    """Remove any bound ``elastic.*`` UI emitter for ``session_id``."""
    key = str(session_id or "default").strip() or "default"
    with _SESSION_BLACKBOARDS_LOCK:
        _SESSION_ELASTIC_EMITTERS.pop(key, None)


def get_session_blackboard(session_id: str) -> SharedBlackboard:
    """Return the 1-to-1 in-memory ``SharedBlackboard`` for ``session_id``."""
    key = str(session_id or "default").strip() or "default"
    with _SESSION_BLACKBOARDS_LOCK:
        board = _SESSION_BLACKBOARDS.get(key)
        if board is None:
            board = SharedBlackboard(session_id=key)
            _SESSION_BLACKBOARDS[key] = board
        return board


def clear_session_blackboard(session_id: str) -> None:
    """Drop the in-memory ``SharedBlackboard`` for ``session_id``."""
    key = str(session_id or "default").strip() or "default"
    with _SESSION_BLACKBOARDS_LOCK:
        _SESSION_BLACKBOARDS.pop(key, None)
        _SESSION_PATCH_BUFFERS.pop(key, None)


def get_session_patch_buffer(session_id: str) -> "SpeculativePatchBuffer":
    """Return the 1-to-1 ``SpeculativePatchBuffer`` bound to ``session_id``."""
    key = str(session_id or "default").strip() or "default"
    board = get_session_blackboard(key)
    with _SESSION_BLACKBOARDS_LOCK:
        buf = _SESSION_PATCH_BUFFERS.get(key)
        if buf is None:
            buf = SpeculativePatchBuffer(blackboard=board)
            _SESSION_PATCH_BUFFERS[key] = buf
        return buf


def clear_session_patch_buffer(session_id: str) -> None:
    """Drop the in-memory ``SpeculativePatchBuffer`` for ``session_id``."""
    key = str(session_id or "default").strip() or "default"
    with _SESSION_BLACKBOARDS_LOCK:
        _SESSION_PATCH_BUFFERS.pop(key, None)


@dataclass(frozen=True)
class StagedPatch:
    """A single speculative mutation held off-disk until validated."""

    patch_id: str
    path: str
    content: str
    precondition_revision: int
    author_core: str = "C0"
    tokens_spent: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


class SpeculativePatchBuffer:
    """Copy-on-write staging buffer with conflict detection and rollback.

    Prevents speculative cores from mutating the workspace until their
    precondition holds, rejects overlapping staged writes to the same file,
    and invalidates stale blackboard file facts on commit.
    """

    def __init__(self, *, blackboard: Optional[SharedBlackboard] = None) -> None:
        self._blackboard = blackboard
        self._staged: dict[str, StagedPatch] = {}
        self.committed: list[StagedPatch] = []
        self.rolled_back: list[tuple[StagedPatch, str]] = []

    def has_conflict(self, path: str, *, exclude_patch_id: Optional[str] = None) -> bool:
        """Return True if another staged patch already targets ``path``."""
        norm = str(Path(path).expanduser())
        for pid, patch in self._staged.items():
            if pid == exclude_patch_id:
                continue
            if str(Path(patch.path).expanduser()) == norm:
                return True
        return False

    def stage(self, patch: StagedPatch, *, reject_on_conflict: bool = False) -> bool:
        """Stage a speculative patch in memory.

        Returns False and records a rollback when ``reject_on_conflict`` is True
        and another staged patch already targets the same file.
        """
        if reject_on_conflict and self.has_conflict(patch.path, exclude_patch_id=patch.patch_id):
            self.rolled_back.append((patch, "path_conflict"))
            return False
        self._staged[patch.patch_id] = patch
        return True

    def commit(
        self,
        patch_id: str,
        *,
        apply_fn: Optional[Callable[[StagedPatch], None]] = None,
    ) -> Optional[StagedPatch]:
        """Commit a staged patch to the workspace and return it."""
        patch = self._staged.pop(patch_id, None)
        if patch is None:
            return None
        if apply_fn is not None:
            apply_fn(patch)
        self.committed.append(patch)
        if self._blackboard is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(
                    self._blackboard.invalidate_path(
                        patch.path, core_id=patch.author_core
                    )
                )
            except RuntimeError:
                pass
        return patch

    def rollback(self, patch_id: str, reason: str) -> Optional[StagedPatch]:
        """Discard a staged patch and record why it missed."""
        patch = self._staged.pop(patch_id, None)
        if patch is None:
            return None
        self.rolled_back.append((patch, reason))
        return patch

    def rollback_for_path(
        self, path: str, reason: str = "concurrent_write_conflict"
    ) -> list[StagedPatch]:
        """Auto-rollback all staged patches targeting ``path`` after a concurrent write."""
        norm = str(Path(path).expanduser())
        conflicting = [
            pid
            for pid, patch in list(self._staged.items())
            if str(Path(patch.path).expanduser()) == norm
        ]
        removed: list[StagedPatch] = []
        for pid in conflicting:
            rolled = self.rollback(pid, reason=reason)
            if rolled is not None:
                removed.append(rolled)
        return removed

    def get(self, patch_id: str) -> Optional[StagedPatch]:
        """Return a staged patch by ID without removing it."""
        return self._staged.get(patch_id)

    def list_staged(self) -> list[StagedPatch]:
        """Return all currently staged (uncommitted) speculative patches."""
        return list(self._staged.values())

    @property
    def pending_count(self) -> int:
        return len(self._staged)


@dataclass
class ElasticMetrics:
    """Performance, elasticity, and cost metrics for one run."""

    wall_clock_ms: float = 0.0
    time_to_first_action_ms: Optional[float] = None
    total_actions: int = 0
    actions_per_second: float = 0.0
    peak_active_cores: int = 1
    mean_active_cores: float = 1.0
    eager_dispatched_calls: int = 0
    eager_pipeline_saved_ms: float = 0.0
    watchdog_invocations: int = 0
    watchdog_early_cancels: int = 0
    watchdog_saved_ms: float = 0.0
    speculative_attempts: int = 0
    speculative_hits: int = 0
    speculative_misses: int = 0
    wasted_tokens: int = 0
    executive_invocations: int = 0
    steering_notes_posted: int = 0
    lock_contention_ms: float = 0.0
    kv_cache_hits: int = 0
    kv_cache_invalidations: int = 0
    core_timeline: list[tuple[float, int, str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class StreamTurnChunk:
    """One streamed delta from a provider turn (text or tool-call fragment)."""

    text: str = ""
    tool_open: Optional[dict[str, Any]] = None
    tool_arg_delta: Optional[tuple[Any, str]] = None
    tool_close: Optional[dict[str, Any]] = None


@dataclass(frozen=True)
class WatchdogVerdict:
    """Decision emitted when inspecting live tool output."""

    should_cancel: bool
    reason: str = ""
    tokens_spent: int = 0


@dataclass(frozen=True)
class SpeculativeDraft:
    """Output of a speculative core drafting ahead during a stall."""

    patch_id: str
    path: str
    content: str
    tokens_spent: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


WatchdogFn = Callable[[str, Sequence[str]], Awaitable[WatchdogVerdict]]
SpeculativeFn = Callable[
    [SharedBlackboard, ToolCall], Awaitable[Optional[SpeculativeDraft]]
]
ExecutiveFn = Callable[[Sequence[BlackboardEvent]], Awaitable[Optional[str]]]


def _tier_for_tool(tool_name: str, lock_class: ToolConcurrencyClass, eager: bool) -> CoreTier:
    if tool_name in {"run_tool_dag", "read_ref", "tool_search"}:
        return "L0"
    if lock_class == ToolConcurrencyClass.READ_ONLY:
        return "L1" if eager else "L2"
    return "L2"


class ElasticWaveTracker:
    """Tracks one live ``1 -> N -> 1`` elastic wave and emits ``elastic.*`` events.

    Wired into ``execute_pending_tool_calls`` and ``execute_tool_dag`` when
    ``PENGUIN_ELASTIC_CORES=true`` so the TUI Breathing Wave card lights up on
    every parallel wave, eager mid-stream read, DAG wave, and L0 watchdog abort.
    """

    def __init__(
        self,
        *,
        session_id: str,
        emit_event: Optional[ElasticEventCallback] = None,
        blackboard: Optional[SharedBlackboard] = None,
        wave_id: Optional[str] = None,
        label: str = "Elastic Wave",
    ) -> None:
        self.session_id = session_id
        self.wave_id = wave_id or f"wave_{uuid.uuid4().hex[:8]}"
        self.label = label
        self._emit_event = emit_event
        self.blackboard = blackboard or get_session_blackboard(session_id)
        self._t0 = time.perf_counter()
        self._cores: dict[str, ElasticCore] = {}
        self._peak_cores = 1
        self._started = False

    def _elapsed_ms(self) -> float:
        return (time.perf_counter() - self._t0) * 1000.0

    async def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._emit_event is None:
            return
        body = {"sessionID": self.session_id, "wave_id": self.wave_id, **payload}
        try:
            res = self._emit_event(event_type, body)
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            logger.debug("Elastic event emit failed (%s)", event_type, exc_info=True)

    async def start_wave(self, planned_count: int) -> None:
        if self._started:
            return
        self._started = True
        self._peak_cores = max(1, planned_count)
        await self._emit(
            "elastic.wave.started",
            {
                "label": self.label,
                "core_count": max(1, planned_count),
                "peak_cores": self._peak_cores,
                "elapsed_ms": round(self._elapsed_ms(), 2),
            },
        )

    async def core_started(
        self,
        index: int,
        tool_name: str,
        arguments: Any,
        *,
        eager: bool = False,
        tier: Optional[CoreTier] = None,
        core_id_override: Optional[str] = None,
        lock_class_override: Optional[str] = None,
    ) -> str:
        tier_class, scope = classify_tool_concurrency(tool_name, arguments)
        core_id = core_id_override or f"C{index}"
        resolved_tier = tier or _tier_for_tool(tool_name, tier_class, eager)
        resolved_lock = lock_class_override or tier_class.value
        core = ElasticCore(
            core_id=core_id,
            tier=resolved_tier,
            activity=tool_name,
            status="running",
            lock_class=resolved_lock,
            lock_scope=str(scope or ""),
            started_at_ms=self._elapsed_ms(),
            elapsed_ms=0.0,
            eager=eager,
        )
        self._cores[core_id] = core
        active_now = sum(1 for c in self._cores.values() if c.status == "running")
        self._peak_cores = max(self._peak_cores, active_now)
        await self._emit("elastic.core.updated", core.to_dict())
        await self._emit_arbiter_state()
        return core_id

    async def core_finished(
        self,
        core_id: str,
        *,
        status: Literal["done", "aborted"] = "done",
        elapsed_ms: Optional[float] = None,
        detail: str = "",
        mutated_path: Optional[str] = None,
        fact_key: Optional[str] = None,
        fact_value: Any = None,
        handle_id: Optional[str] = None,
    ) -> None:
        existing = self._cores.get(core_id)
        if existing is None:
            return
        dur = (
            elapsed_ms
            if elapsed_ms is not None
            else max(0.0, self._elapsed_ms() - existing.started_at_ms)
        )
        updated = ElasticCore(
            core_id=existing.core_id,
            tier=existing.tier,
            activity=existing.activity,
            status=status,
            lock_class=existing.lock_class,
            lock_scope=existing.lock_scope,
            started_at_ms=existing.started_at_ms,
            elapsed_ms=dur,
            eager=existing.eager,
            detail=detail[:120],
        )
        self._cores[core_id] = updated
        if mutated_path:
            await self.blackboard.invalidate_path(mutated_path, core_id=core_id)
            get_session_patch_buffer(self.session_id).rollback_for_path(
                mutated_path, reason=f"mutated_by_{core_id}"
            )
        if fact_key is not None:
            await self.blackboard.set_fact(
                core_id,
                fact_key,
                fact_value,
                tier=existing.tier,
                verified=True,
                handle_id=handle_id,
            )
        await self._emit("elastic.core.updated", updated.to_dict())
        await self._emit_arbiter_state()

    async def _emit_arbiter_state(self) -> None:
        running = [c for c in self._cores.values() if c.status == "running"]
        read_n = sum(1 for c in running if c.lock_class == "read_only")
        write_scopes = [
            c.lock_scope or c.activity
            for c in running
            if c.lock_class == "scoped_write"
        ]
        excl = any(c.lock_class == "exclusive_body" for c in running)
        await self._emit(
            "elastic.arbiter.state",
            {
                "read_count": read_n,
                "write_scopes": write_scopes,
                "exclusive_held": excl,
                "active_cores": len(running),
                "peak_cores": self._peak_cores,
            },
        )

    async def finish_wave(self) -> dict[str, Any]:
        total_ms = self._elapsed_ms()
        sum_core_ms = sum(c.elapsed_ms for c in self._cores.values())
        speedup = (sum_core_ms / total_ms) if total_ms > 0.1 and sum_core_ms > 0 else 1.0
        read_total = sum(
            1 for c in self._cores.values() if c.lock_class == "read_only"
        )
        write_total = sum(
            1 for c in self._cores.values() if c.lock_class == "scoped_write"
        )
        excl_total = sum(
            1 for c in self._cores.values() if c.lock_class == "exclusive_body"
        )
        aborts = sum(1 for c in self._cores.values() if c.status == "aborted")
        summary = {
            "label": self.label,
            "core_count": len(self._cores),
            "peak_cores": self._peak_cores,
            "elapsed_ms": round(total_ms, 2),
            "speedup_est": round(max(1.0, speedup), 2),
            "read_count": read_total,
            "write_count": write_total,
            "exclusive_count": excl_total,
            "aborts": aborts,
            "blackboard_revision": self.blackboard.revision,
            "cores": [c.to_dict() for c in self._cores.values()],
        }
        await self._emit("elastic.wave.completed", summary)
        return summary


class ElasticCoreScheduler:
    """Dynamic ``1 -> N -> 1`` compute-core scheduler for a single Penguin agent."""

    def __init__(
        self,
        *,
        policy: Optional[ElasticPolicy] = None,
        arbiter: Optional[ResourceArbiter] = None,
        blackboard: Optional[SharedBlackboard] = None,
        stream_mux: Optional[MultiStreamMux] = None,
        agent_id: str = "default",
    ) -> None:
        self.policy = policy or ElasticPolicy()
        self.arbiter = arbiter or ResourceArbiter()
        self.blackboard = blackboard or SharedBlackboard()
        self.stream_mux = stream_mux or MultiStreamMux(agent_id=agent_id)
        self.patch_buffer = SpeculativePatchBuffer(blackboard=self.blackboard)
        self.metrics = ElasticMetrics()

        self._run_t0: float = time.perf_counter()
        self._active_cores: dict[str, CoreTier] = {"C0": "L3"}
        self._core_seq: int = 0
        self._core_samples: list[tuple[float, int]] = [(0.0, 1)]
        self._actions_since_executive: int = 0

    def reset_run_clock(self) -> None:
        """Start wall-clock timing for a benchmark or agent run."""
        self._run_t0 = time.perf_counter()
        self.metrics = ElasticMetrics()
        self._active_cores = {"C0": "L3"}
        self._core_samples = [(0.0, 1)]
        self._actions_since_executive = 0
        self._record_timeline("C0", "start_C0")

    def _elapsed_ms(self) -> float:
        return (time.perf_counter() - self._run_t0) * 1000.0

    def _record_timeline(self, core_id: str, event: str) -> None:
        now_ms = self._elapsed_ms()
        count = len(self._active_cores)
        self.metrics.peak_active_cores = max(self.metrics.peak_active_cores, count)
        self._core_samples.append((now_ms, count))
        self.metrics.core_timeline.append((now_ms, count, core_id, event))

    def _try_scale_up(self, tier: CoreTier, reason: str) -> Optional[str]:
        if len(self._active_cores) >= self.policy.max_cores:
            return None
        self._core_seq += 1
        core_id = f"C{self._core_seq}"
        self._active_cores[core_id] = tier
        self._record_timeline(core_id, f"scale_up:{tier}:{reason}")
        return core_id

    def _scale_down(self, core_id: str, reason: str) -> None:
        if core_id in self._active_cores and core_id != "C0":
            self._active_cores.pop(core_id, None)
            self.stream_mux.finalize_lane(core_id, reap=True)
            self._record_timeline(core_id, f"scale_down:{reason}")

    def finalize_metrics(self) -> ElasticMetrics:
        """Compute time-weighted mean cores, APS, and final wall clock."""
        total_ms = max(self._elapsed_ms(), 0.001)
        self.metrics.wall_clock_ms = total_ms
        self.metrics.actions_per_second = self.metrics.total_actions / (
            total_ms / 1000.0
        )
        self.metrics.lock_contention_ms = self.arbiter.metrics.contention_wait_ms

        samples = [*self._core_samples, (total_ms, len(self._active_cores))]
        weighted_sum = 0.0
        for idx in range(len(samples) - 1):
            t_a, c_a = samples[idx]
            t_b, _ = samples[idx + 1]
            weighted_sum += max(0.0, t_b - t_a) * c_a
        self.metrics.mean_active_cores = weighted_sum / total_ms
        return self.metrics

    async def execute_streamed_turn(
        self,
        stream: AsyncIterator[StreamTurnChunk],
        execute_call: ToolExecutor,
        *,
        tool_policy: Optional[ToolExecutionPolicy] = None,
        executive_fn: Optional[ExecutiveFn] = None,
    ) -> tuple[str, list[ToolResult]]:
        """Run one streamed LLM turn with optional eager mid-stream tool dispatch."""
        eager_tasks: dict[str, tuple[asyncio.Task[ToolResult], float]] = {}
        eager_order: list[str] = []
        active_tool_policy = tool_policy or ToolExecutionPolicy()

        def _on_call_ready(raw_call: dict[str, Any]) -> None:
            if not self.policy.eager_read_only:
                return
            name = str(raw_call.get("name") or "")
            args = raw_call.get("arguments") or "{}"
            tier, _ = classify_tool_concurrency(name, args)
            if tier != ToolConcurrencyClass.READ_ONLY:
                return
            call_id = str(raw_call.get("call_id") or f"eager-{len(eager_order)}")
            if call_id in eager_tasks:
                return
            tc = ToolCall(id=call_id, name=name, arguments=args, source="responses")
            if self.metrics.time_to_first_action_ms is None:
                self.metrics.time_to_first_action_ms = self._elapsed_ms()
            started_ms = self._elapsed_ms()

            async def _run_eager() -> ToolResult:
                async with self.arbiter.acquire(tc.name, tc.arguments):
                    from penguin.tools.runtime import execute_tool_calls_serially

                    single = await execute_tool_calls_serially(
                        [tc], execute_call, policy=active_tool_policy
                    )
                    return single[0]

            eager_order.append(call_id)
            eager_tasks[call_id] = (asyncio.create_task(_run_eager()), started_ms)
            self.metrics.eager_dispatched_calls += 1

        accumulator = ToolCallAccumulator(on_call_ready=_on_call_ready)
        text_parts: list[str] = []

        async for chunk in stream:
            if chunk.text:
                text_parts.append(chunk.text)
                self.stream_mux.handle_chunk("C0", chunk.text, tier="L3")
            if chunk.tool_open is not None:
                accumulator.open_call(
                    chunk.tool_open["key"],
                    call_id=chunk.tool_open.get("call_id"),
                    item_id=chunk.tool_open.get("item_id"),
                    name=chunk.tool_open.get("name"),
                    arguments=chunk.tool_open.get("arguments"),
                )
            if chunk.tool_arg_delta is not None:
                key, delta = chunk.tool_arg_delta
                accumulator.append_arguments(key, delta)
            if chunk.tool_close is not None:
                accumulator.close_call(
                    chunk.tool_close["key"],
                    arguments=chunk.tool_close.get("arguments"),
                    call_id=chunk.tool_close.get("call_id"),
                    item_id=chunk.tool_close.get("item_id"),
                    name=chunk.tool_close.get("name"),
                )

        stream_end_ms = self._elapsed_ms()
        accumulator.close_all()
        self.stream_mux.finalize_lane("C0", reap=False)
        pending = accumulator.drain()

        ordered_results: list[Optional[ToolResult]] = [None] * len(pending)
        remaining: list[tuple[int, ToolCall]] = []

        for idx, raw in enumerate(pending):
            call_id = str(raw.get("call_id") or f"call-{idx}")
            if call_id in eager_tasks:
                task, started_ms = eager_tasks[call_id]
                res = await task
                ordered_results[idx] = res
                overlap_ms = max(0.0, stream_end_ms - started_ms)
                self.metrics.eager_pipeline_saved_ms += overlap_ms
            else:
                remaining.append(
                    (
                        idx,
                        ToolCall(
                            id=call_id,
                            name=str(raw["name"]),
                            arguments=raw.get("arguments") or "{}",
                            source="responses",
                        ),
                    )
                )

        if remaining:
            if self.metrics.time_to_first_action_ms is None:
                self.metrics.time_to_first_action_ms = self._elapsed_ms()
            rem_calls = [tc for _, tc in remaining]
            if self.policy.concurrent_tool_batches:
                rem_results = await execute_tool_calls_concurrent(
                    rem_calls,
                    execute_call,
                    arbiter=self.arbiter,
                    policy=active_tool_policy,
                    max_concurrency=self.policy.max_tool_concurrency,
                )
            else:
                from penguin.tools.runtime import execute_tool_calls_ordered

                rem_results = await execute_tool_calls_ordered(
                    rem_calls, execute_call, policy=active_tool_policy
                )
            for (idx, _), res in zip(remaining, rem_results):
                ordered_results[idx] = res

        final_results = [r for r in ordered_results if r is not None]
        self.metrics.total_actions += len(final_results)
        self._actions_since_executive += len(final_results)
        self.metrics.kv_cache_hits += 1

        for res in final_results:
            await self.blackboard.record_event(
                "C0",
                "tool_result",
                f"{res.name}:{res.status}",
                metadata={"call_id": res.call_id, "status": res.status},
            )

        if (
            self.policy.executive_enabled
            and executive_fn is not None
            and self._actions_since_executive >= self.policy.executive_burst_threshold
        ):
            self._actions_since_executive = 0
            await self._run_executive_pulse(executive_fn)

        return "".join(text_parts), final_results

    async def execute_stalling_tool_with_elastic_cores(
        self,
        tool_call: ToolCall,
        run_streaming_tool: Callable[
            [asyncio.Event, Callable[[str], None]], Awaitable[ToolResult]
        ],
        *,
        watchdog_fn: Optional[WatchdogFn] = None,
        speculative_fn: Optional[SpeculativeFn] = None,
        apply_patch_fn: Optional[Callable[[StagedPatch], None]] = None,
    ) -> tuple[ToolResult, Optional[StagedPatch]]:
        """Run a slow/stalling tool while scaling up interchangeable E-cores."""
        if self.metrics.time_to_first_action_ms is None:
            self.metrics.time_to_first_action_ms = self._elapsed_ms()

        cancel_event = asyncio.Event()
        stdout_chunks: list[str] = []
        chunk_signal = asyncio.Event()

        def _on_stdout(chunk: str) -> None:
            stdout_chunks.append(chunk)
            chunk_signal.set()

        tool_task = asyncio.create_task(run_streaming_tool(cancel_event, _on_stdout))
        base_revision = self.blackboard.revision
        watchdog_core_id: Optional[str] = None
        spec_core_id: Optional[str] = None
        watchdog_task: Optional[asyncio.Task[None]] = None
        spec_task: Optional[asyncio.Task[Optional[SpeculativeDraft]]] = None
        watchdog_cancelled_at_ms: Optional[float] = None

        done, _ = await asyncio.wait(
            {tool_task}, timeout=self.policy.stall_threshold_ms / 1000.0
        )

        if not done:
            if self.policy.watchdog_enabled and watchdog_fn is not None:
                watchdog_core_id = self._try_scale_up("L0", f"watchdog:{tool_call.name}")
                if watchdog_core_id is not None:
                    self.metrics.watchdog_invocations += 1

                    async def _watchdog_loop() -> None:
                        nonlocal watchdog_cancelled_at_ms
                        seen = 0
                        while not tool_task.done() and not cancel_event.is_set():
                            if len(stdout_chunks) > seen:
                                seen = len(stdout_chunks)
                                verdict = await watchdog_fn(
                                    tool_call.name, list(stdout_chunks)
                                )
                                if verdict.should_cancel:
                                    watchdog_cancelled_at_ms = self._elapsed_ms()
                                    self.metrics.watchdog_early_cancels += 1
                                    cancel_event.set()
                                    await self.blackboard.set_fact(
                                        watchdog_core_id,
                                        f"watchdog_interrupt:{tool_call.id}",
                                        verdict.reason,
                                        tier="L0",
                                        verified=True,
                                    )
                                    return
                            chunk_signal.clear()
                            try:
                                await asyncio.wait_for(chunk_signal.wait(), timeout=0.02)
                            except asyncio.TimeoutError:
                                continue

                    watchdog_task = asyncio.create_task(_watchdog_loop())

            if self.policy.speculative_enabled and speculative_fn is not None:
                spec_core_id = self._try_scale_up("L2", f"speculative:{tool_call.name}")
                if spec_core_id is not None:
                    self.metrics.speculative_attempts += 1
                    spec_task = asyncio.create_task(
                        speculative_fn(self.blackboard, tool_call)
                    )

        tool_result = await tool_task
        self.metrics.total_actions += 1

        if watchdog_task is not None:
            if not watchdog_task.done():
                watchdog_task.cancel()
                try:
                    await watchdog_task
                except asyncio.CancelledError:
                    pass
            if watchdog_core_id is not None:
                self._scale_down(watchdog_core_id, "tool_complete")

        committed_patch: Optional[StagedPatch] = None
        if spec_task is not None:
            ok_statuses = {"ok", "completed"}
            if tool_result.status not in ok_statuses or cancel_event.is_set():
                if not spec_task.done():
                    spec_task.cancel()
                    try:
                        await spec_task
                    except asyncio.CancelledError:
                        pass
                    self.metrics.speculative_misses += 1
                else:
                    draft = spec_task.result()
                    if draft is not None:
                        staged = StagedPatch(
                            patch_id=draft.patch_id,
                            path=draft.path,
                            content=draft.content,
                            precondition_revision=base_revision,
                            author_core=spec_core_id or "C1",
                            tokens_spent=draft.tokens_spent,
                            metadata=draft.metadata,
                        )
                        self.patch_buffer.stage(staged)
                        self.patch_buffer.rollback(
                            draft.patch_id, reason=f"tool_{tool_result.status}"
                        )
                        self.metrics.speculative_misses += 1
                        self.metrics.wasted_tokens += draft.tokens_spent
            else:
                draft = await spec_task
                if draft is not None:
                    staged = StagedPatch(
                        patch_id=draft.patch_id,
                        path=draft.path,
                        content=draft.content,
                        precondition_revision=base_revision,
                        author_core=spec_core_id or "C1",
                        tokens_spent=draft.tokens_spent,
                        metadata=draft.metadata,
                    )
                    if self.patch_buffer.stage(staged, reject_on_conflict=True):
                        committed_patch = self.patch_buffer.commit(
                            draft.patch_id, apply_fn=apply_patch_fn
                        )
                        self.metrics.speculative_hits += 1
                    else:
                        self.metrics.speculative_misses += 1
                        self.metrics.wasted_tokens += draft.tokens_spent
            if spec_core_id is not None:
                self._scale_down(spec_core_id, "spec_resolved")

        await self.blackboard.record_event(
            "C0",
            "stalling_tool_done",
            f"{tool_call.name}:{tool_result.status}",
            metadata={
                "cancelled_by_watchdog": watchdog_cancelled_at_ms is not None,
                "speculative_committed": committed_patch is not None,
            },
        )
        return tool_result, committed_patch

    async def _run_executive_pulse(self, executive_fn: ExecutiveFn) -> None:
        """Spawn an ephemeral reflection core to review recent events and dissolve."""
        core_id = self._try_scale_up("L1", "burst_reflection")
        if core_id is None:
            return
        self.metrics.executive_invocations += 1
        try:
            events = await self.blackboard.recent_events(limit=16)
            note = await executive_fn(events)
            if note:
                await self.blackboard.add_steering_note(core_id, note)
                self.metrics.steering_notes_posted += 1
        finally:
            self._scale_down(core_id, "pulse_complete")
