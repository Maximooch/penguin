"""One optional summarization decision at the start of an authenticated turn."""

from __future__ import annotations

import asyncio
import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from penguin.llm.contracts import stable_payload_hash
from penguin.llm.summary_transport import (
    SummaryUnavailable,
    request_summary,
    route_fingerprint,
)
from penguin.prompt.request import activate_request_prompt
from penguin.security.approval_owner import approval_owner
from penguin.system.context_messages import message_tokens, project_messages
from penguin.system.execution_context import get_current_execution_context
from penguin.system.runtime_events import wrap_opencode_event
from penguin.system.state import MessageCategory
from penguin.system.summary_history import (
    SUMMARY_INSTRUCTIONS,
    ConversationSummary,
    HistoryReference,
    SummaryCache,
    SummaryEntry,
    history_digest,
    identities_unique,
    middle_turn,
)

if TYPE_CHECKING:
    from penguin.system.context_window import ContextWindowManager
    from penguin.system.state import Message, Session

__all__ = ["ConversationSummarizer", "SummaryOutcome", "publish_summary"]
logger = logging.getLogger(__name__)

_active: ContextVar[bool] = ContextVar("summarizing_history", default=False)


@dataclass
class SummaryOutcome:
    """Only numeric accounting and fixed reason codes enter public events."""

    reference: HistoryReference | None = field(default=None, repr=False)
    usage: dict[str, int | float] = field(default_factory=dict)
    status: str | None = None
    before_tokens: int = 0
    after_tokens: int = 0
    attempted: bool = False


async def publish_summary(
    core: Any, outcome: SummaryOutcome, session_id: str, agent_id: str
) -> None:
    """Notify clients of a costed attempt or a fallback without transcript data."""
    if not outcome.status:
        return
    applied = outcome.status == "applied"
    log = logger.info if applied else logger.warning
    log(
        "context.summary status=%s before=%d after=%d attempted=%s",
        outcome.status,
        outcome.before_tokens,
        outcome.after_tokens,
        outcome.attempted,
    )
    emit = getattr(core, "emit_ui_event", None)
    if not callable(emit):
        return
    metadata = {
        "sessionID": session_id,
        "agentID": agent_id,
        "status": outcome.status,
        "attempted": outcome.attempted,
        "before_tokens": outcome.before_tokens,
        "after_tokens": outcome.after_tokens,
        "usage": outcome.usage,
    }
    message = (
        "Penguin summarized older turns with a separate model call. "
        "Full history is retained."
        if applied
        else "Penguin kept the existing history and used normal context trimming. "
        + (
            "The summary attempt may incur a charge."
            if outcome.attempted
            else "No summary was requested."
        )
    )
    notice = {
        "sessionID": session_id,
        "agentID": agent_id,
        "title": "Conversation history",
        "message": message,
        "variant": "info" if applied else "warning",
    }
    for event, properties in (
        ("context.summary", metadata),
        ("tui.toast.show", notice),
    ):
        try:
            await emit(
                "opencode_event",
                wrap_opencode_event(
                    event,
                    properties,
                    default_session_id=session_id,
                    default_agent_id=agent_id,
                ),
            )
        except Exception:
            logger.warning("Could not publish summary notification")


@dataclass(frozen=True)
class _Batch:
    payload: str = field(repr=False)
    end: int
    digest: str
    omitted: frozenset[str] = field(repr=False)
    replaced_tokens: int


class ConversationSummarizer:
    """Summarize complete middle turns, using a previous reference incrementally."""

    def __init__(self, window: ContextWindowManager, cache: SummaryCache):
        self.window = window
        self.policy = window.policy.summarize
        self.cache = cache

    def _tokens(self, row: Message) -> int:
        return message_tokens(
            row,
            self.window.estimate_tokens,
            include_framing=self.window.include_message_framing,
        )

    def scope_key(
        self, session: Session, client: Any, agent: str, provenance: str
    ) -> str:
        """Bind references to the active route and the effective context."""
        scope = get_current_execution_context()
        return stable_payload_hash(
            (
                session.id,
                session.created_at,
                agent,
                approval_owner(),
                route_fingerprint(client),
                getattr(scope, "agent_id", None),
                getattr(scope, "agent_mode", None),
                getattr(scope, "session_id", None),
                getattr(scope, "conversation_id", None),
                getattr(scope, "directory", None),
                getattr(scope, "approval_policy", None),
                getattr(scope, "workspace_root", None),
                getattr(scope, "project_root", None),
                getattr(scope, "allowed_roots", None),
                getattr(scope, "permission_mode", None),
                provenance,
                self.window.policy.model_dump(),
            )
        )

    def _plan(
        self, rows: list[Message], previous: HistoryReference | None, total: int
    ) -> _Batch | None:
        users = [
            i
            for i, row in enumerate(rows)
            if row.role == "user" and row.category is MessageCategory.DIALOG
        ]
        if len(users) < 4 or not identities_unique(rows):
            return None
        # Keep the entire initial exchange and the latest two user turns.
        start = previous.end if previous else users[1]
        if start not in users or start >= users[-2]:
            return None
        replaced = self._tokens(previous.message) if previous else 0
        prior = previous.summary.model_dump() if previous else None
        omitted = set(previous.omitted) if previous else set()
        target = int(self.window.max_context_window_tokens * self.policy.target)
        maximum = min(
            self.policy.max_input_tokens,
            self.window.input_ceiling - self.policy.max_output_tokens,
        )
        maximum -= self.window.estimate_tokens(SUMMARY_INSTRUCTIONS) + 32
        if maximum <= 0:
            return None
        prefix = (
            '{"previous":'
            + json.dumps(prior, ensure_ascii=False, separators=(",", ":"))
            + ',"new_turns":['
        )
        size = self.window.estimate_tokens(prefix + "]}")
        turns: list[str] = []
        for stop in users[users.index(start) + 1 : -1]:
            selected = middle_turn(rows[start:stop], self.window.policy.tool_outputs)
            if not selected:
                break
            fragment = json.dumps(
                [data for _, data in selected],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            size += self.window.estimate_tokens(fragment) + int(bool(turns))
            if size > maximum:
                break
            turns.append(fragment)
            omitted.update(row.id for row, _ in selected)
            replaced += sum(self._tokens(row) for row, _ in selected)
            start = stop
            if total - replaced + self.policy.max_output_tokens <= target:
                break
        if not turns or replaced < 128:
            return None
        payload = prefix + ",".join(turns) + "]}"
        if self.window.estimate_tokens(payload) > maximum:
            return None
        return _Batch(
            payload, start, history_digest(rows, start), frozenset(omitted), replaced
        )

    async def select(
        self,
        session: Session,
        client: Any,
        *,
        agent_id: str,
        provenance: str,
        budget_limited: bool = False,
    ) -> SummaryOutcome:
        """At most one attempt per epoch, with cooldown even after invalid output."""
        if not self.policy.enabled or _active.get():
            return SummaryOutcome()
        scope = get_current_execution_context()
        if scope and (
            scope.session_id not in (None, session.id)
            or scope.conversation_id not in (None, session.id)
            or scope.agent_id not in (None, agent_id)
        ):
            return SummaryOutcome()
        token = _active.set(True)
        outcome = SummaryOutcome()
        entry = None
        try:
            key = self.scope_key(session, client, agent_id, provenance)
            entry = self.cache.claim(key, session.id)
            if entry is None:
                outcome.status = "busy"
                return outcome
            await self._attempt(session, client, entry, outcome, budget_limited)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            outcome.status = "timeout"
        except ValidationError:
            outcome.status = "invalid"
        except SummaryUnavailable as exc:
            outcome.attempted = exc.submitted
            outcome.status = "unavailable"
        except Exception:
            # Never expose provider errors or rejected summaries in diagnostics.
            outcome.status = "failed"
        finally:
            if entry is not None:
                self.cache.release(entry)
            _active.reset(token)
        return outcome

    async def _attempt(
        self,
        session: Session,
        client: Any,
        entry: SummaryEntry,
        outcome: SummaryOutcome,
        budget_limited: bool,
    ) -> None:
        rows = project_messages(session)
        if entry.previous and not entry.previous.matches(rows):
            entry.previous = None
        previous = entry.previous
        outcome.reference = previous
        actual = previous.project(session).messages if previous else rows
        total = sum(self._tokens(row) for row in actual)
        outcome.before_tokens = outcome.after_tokens = total
        if total < self.window.max_context_window_tokens * self.policy.trigger:
            return
        if budget_limited:
            outcome.status = "budget_limited"
            return
        if (
            entry.last_attempt is not None
            and entry.last_attempt
            <= len(rows)
            < entry.last_attempt + self.policy.retry_after_messages
            and history_digest(rows, entry.last_attempt) == entry.last_digest
        ):
            return
        batch = self._plan(rows, previous, total)
        if batch is None:
            outcome.status = "no_eligible_slice"
            return
        entry.last_attempt = len(rows)
        entry.last_digest = history_digest(rows, len(rows))
        outcome.attempted = True
        # Clear an enclosing provider prompt even under a nested integration.
        with activate_request_prompt(client, None):
            raw = await asyncio.wait_for(
                request_summary(
                    client,
                    self.policy,
                    SUMMARY_INSTRUCTIONS,
                    batch.payload,
                    outcome.usage,
                ),
                timeout=self.policy.timeout_seconds,
            )
        if len(raw) > 128 * 1024:
            outcome.status = "invalid"
            return
        parsed = ConversationSummary.model_validate_json(raw)
        reference = parsed.reference()
        cost = self._tokens(reference)
        if cost > self.policy.max_output_tokens or cost > batch.replaced_tokens * (
            1 - self.policy.min_savings
        ):
            outcome.status = "ineffective"
            return
        candidate = HistoryReference(
            batch.end, batch.digest, batch.omitted, parsed, reference
        )
        if entry.revoked or not candidate.matches(project_messages(session)):
            outcome.status = "stale"
            outcome.reference = None
            return
        entry.previous = outcome.reference = candidate
        outcome.after_tokens = total - batch.replaced_tokens + cost
        outcome.status = "applied"
