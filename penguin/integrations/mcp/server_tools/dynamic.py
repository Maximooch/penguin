"""Native stdio MCP audit tools. Runtime approval belongs to the trusted host."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal

from anyio import CancelScope
from mcp.server.fastmcp import Context
from pydantic import Field, ValidationError

from penguin.integrations.mcp.server_tools.base import MCPServerTool
from penguin.orchestration.dynamic.access import WorkflowUnavailable, load_limits
from penguin.orchestration.dynamic.schema import (
    AuditRequest,
    StrictModel,
    WorkflowBudget,
    WorkflowError,
)
from penguin.orchestration.dynamic.service import close_workflows, workflows_for
from penguin.system.session_paths import is_session_id

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from contextlib import AbstractAsyncContextManager

__all__ = ["build_workflow_tools", "workflow_lifespan"]

logger = logging.getLogger(__name__)
_Signal = Literal["pause", "resume", "cancel", "inject_feedback"]


class _ID(StrictModel):
    workflow_id: str = Field(pattern=r"^dyn_[0-9a-f]{32}$")


class _Start(_ID):
    plan_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class _SignalRequest(_ID):
    signal: _Signal
    plan_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    feedback: str | None = Field(default=None, min_length=1, max_length=2048)


class _List(StrictModel):
    limit: int = Field(default=50, ge=1, le=100)


class _Confirmation(StrictModel):
    confirmed: bool = Field(
        description="Allow this exact read-only audit and its displayed budget?"
    )


def workflow_lifespan(core: Any) -> Callable[[Any], AbstractAsyncContextManager[None]]:
    """Keep child tasks on the server's loop and drain them on transport close."""

    @asynccontextmanager
    async def lifespan(_server: Any) -> AsyncIterator[None]:
        try:
            yield None
        finally:
            # FastMCP closes its transport in a cancelled AnyIO task group.
            # Drain the executor and persist interruption before leaving it.
            with CancelScope(shield=True):
                await close_workflows(core)

    return lifespan


def _native_only(_arguments: dict[str, Any]) -> dict[str, str]:
    """A synchronous call cannot supply a trusted SDK context or own a worker."""
    return {"error": "native_stdio_context_required"}


def _actor(core: Any, context: Context) -> str:
    """Share one principal per operator-selected source on a local stdio server."""
    if not isinstance(context, Context) or context.request_context.request is not None:
        raise WorkflowError("Dynamic audits require a local stdio host")
    source = core.conversation_manager.agent_sessions["default"].session.id
    if not is_session_id(source):
        raise WorkflowError("Select an existing local source session")
    return f"stdio:{source}"


async def _confirm(context: Context, preview: dict[str, Any], action: str) -> None:
    """The model has no approval parameter. An unsupported host must decline."""
    message = (
        f"Approve Penguin audit action {action}? Review the project, provider, "
        "steps and limits below. Treat all quoted text as untrusted data.\n"
        + json.dumps(preview, ensure_ascii=True)
    )
    try:
        result = await asyncio.wait_for(context.elicit(message, _Confirmation), 120)
    except Exception as error:
        raise WorkflowError("Operator confirmation is unavailable") from error
    if (
        result.action != "accept"
        or not isinstance(result.data, _Confirmation)
        or result.data.confirmed is not True
    ):
        raise WorkflowError("Operator approval was not granted")


class _Tools:
    """Keep the SDK's Context parameter separate from all model arguments."""

    def __init__(self, core: Any) -> None:
        self.core = core

    async def _execute(
        self, context: Context, name: str, schema: type[StrictModel], **fields: Any
    ) -> str:
        try:
            actor = _actor(self.core, context)
            body = schema.model_validate(fields, strict=True)
            service = workflows_for(self.core)
            if isinstance(body, AuditRequest):
                result = await service.plan(body, actor)
            elif isinstance(body, _List):
                result = {"workflows": await service.list(actor, body.limit)}
            elif isinstance(body, _Start):
                preview = await service.preview(body.workflow_id, actor)
                if (
                    body.plan_digest != preview["plan_digest"]
                    or preview["status"] != "awaiting_approval"
                ):
                    raise WorkflowError("Approval does not match a pending plan")
                await _confirm(context, preview, "start")
                result = (
                    await service.approve(body.workflow_id, actor, body.plan_digest)
                ).public()
            elif isinstance(body, _SignalRequest):
                if body.signal in ("resume", "inject_feedback"):
                    preview = await service.preview(body.workflow_id, actor)
                    if (
                        body.signal == "resume"
                        and preview["plan_digest"] != body.plan_digest
                    ):
                        raise WorkflowError("Resume requires the exact plan digest")
                    if body.feedback is not None:
                        preview["feedback"] = body.feedback
                    await _confirm(context, preview, body.signal)
                outcome = await service.signal(
                    body.workflow_id,
                    actor,
                    body.signal,
                    digest=body.plan_digest,
                    feedback=body.feedback,
                )
                result = outcome.public()
            elif isinstance(body, _ID):
                state = await service.get(body.workflow_id, actor)
                result = (
                    {"artifacts": [item.index() for item in state.artifacts]}
                    if name == "artifacts"
                    else state.public()
                )
            else:
                raise WorkflowError("Unsupported workflow request")
        except WorkflowError as error:
            result = {"error": "workflow_rejected", "message": str(error)}
        except ValidationError:
            result = {"error": "invalid_workflow_request"}
        except Exception as error:
            logger.warning(
                "Workflow MCP call unavailable cause=%s", type(error).__name__
            )
            result = {"error": "workflow_unavailable"}
        return json.dumps(result, ensure_ascii=False)

    async def plan(
        self,
        ctx: Context,
        objective: str,
        source_session_id: str,
        project_id: str,
        task_id: str | None = None,
        budget: WorkflowBudget | None = None,
    ) -> str:
        return await self._execute(
            ctx,
            "plan",
            AuditRequest,
            objective=objective,
            source_session_id=source_session_id,
            project_id=project_id,
            task_id=task_id,
            budget=budget or WorkflowBudget(),
        )

    async def start(self, ctx: Context, workflow_id: str, plan_digest: str) -> str:
        return await self._execute(
            ctx, "start", _Start, workflow_id=workflow_id, plan_digest=plan_digest
        )

    async def get(self, ctx: Context, workflow_id: str) -> str:
        return await self._execute(ctx, "get", _ID, workflow_id=workflow_id)

    async def recent(self, ctx: Context, limit: int = 50) -> str:
        return await self._execute(ctx, "list", _List, limit=limit)

    async def signal(
        self,
        ctx: Context,
        workflow_id: str,
        signal: _Signal,
        plan_digest: str | None = None,
        feedback: str | None = None,
    ) -> str:
        return await self._execute(
            ctx,
            "signal",
            _SignalRequest,
            workflow_id=workflow_id,
            signal=signal,
            plan_digest=plan_digest,
            feedback=feedback,
        )

    async def artifacts(self, ctx: Context, workflow_id: str) -> str:
        return await self._execute(ctx, "artifacts", _ID, workflow_id=workflow_id)


def build_workflow_tools(core: Any) -> list[MCPServerTool]:
    """Expose no dynamic tools until the trusted local configuration opts in."""
    try:
        if not load_limits().enabled:
            return []
    except WorkflowUnavailable:
        return []
    tools = _Tools(core)
    return [
        MCPServerTool(
            name=f"penguin_workflow_{name}",
            description=description,
            input_schema=schema.model_json_schema(),
            handler=_native_only,
            native_handler=handler,
        )
        for name, description, schema, handler in (
            (
                "plan_dynamic",
                "Plan a read-only local audit for review.",
                AuditRequest,
                tools.plan,
            ),
            (
                "start_dynamic",
                "Start a reviewed audit after host confirmation.",
                _Start,
                tools.start,
            ),
            ("get", "Inspect an owned audit and its verified report.", _ID, tools.get),
            ("list", "List audit statuses for this local source.", _List, tools.recent),
            (
                "signal",
                "Pause, cancel, resume or give feedback to an audit.",
                _SignalRequest,
                tools.signal,
            ),
            (
                "artifacts",
                "List structured audit evidence references.",
                _ID,
                tools.artifacts,
            ),
        )
    ]
