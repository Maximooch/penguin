"""Deliver durable mail only at a model step owned by its intended recipient."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from penguin.multi.aggregation import active_root_turn
from penguin.multi.inbox import AgentInbox
from penguin.system.state import MessageCategory

if TYPE_CHECKING:
    from collections.abc import Sequence

    from penguin.multi.inbox import MessageDeliveryRecord

__all__ = ["deliver_step", "has_pending_mail", "process_step"]


@dataclass(frozen=True)
class _Delivery:
    inbox: AgentInbox
    agent: str
    session: str
    turn: str
    messages: tuple[str, ...]


_STEP: ContextVar[_Delivery | None] = ContextVar("agent_delivery", default=None)


def _recipient(
    agent: str, sessions: Sequence[str]
) -> tuple[AgentInbox, str, str] | None:
    from penguin.multi.controller import active_agent_tree, agent_tree_for
    from penguin.multi.executor import current_agent_task

    task = current_agent_task()
    if task is not None:
        tree = active_agent_tree()
        if (
            tree is None
            or tree.store is None
            or task.agent_id != agent
            or task.state.terminal
            or tree.executor.latest(agent) is not task
        ):
            return None
        spec = tree.runtimes.get(agent)
        if (
            not spec
            or spec.runtime_id != task.runtime_id
            or not spec.session_id
            or spec.session_id not in sessions
        ):
            return None
        inbox = AgentInbox(tree.store, tree.root_id, spec.runtime_id)
        return inbox, spec.session_id, task.task_id

    core, root, turn = active_root_turn()
    if core is None or not root or not turn or root not in sessions:
        return None
    tree = agent_tree_for(core, create=False, root_session_id=root)
    if not tree or not tree.store:
        return None
    return AgentInbox(tree.store, root, f"root:{agent}"), root, turn


def deliver_step(agent: str, sessions: Sequence[str], manager: Any) -> None:
    """Save each receipt's stable message ID before acknowledging placement."""
    prior = _STEP.get()
    _STEP.set(None)
    recipient = _recipient(agent, sessions)
    if not recipient:
        return
    inbox, session, turn = recipient
    already_delivered = ()
    if (
        prior
        and prior.turn == turn
        and prior.agent == agent
        and prior.session in sessions
    ):
        already_delivered = prior.messages
        _STEP.set(prior)
    if not inbox.pending(session, turn):
        return

    # Admission, expiry and a competing control operation cannot change the
    # selected envelope between saving the transcript and committing its ack.
    with inbox.store.transaction() as db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        pending = inbox.pending(session, turn)
        if not pending:
            return
        _save(manager, pending)
        for message, _ in pending:
            if not inbox.delivered(message.message_id, turn):
                raise RuntimeError("Message no longer belongs to this turn")
    messages = already_delivered + tuple(msg.message_id for msg, _ in pending)
    _STEP.set(_Delivery(inbox, agent, sessions[0], turn, messages))


def _save(manager: Any, pending: list[tuple[MessageDeliveryRecord, str]]) -> None:
    seen = {
        item.metadata.get("message_id")
        for item in manager.conversation.session.messages
        if isinstance(item.metadata, dict) and item.metadata.get("via") == "agent_inbox"
    }
    for message, body in pending:
        if message.message_id in seen:
            continue
        manager.conversation.add_message(
            role="user",
            content=body,
            category=MessageCategory.DIALOG,
            metadata={
                "via": "agent_inbox",
                "message_id": message.message_id,
                "sender": message.sender,
                "channel": message.channel,
                "delivery_kind": message.kind,
                "delivery_mode": message.mode,
                "source_task_id": message.source_task_id,
            },
        )
    if manager.save() is False:
        raise RuntimeError("Unable to save agent inbox delivery")


def process_step(agent: str, session: str) -> None:
    """Acknowledge precisely the mail saved before this finished model step."""
    delivery = _STEP.get()
    if delivery and delivery.agent == agent and delivery.session == session:
        _STEP.set(None)
        from penguin.multi.executor import current_agent_task

        task = current_agent_task()
        turn = task.task_id if task else active_root_turn()[2]
        if turn == delivery.turn:
            delivery.inbox.processed(delivery.messages, delivery.turn)


def has_pending_mail(agent: str, sessions: Sequence[str]) -> bool:
    """Only messages from a sender can ask the agent for an additional step."""
    recipient = _recipient(agent, sessions)
    if not recipient:
        return False
    inbox, session, turn = recipient
    return any(message.kind == "message" for message, _ in inbox.pending(session, turn))
