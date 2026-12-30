"""Explicit, local operator entry point for interrupted native background tasks."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from penguin.multi.aggregation import aggregate_result, child_turn
from penguin.system.execution_context import get_current_execution_context

from .background_checkpoint import (
    BackgroundCheckpoint,
    BackgroundRecoveryError,
    ToolResolution,
    claim_checkpoint,
    require_response_id,
    transcript_hash,
)
from .background_effects import check_history, pending_effects
from .background_task import BackgroundTask, is_native_background, policy_hash
from .contracts import stable_payload_hash

if TYPE_CHECKING:
    from collections.abc import Mapping

    from penguin.engine import Engine


__all__ = ["resume_background_task"]


def _metadata(
    state: BackgroundCheckpoint, session: Any, context: dict[str, Any]
) -> dict[str, Any]:
    if state.context_hash != stable_payload_hash(context):
        raise BackgroundRecoveryError("Provide the original task context to resume")
    message = next(
        (item for item in session.messages if item.id == state.prompt_id), None
    )
    if message is None or message.role != "user":
        raise BackgroundRecoveryError("Original task prompt is unavailable")
    prompt = message.content
    if isinstance(prompt, list):
        prompt = next(
            (item.get("text") for item in prompt if item.get("type") == "text"), None
        )
    if not isinstance(prompt, str):
        raise BackgroundRecoveryError("Original task prompt is invalid")
    return {
        "id": state.task_id,
        "name": state.task_name,
        "context": context,
        "max_iterations": state.max_iterations,
        "start_time": state.started_at,
        "prompt": prompt,
    }


async def resume_background_task(
    engine: Engine,
    *,
    task_id: str,
    session_id: str,
    agent_id: str | None,
    response_id: str | None,
    task_context: dict[str, Any] | None,
    resolutions: Mapping[str, ToolResolution | dict[str, Any]] | None,
    api_client: Any,
) -> dict[str, Any]:
    """Re-enter the task loop only for a verified owner, response and effect set."""
    from penguin.engine import LoopConfig

    selected = agent_id or engine.default_agent_id
    context = get_current_execution_context()
    if (
        not task_id
        or not session_id
        or selected not in engine.agents
        or (context and context.agent_id and selected != context.agent_id)
        or (
            context
            and (context.session_id or context.conversation_id or session_id)
            != session_id
        )
    ):
        raise BackgroundRecoveryError(
            "Background task target does not match the active execution"
        )
    with engine._run_state_scope(
        selected, api_client, getattr(api_client, "model_config", None)
    ) as run:
        cm, client, tools, _ = engine._resolve_components(selected)
        session = engine._conversation_session(cm)
        if getattr(session, "id", None) != session_id or not is_native_background(
            client
        ):
            raise BackgroundRecoveryError(
                "Select the original session and native background route"
            )
        with claim_checkpoint(cm.conversation.session_manager, session) as store:
            state = store.read()
            if (
                state is None
                or state.task_id != task_id
                or state.session_id != session_id
                or state.agent_id != selected
                or state.model != client.model_config.model
                or state.policy_hash != policy_hash(engine.settings)
                or not state.request_id
                or (
                    state.max_iterations is not None
                    and state.iteration > state.max_iterations
                )
            ):
                raise BackgroundRecoveryError(
                    "No matching task, model, workspace or runtime policy"
                )
            recovery = BackgroundTask(store, state, cm.conversation, resuming=True)
            try:
                recovery.checked_session()
                recovery.check_account(client.client_handler.client)
                metadata = _metadata(state, session, task_context or {})
                recovery.existing_assistant = check_history(state, session)
                disk = cm.conversation.session_manager.read_session(
                    session_id, refresh=True
                )
                if (
                    disk.status != "loaded"
                    or disk.session.created_at != session.created_at
                    or len(disk.session.messages) != len(session.messages)
                    or transcript_hash(disk.session, len(session.messages))
                    != transcript_hash(session, len(session.messages))
                ):
                    raise BackgroundRecoveryError(
                        "Reload the current session before recovery"
                    )
                if (
                    response_id
                    and state.response_id
                    and response_id != state.response_id
                ):
                    raise BackgroundRecoveryError(
                        "Response ID conflicts with the accepted task"
                    )
                if not state.response_id:
                    if not response_id:
                        return {
                            "status": "reconciliation_required",
                            "reason": "unknown_provider_acceptance",
                            "task_id": task_id,
                            "session_id": session_id,
                        }
                    recovery.supplied_response_id = require_response_id(response_id)
                verified = {
                    key: ToolResolution.model_validate(value)
                    for key, value in (resolutions or {}).items()
                }
                recovery.restore_effects, missing = pending_effects(
                    state, cm.conversation, verified
                )
                if recovery.restore_effects:
                    store.write(state)
                if missing:
                    return {
                        "status": "reconciliation_required",
                        "reason": "unknown_tool_outcome",
                        "task_id": task_id,
                        "session_id": session_id,
                        "pending_tools": missing,
                    }
                run.provider_state.recovery = recovery
                engine.current_iteration = state.iteration - 1
                engine.start_time = datetime.fromisoformat(state.started_at)
                config = LoopConfig(
                    mode="task",
                    termination_action="finish_task",
                    completion_phrases=state.completion_phrases,
                    streaming=False,
                    async_save=True,
                    enable_events=False,
                    task_metadata=metadata,
                    default_completion_status="implicit_completion",
                    token_budget=state.token_budget,
                )
                async with child_turn(getattr(tools, "_core", None)):
                    result = aggregate_result(
                        await engine._iteration_loop(cm, config, state.max_iterations)
                    )
                result["task"] = metadata
                recovery.finish(result)
                return result
            finally:
                recovery.close()
