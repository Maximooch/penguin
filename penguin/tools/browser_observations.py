"""Short-lived, caller-scoped browser state. No page, tool payload or disk reads."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from penguin.security.approval_owner import approval_owner
from penguin.system.execution_context import get_current_execution_context
from penguin.tools.browser_harness_tools import BrowserHarnessAdapter

if TYPE_CHECKING:
    from penguin.config_browser import BrowserConfig


__all__ = ["BrowserObservation", "BrowserObservations", "is_browser_action"]

_MAX_OBSERVATIONS = 256
_LIFETIME_SECONDS = 3600
_KNOWN_FAILURES = frozenset(
    {"debugging_denied", "daemon_unavailable", "identity_mismatch", "harness_missing"}
)


def is_browser_action(name: str) -> bool:
    """Identify both browser families at the builtin dispatch boundary."""
    return name.startswith(("browser_", "pydoll_browser_"))


@dataclass(frozen=True, slots=True)
class BrowserObservation:
    """A connection observation contains no page or browser profile metadata."""

    session_id: str
    agent_id: str
    backend: str
    bu_name: str | None
    state: str
    observed_at: str
    expires: float


def _connection_state(name: str, result: object) -> str | None:
    if isinstance(result, dict):
        if name == "browser_status":
            if result.get("connected") is True:
                return "connected"
            state = result.get("connection_state")
            return (
                state if isinstance(state, str) and state in _KNOWN_FAILURES else None
            )
        if name == "browser_cleanup":
            if result.get("would_cleanup") or result.get("error"):
                return None
            return "stopped"
        if result.get("timed_out"):
            return "timeout"
        if result.get("error"):
            return "action_failed"
        if name.startswith("browser_"):
            return "connected"
    if name.startswith("pydoll_browser_"):
        if isinstance(result, str) and result.lower().startswith("error"):
            return "action_failed"
        return "action_completed"
    return "action_failed"


class BrowserObservations:
    """Keep bounded records under the verified credential and bound execution."""

    def __init__(self, settings: BrowserConfig):
        self._settings = settings
        self._lock = threading.Lock()
        self._rows: OrderedDict[tuple[str, str, str], BrowserObservation] = (
            OrderedDict()
        )

    def record(self, name: str, context: dict[str, Any], result: object) -> None:
        """Observe only a builtin that ran in the authenticated request's scope."""
        owner = approval_owner()
        execution = get_current_execution_context()
        if not owner or not execution or not is_browser_action(name):
            return
        session = execution.session_id
        agent = execution.agent_id or "default"
        if (
            not isinstance(session, str)
            or not session
            or len(session) > 256
            or not isinstance(agent, str)
            or len(agent) > 256
            or session != context.get("session_id")
            or agent != (context.get("agent_id") or "default")
        ):
            return
        state = _connection_state(name, result)
        if state is None:
            return
        pydoll = name.startswith("pydoll_browser_")
        daemon = None
        if not pydoll:
            daemon = BrowserHarnessAdapter(
                self._settings.harness.model_dump(exclude_none=True), context
            ).name
        row = BrowserObservation(
            session_id=session,
            agent_id=agent,
            backend="pydoll" if pydoll else "browser-harness",
            bu_name=daemon,
            state=state,
            observed_at=datetime.now(timezone.utc).isoformat(),
            expires=time.monotonic() + _LIFETIME_SECONDS,
        )
        with self._lock:
            self._prune()
            key = owner, session, agent
            self._rows[key] = row
            self._rows.move_to_end(key)
            if len(self._rows) > _MAX_OBSERVATIONS:
                self._rows.popitem(last=False)

    def _prune(self) -> None:
        now = time.monotonic()
        for key in [key for key, row in self._rows.items() if row.expires <= now]:
            del self._rows[key]

    def latest(
        self, session_id: str | None = None, agent_id: str | None = None
    ) -> BrowserObservation | None:
        """Read only the current credential's most recent or exact observation."""
        owner = approval_owner()
        if not owner:
            return None
        with self._lock:
            self._prune()
            if session_id is not None or agent_id is not None:
                if not session_id or not agent_id:
                    return None
                return self._rows.get((owner, session_id, agent_id))
            return next(
                (row for key, row in reversed(self._rows.items()) if key[0] == owner),
                None,
            )
