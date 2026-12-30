"""One acceptance boundary for native and ActionXML agent messages."""

from __future__ import annotations

import asyncio
import logging
import math
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from penguin.multi.control import managed_tree, owned_child
from penguin.multi.executor import current_agent_task
from penguin.multi.inbox import AgentInbox
from penguin.system.execution_context import get_current_execution_context

if TYPE_CHECKING:
    from collections.abc import Mapping

    from penguin.multi.inbox import MessageDeliveryRecord

__all__ = [
    "accept_managed",
    "delegate",
    "queue_managed_message",
    "send_messages",
]

logger = logging.getLogger(__name__)


def _sender() -> str:
    current = current_agent_task()
    if current:
        return current.agent_id
    return getattr(get_current_execution_context(), "agent_id", None) or "default"


def accept_managed(
    core: Any,
    recipient: str,
    request: Mapping[str, Any],
    *,
    allow_queue: bool = True,
) -> MessageDeliveryRecord | None:
    """Resolve the target's runtime and policy without trusting sender metadata."""
    tree = (
        managed_tree(core, recipient)
        if core is not None and recipient != "human"
        else None
    )
    mode = request.get("mode", "message")
    if not tree or not tree.store:
        if mode != "message" or any(
            key in request for key in ("delivery_id", "expires_in", "target_task_id")
        ):
            raise ValueError("This delivery requires a managed recipient")
        return None
    if mode not in ("message", "steer", "follow_up"):
        raise ValueError("Unknown delivery mode")
    sender = _sender()
    source = current_agent_task()
    spec = tree.runtimes[recipient]
    if source:
        if tree.executor.latest(sender) is not source or source.state.terminal:
            raise ValueError("Agent task no longer owns this execution")
    if mode != "message" or not source:
        spec = owned_child(tree, recipient)
    if recipient in tree.retiring:
        raise ValueError("Agent is being deleted")
    owner = source.runtime_id if source else f"root:{sender}"
    if not owner:
        raise ValueError("Sender is not registered on this root")
    mailbox = AgentInbox(tree.store, tree.root_id, spec.runtime_id)
    reserved = None
    try:
        with tree.store.transaction():
            receipt = mailbox.accept(
                spec,
                sender=sender,
                owner=owner,
                source_task_id=source.task_id if source else None,
                content=request.get("content"),
                delivery_id=request.get("delivery_id"),
                mode=mode,
                channel=request.get("channel"),
                expires_in=request.get("expires_in"),
                target_task_id=request.get("target_task_id"),
                allow_queue=allow_queue,
            )
            if mode == "follow_up" and receipt.target_task_id:
                previous = tree.executor.task_by_id(receipt.target_task_id)
                if previous:
                    from penguin.multi.aggregation import record_observations

                    record_observations(tree.executor, {previous.task_id: previous})
                elif receipt.state == "accepted" and not tree.store.tasks(
                    tree.root_id, task_id=receipt.target_task_id
                ):
                    # Another server may already own this receipt's queued turn.
                    reserved = tree.executor.followups.reserve(
                        receipt, request["content"]
                    )
    except BaseException:
        if reserved is not None:
            tree.executor.discard(reserved)
        raise
    if reserved is not None:
        tree.executor.followups.wake(recipient)
    return receipt


def queue_managed_message(core: Any, message: Any) -> bool | None:
    """Return None only for primary agents that use the transient mailbox."""
    if core is None:
        return None
    try:
        tree = managed_tree(core, message.recipient)
        if not tree or not tree.store:
            return None
        record = accept_managed(
            core,
            message.recipient,
            {
                "content": message.content,
                "channel": getattr(message, "channel", None),
                "delivery_id": getattr(message, "message_id", None) or None,
            },
        )
        return bool(record and record.state not in ("rejected", "expired"))
    except ValueError:
        return False


async def delegate(core: Any, request: Mapping[str, Any]) -> dict[str, Any]:
    """Delegate to a known recipient without silently queuing a busy second turn."""
    from penguin.multi.executor import get_executor
    from penguin.multi.outcomes import ChildExecutionOutcome

    recipient = request.get("child")
    content = request.get("content")
    if not isinstance(recipient, str) or not recipient.strip() or not content:
        return {"error": "delegate requires 'child' and 'content'"}
    recipient = recipient.strip()
    if core is None:
        return {"error": "Core unavailable"}
    sender = _sender()
    if request.get("parent") not in (None, sender):
        return {"error": "Parent does not match the caller"}
    wait = request.get("wait", False)
    background = request.get("background", False)
    timeout = request.get("timeout")
    if (
        type(wait) is not bool
        or type(background) is not bool
        or (wait and not background)
    ):
        return {"error": "Waiting requires a background delegation"}
    if timeout is not None and (
        not wait
        or type(timeout) not in (int, float)
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        return {"error": "Timeout requires a bounded, non-negative wait"}
    executor = get_executor(core, create=False)
    busy = {
        "code": "agent_busy",
        "error": "The agent is already running a task",
        "recovery": "Use send_message with mode follow_up or steer.",
    }
    if background and executor and not request.get("delivery_id"):
        current = executor.latest(recipient)
        if (current and not current.state.terminal) or executor.followups.has(
            recipient
        ):
            return busy
    try:
        receipt = accept_managed(
            core,
            recipient,
            {**request, "mode": "follow_up" if background else "message"},
            allow_queue=False,
        )
    except ValueError as exc:
        return {"error": str(exc), "code": "invalid_delegation"}
    result: dict[str, Any] = {
        "status": "ok",
        "from": sender,
        "delegated_to": recipient,
        "background": background,
    }
    if receipt is None:
        # Existing primary agents can receive ordinary messages, never new child work.
        delivery = await send_messages(core, {**request, "target": recipient})
        return {**result, **delivery}
    result["receipt"] = receipt.to_dict()
    if receipt.reason == "agent_busy":
        return {**busy, "receipt": receipt.to_dict()}
    if receipt.state in ("rejected", "expired"):
        return {**result, "status": "error", "error": receipt.reason}
    if not background or not receipt.target_task_id or not executor:
        return result
    task = executor.task_by_id(receipt.target_task_id)
    result["task_id"] = receipt.target_task_id
    if task is None:
        return {**result, "status": "error", "error": "agent_task_not_found"}
    if wait:
        await executor.wait_for_records([task], timeout=timeout)
        result["waited"] = True
        if not task.state.terminal:
            return {**result, "status": "timeout", "wait_timed_out": True}
        observed = ChildExecutionOutcome.observe(task)
        result.update(
            status="ok" if observed.state == "completed" else "error",
            outcome=observed.to_dict(public=True),
            result=observed.summary,
        )
    return {**result, "state": task.state.value}


async def _transient(
    core: Any, recipient: str, request: Mapping[str, Any]
) -> str | None:
    """Keep human and unmanaged primary recipients on their existing transport."""
    from penguin.system.message_bus import MessageBus, ProtocolMessage

    message = ProtocolMessage(
        sender=_sender(),
        recipient=recipient,
        content=request["content"],
        message_type=request.get("message_type", "message"),
        metadata=request.get("metadata") or {},
        channel=request.get("channel"),
        message_id=uuid4().hex,
    )
    if recipient == "human":
        accepted = await MessageBus.get_instance().send(message)
    else:
        queue = getattr(getattr(core, "engine", None), "queue_agent_message", None)
        accepted = asyncio.iscoroutinefunction(queue) and await queue(message)
    return message.message_id if accepted else None


async def send_messages(core: Any, request: Mapping[str, Any]) -> dict[str, Any]:
    """Report per-target acceptance and preserve the legacy message ID mapping."""
    targets = request.get("targets") or [request.get("target") or "human"]
    if not isinstance(targets, list) or not all(
        isinstance(name, str) and name.strip() for name in targets
    ):
        return {"error": "invalid_message_targets"}
    content = request.get("content")
    if not isinstance(content, str) or not content.strip():
        return {"error": "message_content_required"}
    receipts: dict[str, dict[str, Any]] = {}
    message_ids: dict[str, str] = {}
    failed = []
    for target in dict.fromkeys(
        "human" if name.strip() == "user" else name.strip() for name in targets
    ):
        try:
            record = accept_managed(core, target, request)
            if record:
                receipts[target] = record.to_dict()
                accepted = record.state not in ("rejected", "expired")
                message_id = record.message_id if accepted else None
            else:
                message_id = await _transient(core, target, request)
                receipts[target] = {
                    "recipient": target,
                    "message_id": message_id,
                    "state": "accepted" if message_id else "rejected",
                    "durable": False,
                }
        except ValueError as exc:
            # Malformed or conflicting requests must never fall back to a bus.
            message_id = None
            receipts[target] = {
                "recipient": target,
                "state": "rejected",
                "reason": str(exc),
            }
        except Exception as exc:
            logger.warning("Message acceptance failed cause=%s", type(exc).__name__)
            message_id = None
            receipts[target] = {
                "recipient": target,
                "state": "rejected",
                "reason": "unavailable",
            }
        if message_id:
            message_ids[target] = message_id
        else:
            failed.append(target)
    result = {
        "status": "error" if failed else "ok",
        "sent_to": list(message_ids),
        "message_ids": message_ids,
        "receipts": receipts,
    }
    if failed:
        result.update(
            error="message_delivery_failed",
            failed=failed,
            recovery="Check the recipient and active task with get_agent_status.",
        )
    return result
