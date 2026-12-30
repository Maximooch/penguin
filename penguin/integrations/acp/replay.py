"""Prepare an ACP reload without exposing new roots or granting live control."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from acp import RequestError

from .children import ChildTracker
from .processes import ProcessTracker

if TYPE_CHECKING:
    from .server import PenguinACPAgent, Session

__all__ = ["SessionReplay", "retire_provider"]

logger = logging.getLogger(__name__)


async def retire_provider(provider: Any) -> None:
    """Join cleanup after commit, even if cancellation races the success reply."""
    closing = asyncio.create_task(asyncio.to_thread(provider.close))
    while not closing.done():
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            # The replacement is committed. Returning an RPC cancellation here
            # would tell the caller that the old provider was still usable.
            continue
        except Exception:
            break
    if not closing.cancelled() and closing.exception() is not None:
        logger.warning("A retired ACP provider did not close cleanly")


class SessionReplay:
    """A private set of process and child cards for one pending session load.

    The live agent continues to own its grants and subscriptions. Notifications
    the client has seen cannot be withdrawn, so only successful loads persist
    synthesized outcomes. A failed reload leaves the prior session intact.
    """

    def __init__(self, owner: PenguinACPAgent, sid: str, candidate: Session) -> None:
        self.owner = owner
        self.sid = sid
        self.sessions = {sid: candidate}
        self.core = SimpleNamespace(
            tool_manager=getattr(owner.core, "tool_manager", None)
        )
        self._connection = owner._connection
        self._transport = owner._transport
        # Deliberately no event bus. Only the live agent subscribes to events.
        self._children = ChildTracker(self)
        self._processes = ProcessTracker(self)
        self._registry = self
        self.pending: list[dict[str, Any]] = []
        self._before = {
            key: state
            for key, state in owner._processes.states.items()
            if state.get("root", key[0]) == sid
        }

    def append(self, sid: str, payload: dict[str, Any]) -> None:
        """Stage a notification for the owning root only."""
        if sid != self.sid:
            raise ValueError("Unexpected ACP history owner")
        self.pending.append(payload)

    async def _send_update(self, sid: str, update: Any) -> None:
        if sid in self._children.children:
            await self._children.send(sid, update)
            return
        self.append(sid, update.model_dump(by_alias=True, exclude_none=True))
        await self._connection.session_update(session_id=sid, update=update)

    def _check_ownership(self) -> None:
        children = self.owner._children
        for sid in (
            self._children.children.keys() | self._children.replay_parents.keys()
        ):
            existing = children.children.get(sid)
            if (
                sid in self.owner.sessions
                or (existing and (existing.root != self.sid or existing.active))
                or (
                    sid in children.replay_parents
                    and sid in self._children.replay_parents
                    and children.replay_parents[sid]
                    != self._children.replay_parents[sid]
                )
            ):
                raise RequestError.invalid_request({"reason": "Child session is busy"})
        for key in self._processes.states:
            if self.owner._processes.states.get(key) is not self._before.get(key):
                raise RequestError.invalid_request({"reason": "Process state changed"})

    async def prepare(self, history: list[Any], replay: bool) -> None:
        """Reconstruct history and stream it before committing any ownership."""
        for update in history:
            if isinstance(update, dict):
                self._processes.restore_raw(self.sid, update)
            else:
                self._processes.restore(self.sid, update)
        self._check_ownership()
        if replay or self._children.native:
            for update in history:
                if isinstance(update, dict):
                    if (
                        replay
                        or update.get("update", {}).get("sessionUpdate")
                        == "subagent_update"
                    ):
                        await self._children.replay(self.sid, update)
                elif replay:
                    await self._connection.session_update(
                        session_id=self.sid, update=update
                    )
            await self._children.finish_replay(self.sid)
        self._check_ownership()
        await self._processes.refresh(self.sid)
        await self.owner._send_commands(self.sid)
        self._check_ownership()

    def commit(self, saved: Any, closures: list[Any]) -> None:
        """Install the checked scope synchronously after the last cancellable step."""
        if self.owner._closed:
            raise RequestError.invalid_request({"reason": "Adapter is closed"})
        sid = self.sid
        candidate = self.sessions[sid]
        registry = self.owner._registry
        updates = [
            item
            if isinstance(item, dict)
            else item.model_dump(by_alias=True, exclude_none=True)
            for item in closures
        ]
        registry.commit_replay(saved, candidate.roots, updates + self.pending)
        self.owner._children.children.update(self._children.children)
        self.owner._children.replay_parents.update(self._children.replay_parents)
        self.owner._processes.states.update(self._processes.states)
        self.owner.sessions[sid] = candidate
        self.owner._grants.restore(sid, saved)
