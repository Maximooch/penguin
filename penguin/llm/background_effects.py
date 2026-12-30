"""Match journaled and explicitly reconciled effects to one accepted response."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from penguin.tools.runtime import (
    DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS,
    ToolCall,
    ToolResult,
    hash_tool_arguments,
    legacy_action_result_from_tool_result,
    tool_call_from_responses_info,
    tool_call_record_from_tool_call,
    tool_result_record_from_tool_result,
)

from .background_checkpoint import (
    BackgroundCheckpoint,
    BackgroundRecoveryError,
    Effect,
    ToolResolution,
    transcript_hash,
)
from .contracts import stable_payload_hash
from .tool_delivery import ToolDeliveries

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    "capture_effects",
    "check_history",
    "note_outcome",
    "pending_effects",
    "restore_results",
]


def capture_effects(output: list[dict[str, Any]]) -> dict[str, Effect]:
    """Reject ambiguous call identities before any of their effects can run."""
    effects: dict[str, Effect] = {}
    for item in output:
        if item.get("type") != "function_call":
            continue
        call = tool_call_from_responses_info(item)
        if not call or not item.get("call_id"):
            raise BackgroundRecoveryError("Missing background call identity")
        effect = Effect(
            name=call.name, arguments_hash=hash_tool_arguments(call.arguments)
        )
        if effects.setdefault(call.id, effect) != effect:
            raise BackgroundRecoveryError("Conflicting background call identity")
    return effects


def _match(state: BackgroundCheckpoint, call: ToolCall) -> Effect:
    effect = state.effects.get(call.id)
    if (
        not effect
        or effect.name != call.name
        or effect.arguments_hash != hash_tool_arguments(call.arguments)
    ):
        raise BackgroundRecoveryError("A tool does not match its accepted response")
    return effect


def note_outcome(
    state: BackgroundCheckpoint,
    call: ToolCall,
    result: ToolResult | None,
) -> bool:
    """Retain exact bounded outcomes. Uncertain or oversized results need review."""
    if call.parent_call_id:
        # A child is part of one ordered parent effect, never a new model call.
        return False
    effect = _match(state, call)
    effect.admitted = True
    if result is None:
        return True
    if result.name != call.name or result.call_id != call.id:
        raise BackgroundRecoveryError("Background outcome does not match the call")
    if (
        result.status in {"completed", "error", "cancelled"}
        and isinstance(result.output, str)
        and len(result.output) <= DEFAULT_TOOL_MODEL_OUTPUT_MAX_CHARS
    ):
        effect.outcome = ToolResolution(
            name=call.name,
            arguments_hash=effect.arguments_hash,
            status=result.status,
            output=result.output,
        )
    return True


def check_history(state: BackgroundCheckpoint, session: Any) -> bool:
    """Validate the immutable prefix and any already-persisted assistant/tool tail."""
    if (
        len(session.messages) < state.cursor
        or transcript_hash(session, state.cursor) != state.history_hash
    ):
        raise BackgroundRecoveryError(
            "Task history changed before the pending response"
        )
    tail = session.messages[state.cursor :]
    if not tail:
        return False
    first = tail[0]
    if (
        first.role != "assistant"
        or stable_payload_hash(first.content) != state.answer_hash
    ):
        raise BackgroundRecoveryError(
            "Session has unrelated messages after the checkpoint"
        )
    seen: set[str] = set()
    for item in first.metadata.get("tool_calls") or []:
        call = tool_call_from_responses_info(item)
        if not call:
            raise BackgroundRecoveryError("Malformed recovered tool history")
        _match(state, call)
        seen.add(call.id)
    for message in tail[1:]:
        metadata = message.metadata
        call_id = metadata.get("tool_call_id")
        if message.role != "tool" or call_id not in seen:
            raise BackgroundRecoveryError(
                "Unexpected message after the pending response"
            )
        effect = _match(
            state,
            ToolCall(
                call_id,
                metadata.get("action_type"),
                metadata.get("tool_arguments") or "{}",
                "responses",
            ),
        )
        outcome = effect.outcome
        if (
            not outcome
            or outcome.output != message.content
            or outcome.status != metadata.get("status")
        ):
            raise BackgroundRecoveryError(
                "Stored tool outcome conflicts with the checkpoint"
            )
        seen.remove(call_id)
    if seen:
        raise BackgroundRecoveryError("Incomplete recovered tool group")
    return True


def pending_effects(
    state: BackgroundCheckpoint,
    conversation: Any,
    resolutions: Mapping[str, ToolResolution],
) -> tuple[bool, dict[str, dict[str, str]]]:
    """An admitted batch is reconciled as a unit, even after a partial journal write."""
    signatures = {
        call_id: (effect.name, effect.arguments_hash)
        for call_id, effect in state.effects.items()
    }
    delivery = ToolDeliveries.for_conversation(conversation)
    claimed = delivery.recorded_claims(signatures) if delivery else set()
    for message in conversation.session.messages[: state.cursor]:
        if (
            message.role == "tool"
            and message.metadata.get("tool_call_id") in signatures
        ):
            raise BackgroundRecoveryError("A call ID belongs to an earlier turn")
    for record in (
        *conversation.session.tool_call_records,
        *conversation.session.tool_result_records,
    ):
        call_id = record.get("call_id")
        if call_id not in signatures:
            continue
        if signatures[call_id] != (record.get("name"), record.get("arguments_hash")):
            raise BackgroundRecoveryError("A previous tool signature conflicts")
        claimed.add(call_id)
    admitted = bool(claimed) or any(
        effect.admitted or effect.outcome is not None
        for effect in state.effects.values()
    )
    if admitted:
        # Admission is atomic for the group. Preserve this fact in the task
        # checkpoint even if the original receipt store later disappears.
        for effect in state.effects.values():
            effect.admitted = True
    pending = {
        call_id: {"name": effect.name, "arguments_hash": effect.arguments_hash}
        for call_id, effect in state.effects.items()
        if admitted and effect.outcome is None
    }
    for call_id, resolution in resolutions.items():
        identity = pending.get(call_id)
        if not identity or (
            resolution.name != identity["name"]
            or resolution.arguments_hash != identity["arguments_hash"]
        ):
            raise BackgroundRecoveryError("Resolution does not match a pending tool")
        state.effects[call_id].outcome = resolution
        del pending[call_id]
    return admitted, pending


async def restore_results(
    state: BackgroundCheckpoint,
    manager: Any,
    api_client: Any,
) -> list[dict[str, Any]]:
    """Publish verified results in provider order, without invoking a tool executor."""
    from .runtime import _get_and_clear_pending_tool_infos

    infos = await _get_and_clear_pending_tool_infos(api_client)
    calls: dict[str, ToolCall] = {}
    for info in infos:
        call = tool_call_from_responses_info(info)
        if not call:
            raise BackgroundRecoveryError("Malformed retrieved tool call")
        _match(state, call)
        calls.setdefault(call.id, call)
    if list(calls) != list(state.effects):
        raise BackgroundRecoveryError("The retrieved tool calls changed")
    session = manager.conversation.session
    results = []
    settled: list[ToolResult] = []
    for call_id, call in calls.items():
        outcome = state.effects[call_id].outcome
        if outcome is None:
            raise BackgroundRecoveryError("Missing reconciled outcome")
        result = ToolResult(call_id, call.name, outcome.status, outcome.output)
        if not any(
            record.get("call_id") == call_id for record in session.tool_call_records
        ):
            session.add_tool_call_record(tool_call_record_from_tool_call(call))
        if not any(
            record.get("call_id") == call_id and record.get("status") == outcome.status
            for record in session.tool_result_records
        ):
            session.add_tool_result_record(
                tool_result_record_from_tool_result(result, tool_call=call)
            )
        args = (
            call.arguments
            if isinstance(call.arguments, str)
            else json.dumps(call.arguments, sort_keys=True)
        )
        if call.name != "finish_response":
            manager.add_action_result(
                action_type=call.name,
                result=outcome.output,
                status=outcome.status,
                tool_call_id=call.id,
                tool_arguments=args,
            )
        results.append(
            {
                **legacy_action_result_from_tool_result(result),
                "tool_call_id": call.id,
                "tool_arguments": args,
                "output_hash": result.output_hash,
            }
        )
        settled.append(result)
    if not manager.conversation.session_manager.save_session(session):
        raise BackgroundRecoveryError("Could not save reconciled task results")
    delivery = ToolDeliveries.for_conversation(manager.conversation)
    if delivery:
        await delivery.finish(settled)
    return results
