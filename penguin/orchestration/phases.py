"""Evidence gates shared by native workflows and Temporal workers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from penguin.project.claims import acquire_task
from penguin.project.exceptions import ValidationError
from penguin.project.gate_commands import CheckTools, run_recipe
from penguin.project.models import Task, TaskPhase, TaskStatus
from penguin.project.phase_limits import default_phase_limits, phase_limit
from penguin.project.validation_manager import ValidationManager
from penguin.runtime.evidence import record_changes, record_usage, record_validation
from penguin.runtime.execution import RunStopped, execute_claim
from penguin.runtime.time_limits import InvocationExpired, invocation

from .backend import WorkflowPhase

if TYPE_CHECKING:
    from penguin.project.manager import ProjectManager

__all__ = ["PHASES", "ITUVRunner"]

PHASES = (
    WorkflowPhase.IMPLEMENT,
    WorkflowPhase.TEST,
    WorkflowPhase.USE,
    WorkflowPhase.VERIFY,
)


@dataclass(frozen=True)
class ITUVRunner:
    """Bind immutable worker dependencies to one project task and claim."""

    manager: ProjectManager
    engine: Any
    tools: CheckTools | None
    task_id: str
    owner: str

    @classmethod
    def from_core(cls, core: Any, task_id: str, owner: str) -> ITUVRunner:
        """Capture the worker's runtime before any asynchronous handoff."""
        manager = getattr(core, "project_manager", None)
        if manager is None:
            raise ValidationError("No project manager is available")
        return cls(
            manager,
            getattr(core, "engine", None),
            getattr(core, "tool_manager", None),
            task_id,
            owner,
        )

    async def claim(self) -> Task:
        """Acquire an active, eligible task exactly once."""
        if self.engine is None:
            raise ValidationError("No engine is available for implementation")
        task = await acquire_task(self.manager, self.task_id, self.owner)
        if task is None:
            raise ValidationError("Task is missing, blocked or already claimed")
        return task

    async def release(self, *, failed: bool) -> None:
        """Never change a task that was already submitted or reassigned."""
        await asyncio.to_thread(
            self.manager.release_task_claim, self.task_id, self.owner, failed=failed
        )

    async def _owned_task(self) -> Task:
        task = await self.manager.get_task_async(self.task_id)
        if task is None or not self.manager.owns_task(task, self.owner):
            raise ValidationError("Task claim no longer belongs to this workflow")
        return task

    async def execute(
        self,
        phase: WorkflowPhase,
        evidence: dict[str, dict[str, Any]],
        *,
        operator_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Advance only the current owner's task and collect compact evidence."""
        if phase not in PHASES or set(evidence) != {
            p.value for p in PHASES[: PHASES.index(phase)]
        }:
            raise ValidationError("Missing or out-of-order phase evidence")
        task = await self._owned_task()
        seconds = phase_limit(
            task.metadata,
            phase.value,
            default_phase_limits()[phase.value]
            if operator_seconds is None
            else operator_seconds,
        )
        try:
            async with invocation(None, None, timedelta(seconds=seconds)):
                return await execute_claim(
                    self.manager,
                    task.id,
                    self.owner,
                    lambda: self._execute_owned(task, phase, evidence),
                )
        except InvocationExpired as exc:
            raise ValidationError(f"{phase.value} timed out after {seconds}s") from exc
        except RunStopped as exc:
            if exc.decision.status == "timed_out":
                raise ValidationError("Task execution budget was reached") from exc
            raise

    async def _execute_owned(
        self, task: Task, phase: WorkflowPhase, evidence: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        if not await self.manager.update_task_phase_async(
            task.id, TaskPhase(phase.value), claim_id=self.owner
        ):
            raise ValidationError("Could not record the phase for this owner")
        if phase == WorkflowPhase.IMPLEMENT:
            return await self._implement(task)
        if phase == WorkflowPhase.TEST:
            return await self._test(task)
        if phase == WorkflowPhase.USE:
            if not task.recipe:
                return {"applicable": False, "steps": 0}
            recipe = await self.manager.resolve_task_recipe_async(task.id)
            if not recipe or recipe.get("name") != task.recipe:
                raise ValidationError("Declared usage recipe could not be resolved")
            usage = await run_recipe(recipe, self.tools, self.manager.workspace_path)
            if usage["success"] is not True:
                raise ValidationError("A usage check failed")
            await asyncio.to_thread(
                record_usage, self.manager.storage, task, self.owner, usage
            )
            return {"applicable": True, "passed": True, "steps": len(usage["steps"])}
        summary = self._verify(task, evidence)
        verification = await ValidationManager.verify_task_completion(
            self.manager.storage, task.id, self.owner
        )
        if (
            verification["executed"] != evidence["test"]["executed"]
            or verification["usage_steps"] != evidence["use"]["steps"]
        ):
            raise ValidationError("Workflow summaries disagree with persisted evidence")
        return {
            **summary,
            "manual_review_count": verification["manual_review_count"],
            "acceptance_fully_verified": verification["acceptance_fully_verified"],
        }

    async def _implement(self, task: Task) -> dict[str, Any]:
        criteria = "\n".join(f"- {item}" for item in task.acceptance_criteria)
        prompt = f"Implement the following task.\n{task.title}\n{task.description}"
        if criteria:
            prompt += f"\nAcceptance criteria\n{criteria}"
        result = await self.engine.run_task(
            task_prompt=prompt,
            task_name=f"IMPLEMENT: {task.title}",
            task_context={"phase": "implement", "task_id": task.id},
        )
        if (
            not isinstance(result, dict)
            or result.get("status") not in ("pending_review", "completed")
            or result.get("finish_status") != "done"
            or result.get("error")
        ):
            raise ValidationError("Engine did not signal completed implementation")
        await asyncio.to_thread(
            record_changes, self.manager.storage, task, self.owner, result
        )
        return {"finished": True, "criteria_count": len(task.acceptance_criteria)}

    async def _test(self, task: Task) -> dict[str, Any]:
        if self.tools is None:
            raise ValidationError("Tests require a permission-aware tool manager")
        validator = ValidationManager(self.manager.workspace_path, tools=self.tools)
        # Engine text cannot declare a narrower test selection.
        result = await validator.validate_task_completion(task, changed_files=[])
        evidence = result.get("evidence") or {}
        if (
            result.get("validated") is not True
            or evidence.get("pytest_exit_code") != 0
            or evidence.get("tests_passed") is not True
            or type(evidence.get("executed")) is not int
            or evidence["executed"] <= 0
        ):
            raise ValidationError("Tests did not produce passing execution evidence")
        await asyncio.to_thread(
            record_validation, self.manager.storage, task, self.owner, result
        )
        return {
            "executed": evidence["executed"],
            "passed": True,
            "criteria_count": len(result["acceptance_criteria_results"]),
        }

    @staticmethod
    def _verify(task: Task, evidence: dict[str, dict[str, Any]]) -> dict[str, Any]:
        implementation, tests, usage = (evidence[p.value] for p in PHASES[:3])
        if (
            implementation.get("finished") is not True
            or tests.get("passed") is not True
            or type(tests.get("executed")) is not int
            or tests["executed"] < 1
            or implementation.get("criteria_count") != len(task.acceptance_criteria)
            or tests.get("criteria_count") != len(task.acceptance_criteria)
            or usage.get("applicable") is not bool(task.recipe)
            or type(usage.get("steps")) is not int
            or (
                task.recipe
                and (usage.get("passed") is not True or usage.get("steps", 0) < 1)
            )
        ):
            raise ValidationError("Required workflow evidence is missing")
        return {"review_required": True, "verified": True}

    async def submit(self, evidence: dict[str, dict[str, Any]]) -> None:
        """Stop at review. Only the project's review flow may approve a task."""
        task = await self._owned_task()
        self._verify(task, evidence)
        if (
            task.phase != TaskPhase.VERIFY
            or evidence.get("verify", {}).get("verified") is not True
        ):
            raise ValidationError("Verification has not finished")
        submitted = await self.manager.mark_task_execution_ready_for_review_async(
            task.id,
            executor_id="ituv",
            claim_id=self.owner,
            response="Implementation and automated checks passed. Review required.",
            context={"workflow_id": self.owner, "evidence": evidence},
        )
        if (
            submitted.status != TaskStatus.PENDING_REVIEW
            or submitted.phase != TaskPhase.DONE
        ):
            raise ValidationError("The project rejected the review submission")
