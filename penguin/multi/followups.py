"""Admit follow-up turns in FIFO order without occupying child scheduler slots."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import replace
from typing import TYPE_CHECKING

from penguin.multi.inbox import AgentInbox
from penguin.multi.outcomes import AgentState
from penguin.multi.records import AgentTaskRecord

if TYPE_CHECKING:
    from penguin.multi.executor import AgentExecutor, AgentTask
    from penguin.multi.inbox import MessageDeliveryRecord

__all__ = ["FollowUpQueue"]

logger = logging.getLogger(__name__)


class FollowUpQueue:
    """Hold pre-dispatch attempts on their original owner's event loop."""

    def __init__(self, executor: AgentExecutor) -> None:
        self.executor = executor
        self.records: dict[str, AgentTask] = {}

    def reserve(self, receipt: MessageDeliveryRecord, content: str) -> AgentTask:
        """Reserve once inside the same transaction that accepted the message."""
        executor = self.executor
        task_id = receipt.target_task_id
        if not task_id or receipt.mode != "follow_up" or receipt.state != "accepted":
            raise ValueError("Follow-up must have an accepted task identity")
        existing = executor.task_by_id(task_id)
        if existing is not None:
            return existing
        task = executor.prepare(receipt.recipient, content, queued=True)
        task._task_id = task_id
        task.follow_up_message_id = receipt.message_id
        task.state = AgentState.QUEUED
        try:
            executor.register(task)
        except BaseException:
            executor.discard(task)
            raise
        return task

    def has(self, agent: str) -> bool:
        """Whether a pending turn owns the next admission for this recipient."""
        return any(item.agent_id == agent for item in self.records.values())

    def wake(self, agent: str) -> None:
        """Release exactly one eligible attempt. The database owns the race."""
        executor = self.executor
        owner = executor.owner
        if not owner or not owner.store or executor.closing or agent in owner.retiring:
            return
        active = executor.latest(agent)
        if active and not active.state.terminal:
            return
        record = next(
            (item for item in self.records.values() if item.agent_id == agent), None
        )
        if record is None or not record.task or record.task.cancelling():
            return
        spec = owner.runtimes.get(agent)
        if not spec or record.runtime_id != spec.runtime_id:
            record.task.cancel()
            return
        saved = AgentTaskRecord.snapshot(record, spec)
        pending = replace(
            saved,
            state=AgentState.PENDING.value,
            outcome=replace(saved.outcome, state="pending", lifecycle="pending"),
        )
        try:
            if not owner.store.promote_queued(pending):
                return
        except (OSError, sqlite3.Error) as error:
            # The control monitor retries a transient storage failure. The
            # queued coroutine cannot run without a successful commit.
            logger.warning(
                "Follow-up remains queued task_id=%s cause=%s",
                record.task_id,
                type(error).__name__,
            )
            return
        self.records.pop(record.task_id)
        executor.activate_follow_up(record)

    def dispatch(self, task: AgentTask) -> bool:
        """Record actual handoff of the assignment, never a duplicate user turn."""
        owner = self.executor.owner
        if not task.follow_up_message_id:
            return True
        if not owner or not owner.store or not task.runtime_id:
            raise RuntimeError("Follow-up lost its admitted runtime")
        inbox = AgentInbox(owner.store, owner.root_id, task.runtime_id)
        return inbox.dispatch_follow_up(task.follow_up_message_id, task.task_id)
