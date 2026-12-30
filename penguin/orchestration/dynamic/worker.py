"""Bind each workflow attempt to one private, read-only AgentExecutor turn."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.multi.disposal import release_runtime
from penguin.multi.outcomes import AgentState, ChildExecutionOutcome
from penguin.multi.spawn import AgentAdmissionService
from penguin.system.execution_context import ExecutionContext, execution_context_scope

from .records import StepResult
from .schema import WorkflowError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from penguin.multi.executor import AgentTask
    from penguin.multi.records import AgentRuntimeSpec

    from .records import WorkflowStepRun
    from .schema import WorkflowPlan

__all__ = ["AgentWorker", "AuditScope"]


@dataclass(frozen=True)
class AuditScope:
    """Bind the operational scope without storing credentials or endpoint URLs."""

    directory: Path
    provider: str
    model: str
    client_preference: str
    endpoint_digest: str
    policy_digest: str

    @classmethod
    def resolve(cls, directory: Path, model: Any, policy: dict[str, Any]) -> AuditScope:
        """Freeze the active operator-authorized model, root and permission policy."""
        base = str(model.api_base or "").strip().rstrip("/")
        return cls(
            directory.resolve(strict=True),
            model.provider,
            model.model,
            model.client_preference,
            hashlib.sha256(base.encode()).hexdigest(),
            hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest(),
        )

    @property
    def fingerprint(self) -> str:
        """Cover the actual dispatch identity in the approvable plan digest."""
        data = json.dumps(
            [
                str(self.directory),
                self.provider,
                self.model,
                self.client_preference,
                self.endpoint_digest,
                self.policy_digest,
            ]
        )
        return hashlib.sha256(data.encode()).hexdigest()

    def check_child(
        self, child: AgentRuntimeSpec, plan: WorkflowPlan, run: WorkflowStepRun
    ) -> None:
        """Check effective runtime values before the first provider invocation."""
        requested = plan.by_id[run.step_id]
        if (
            not child.single_turn
            or child.agent_id != run.agent_id
            or child.request_id != run.run_id
            or not child.session_id
            or child.session_id == plan.source_session_id
            or child.root_session_id != plan.source_session_id
            or child.parent_session_id != plan.source_session_id
            or child.options.get("share_session") is not False
            or child.options.get("share_context_window") is not False
            or child.options.get("context_policy") != "task"
            or child.tool_policy is None
            or set(child.tool_policy) != set(requested.allowed_tools)
            or child.agent_mode != "plan"
            or not child.directory
            or Path(child.directory).resolve(strict=True) != self.directory
            or any(
                child.model.get(name) != getattr(self, name)
                for name in (
                    "provider",
                    "model",
                    "client_preference",
                    "endpoint_digest",
                )
            )
            or not 0
            < (child.model.get("max_output_tokens") or 0)
            <= requested.token_budget
        ):
            raise WorkflowError("Child execution scope differs from the approved plan")


def _outcome(task: AgentTask) -> StepResult:
    """Never treat an incomplete, uncertain or partial turn as an artifact."""
    raw = task.raw_result if isinstance(task.raw_result, dict) else {}
    usage = ChildExecutionOutcome.observe(task).usage
    total = max(
        usage.get("total_tokens", 0),
        usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
    )
    tokens = total or None
    outcome = task.outcome
    if (
        not outcome
        or outcome.uncertain
        or task.persistence_error
        or task.metadata.get("cleanup_failed")
    ):
        return StepResult("interrupted", reported_tokens=tokens)
    if raw.get("status") == "waiting_input" and not raw.get("error"):
        return StepResult("waiting_input", reported_tokens=tokens)
    if task.state == AgentState.TIMED_OUT:
        return StepResult("timed_out", reported_tokens=tokens)
    if task.state in (AgentState.CANCELLED, AgentState.ABORTED):
        return StepResult("cancelled", reported_tokens=tokens)
    if raw.get("status") == "budget_limited":
        return StepResult("failed", reported_tokens=tokens)
    if task.state == AgentState.UNKNOWN or outcome.partial:
        return StepResult("interrupted", reported_tokens=tokens)
    if task.state != AgentState.COMPLETED:
        return StepResult("failed", reported_tokens=tokens, retryable=outcome.retryable)
    text = raw.get("assistant_response")
    if (
        not isinstance(text, str)
        or raw.get("error")
        or raw.get("pending_tool_call")
        or raw.get("finish_reason") not in ("stop", None)
    ):
        return StepResult("failed", reported_tokens=tokens)
    return StepResult("completed", text, tokens)


class AgentWorker:
    """The coordinator alone releases a durable child and consumes its result."""

    def __init__(
        self, core: Any, authorize: Callable[[WorkflowPlan], AuditScope]
    ) -> None:
        self.core = core
        self.authorize = authorize

    async def execute(
        self,
        plan: WorkflowPlan,
        run: WorkflowStepRun,
        prompt: str,
        admitted: Callable[[str, str], Awaitable[None]],
    ) -> StepResult:
        """Bind an immutable task and session before opening the child's gate."""
        scope = self.authorize(plan)
        spec = plan.by_id[run.step_id]
        if (
            scope.fingerprint != plan.scope_fingerprint
            or not asyncio.iscoroutinefunction(
                getattr(self.core, "run_agent_prompt_in_session", None)
            )
        ):
            raise WorkflowError("The approved workflow scope is unavailable")
        root = str(scope.directory)
        context = ExecutionContext(
            # The conversation identifies the owning tree. No interactive parent
            # session is subscribed to the child's raw lifecycle messages.
            conversation_id=plan.source_session_id,
            agent_id="default",
            request_id=run.run_id,
            agent_mode="plan",
            directory=root,
            project_root=root,
            workspace_root=root,
            allowed_roots=(root,),
            permission_mode="read_only",
            subagents_enabled=False,
        )
        with execution_context_scope(context):
            service = AgentAdmissionService(self.core)
            if not service.tree.store or service.tree.root_id != plan.source_session_id:
                raise WorkflowError("Workflow requires the original durable agent tree")
            receipt = service.admit_once(
                {
                    "id": run.agent_id,
                    "parent": "default",
                    "request_id": run.run_id,
                    "context_policy": "task",
                    "share_session": False,
                    "share_context_window": False,
                    "default_tools": list(spec.allowed_tools),
                    "execution_timeout": spec.timeout_seconds,
                    "model_output_max_tokens": min(4096, spec.token_budget // 2),
                    "initial_prompt": prompt,
                    "background": True,
                }
            )
            task, runtime = receipt.task, receipt.spec
            if not task or receipt.replayed:
                raise WorkflowError("A workflow step requires a fresh child attempt")
            executor = service.tree.executor
            try:
                scope.check_child(runtime, plan, run)
                if not runtime.session_id or task.task_id != runtime.initial_task_id:
                    raise WorkflowError("Child attempt identity changed")
                task.token_budget = spec.token_budget
                await admitted(task.task_id, runtime.session_id)
                if self.authorize(plan) != scope:
                    raise WorkflowError("The approved workflow scope changed")
                task.ready.set()
                await executor.wait_for_records([task])
                if task.persistence_error:
                    executor.retry_pending_writes()
                return _outcome(task)
            finally:
                if not task.state.terminal:
                    await executor.cancel_task(task.task_id)
                release_runtime(service.tree, runtime, archive=True)
