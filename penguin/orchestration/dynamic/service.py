"""One owner for planning, durable approvals and the local workflow tasks."""

from __future__ import annotations

import asyncio
import logging
from contextvars import Context
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from penguin.llm.api_client import APIClient
from penguin.multi.executor import current_agent_task
from penguin.security.approval_owner import isolated_approval_owner
from penguin.system.execution_context import get_current_execution_context

from . import transitions
from .access import WorkflowUnavailable, load_limits, resolve_scope
from .planner import DynamicWorkflowPlanner
from .scheduler import WorkflowScheduler
from .schema import WorkflowError
from .store import WorkflowStore
from .validation import check_budget, validate_plan
from .worker import AgentWorker

if TYPE_CHECKING:
    from collections.abc import Callable

    from .records import WorkflowSnapshot
    from .schema import AuditRequest, DynamicLimits, WorkflowPlan
    from .worker import AuditScope

__all__ = ["DynamicWorkflowService", "close_workflows", "workflows_for"]

logger = logging.getLogger(__name__)
_KEY = "_dynamic_workflow_service"


def _operator() -> None:
    """Interactive agent turns cannot impersonate a workflow operator."""
    caller = get_current_execution_context()
    if current_agent_task() or (
        caller
        and (
            caller.agent_id not in (None, "default")
            or caller.subagents_enabled is False
            or caller.approval_policy is not None
            or caller.tool_call_id
        )
    ):
        raise WorkflowError("A local workflow operator is required")


class DynamicWorkflowService:
    """Operator-only entrypoint shared by the local web and stdio transports."""

    def __init__(
        self,
        core: Any,
        *,
        limits: Callable[[], DynamicLimits] = load_limits,
        planner_client: Callable[..., Any] = APIClient,
    ) -> None:
        self.core = core
        self._limits = limits
        self._planner_client = planner_client
        configured = limits()
        if not configured.enabled:
            raise WorkflowUnavailable("Dynamic audits are disabled")
        self.store = WorkflowStore(core.project_manager.storage, configured)
        self._starting: set[asyncio.Task[WorkflowSnapshot]] = set()
        self._running: dict[tuple[str, str, str], asyncio.Task[None]] = {}
        self._closing = False

    def _authorize(self, plan: WorkflowPlan) -> AuditScope:
        validate_plan(plan, self._limits())
        scope = resolve_scope(self.core, plan)
        if scope.fingerprint != plan.scope_fingerprint:
            raise WorkflowError("Workflow scope changed. Review a new plan")
        return scope

    async def plan(self, request: AuditRequest, actor: str) -> dict[str, Any]:
        """Plan in a fresh provider context. Save only a validated proposal."""
        _operator()
        configured = self._limits()
        check_budget(request.budget, configured)
        if self._closing:
            raise WorkflowUnavailable("Workflow service is shutting down")
        scope = resolve_scope(self.core, request)
        client = self._planner_client(
            model_config=deepcopy(self.core.api_client.model_config)
        )
        planner = DynamicWorkflowPlanner(client, configured)
        try:
            proposal = await asyncio.create_task(
                planner.plan(request, actor=actor, scope_fingerprint=scope.fingerprint),
                context=Context(),
            )
        except WorkflowError:
            raise
        except Exception as error:
            logger.warning("Audit planner unavailable cause=%s", type(error).__name__)
            raise WorkflowUnavailable("The audit planner is unavailable") from error
        if self._closing:
            raise WorkflowUnavailable("Workflow service is shutting down")
        self._authorize(proposal)
        state = await asyncio.to_thread(self.store.create, proposal)
        return self._preview(state, scope)

    @staticmethod
    def _preview(state: WorkflowSnapshot, scope: AuditScope) -> dict[str, Any]:
        return {
            **state.plan.preview(),
            "status": state.status,
            "directory": str(scope.directory),
            "provider": scope.provider,
            "model": scope.model,
            "endpoint_digest": scope.endpoint_digest,
            "scope_fingerprint": scope.fingerprint,
        }

    async def preview(self, workflow_id: str, actor: str) -> dict[str, Any]:
        """Revalidate and present the exact dispatch target for approval."""
        _operator()
        state = await self.get(workflow_id, actor)
        return self._preview(state, self._authorize(state.plan))

    async def get(self, workflow_id: str, actor: str) -> WorkflowSnapshot:
        """Detect a confirmed owner death, never restart an attempt on read."""
        return await asyncio.to_thread(self.store.recover, workflow_id, actor)

    async def list(self, actor: str, limit: int = 50) -> list[dict[str, Any]]:
        """Only list workflows owned by this credential."""
        return await asyncio.to_thread(self.store.list, actor, limit)

    async def approve(
        self,
        workflow_id: str,
        actor: str,
        digest: str,
        *,
        resume: bool = False,
    ) -> WorkflowSnapshot:
        """An explicit approval survives client disconnect after acceptance."""
        _operator()
        state = await self.get(workflow_id, actor)
        self._authorize(state.plan)
        if self._closing:
            raise WorkflowUnavailable("Workflow service is shutting down")
        approval = asyncio.create_task(
            self._acquire(workflow_id, actor, digest, resume), context=Context()
        )
        self._starting.add(approval)
        approval.add_done_callback(self._retire_approval)
        return await asyncio.shield(approval)

    def _retire_approval(self, task: asyncio.Task[WorkflowSnapshot]) -> None:
        self._starting.discard(task)
        if not task.cancelled():
            # Observe an admission error even if the client disconnected.
            task.exception()

    async def _acquire(
        self, workflow_id: str, actor: str, digest: str, resume: bool
    ) -> WorkflowSnapshot:
        approved, lease = await asyncio.to_thread(
            self.store.acquire, workflow_id, actor, digest, resume=resume
        )
        if approved.terminal:
            return approved
        key = workflow_id, actor, lease
        if self._closing:
            return await asyncio.to_thread(
                self.store.update, *key, transitions.interrupt
            )
        self._running[key] = asyncio.create_task(
            self._drive(approved, lease), name=f"audit-{workflow_id}"
        )
        self._running[key].add_done_callback(lambda _: self._running.pop(key, None))
        return approved

    async def _drive(self, approved: WorkflowSnapshot, lease: str) -> None:
        worker = AgentWorker(self.core, self._authorize)
        with isolated_approval_owner():
            try:
                await WorkflowScheduler(self.store, worker).run(approved, lease)
            except Exception as error:
                logger.error(
                    "Audit worker stopped workflow_id=%s cause=%s",
                    approved.plan.workflow_id,
                    type(error).__name__,
                )

    async def signal(
        self,
        workflow_id: str,
        actor: str,
        action: str,
        *,
        digest: str | None = None,
        feedback: str | None = None,
    ) -> WorkflowSnapshot:
        """Never infer approval from a signal or restore background work implicitly."""
        _operator()
        if action == "resume":
            if not digest or feedback is not None:
                raise WorkflowError("Resume requires the approved plan digest")
            return await self.approve(workflow_id, actor, digest, resume=True)
        if digest is not None or (feedback is not None and action != "inject_feedback"):
            raise WorkflowError("Invalid signal payload")
        await self.get(workflow_id, actor)
        return await asyncio.to_thread(
            self.store.signal, workflow_id, actor, action, feedback
        )

    async def close(self) -> None:
        """Drain admissions and workers, including tasks cancelled before entry."""
        self._closing = True
        if self._starting:
            await asyncio.gather(*tuple(self._starting), return_exceptions=True)
        running = self._running.copy()
        for task in running.values():
            task.cancel()
        if running:
            await asyncio.gather(*running.values(), return_exceptions=True)
        for key in running:
            try:
                await asyncio.to_thread(self.store.update, *key, transitions.interrupt)
            except WorkflowError:
                logger.debug("Audit lease already released workflow_id=%s", key[0])


def workflows_for(core: Any) -> DynamicWorkflowService:
    """Construct the service lazily only after a credential has been verified."""
    service = vars(core).get(_KEY)
    if service is None:
        if not getattr(getattr(core, "project_manager", None), "storage", None):
            raise WorkflowUnavailable("Local workflow storage is unavailable")
        service = DynamicWorkflowService(core)
        setattr(core, _KEY, service)
    return service


async def close_workflows(core: Any) -> None:
    """Stop owned workers before closing their child runtimes and sessions."""
    service = getattr(core, "__dict__", {}).get(_KEY)
    if service is not None:
        await service.close()
        delattr(core, _KEY)
