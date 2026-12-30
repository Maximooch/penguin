"""Workflow Orchestrator for Penguin.

This module orchestrates task execution by selecting the next available task
and delegating it to the appropriate executor.
"""

import asyncio
import logging
import uuid
from typing import Any, Dict, Optional

from penguin.runtime.evidence import record_usage, record_validation
from penguin.runtime.execution import execute_claim

from .claims import acquire_task
from .gate_commands import run_recipe
from .manager import ProjectManager
from .task_executor import ProjectTaskExecutor
from .validation_manager import ValidationManager
from .git_manager import GitManager
from .models import TaskPhase, TaskStatus

logger = logging.getLogger(__name__)


class WorkflowOrchestrator:
    """Orchestrates the selection and execution of tasks."""
    
    def __init__(
        self,
        project_manager: ProjectManager,
        task_executor: ProjectTaskExecutor,
        validation_manager: ValidationManager,
        git_manager: GitManager,
    ):
        """Initialize the workflow orchestrator.
        
        Args:
            project_manager: For accessing project/task data.
            task_executor: For running individual tasks.
            validation_manager: For validating task completion.
            git_manager: For creating pull requests.
        """
        self.project_manager = project_manager
        self.task_executor = task_executor
        self.validation_manager = validation_manager
        self.git_manager = git_manager
        logger.info("WorkflowOrchestrator initialized.")

        self._debug_enabled = True

    def _debug(self, message: str) -> None:
        """Log a debug message if debugging is enabled."""
        if self._debug_enabled:
            logger.debug("[WorkflowOrchestrator DEBUG] %s", message)

    async def _execute_use_recipe(self, recipe: Dict[str, Any]) -> Dict[str, Any]:
        """Execute the blueprint with the current runtime's permission checks."""
        run_mode = getattr(self.task_executor, "run_mode", None)
        tools = getattr(getattr(run_mode, "core", None), "tool_manager", None)
        return await run_recipe(recipe, tools, self.project_manager.workspace_path)

    async def run_next_task(self, project_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Finds the next task, executes it, validates it, and creates a PR.

        This is the core method for the MVP's orchestration logic, tying
        all the components together.
            
        Returns:
            A dictionary with the execution result, or None if no task was found.
        """
        logger.info("Orchestrator looking for the next available task.")
        self._debug("run_next_task invoked – fetching next task")
        task = await self.project_manager.get_next_task_async(project_id=project_id)

        self._debug(f"get_next_task_async returned: {task!r}")

        if not task:
            logger.info("No available tasks to run.")
            return None

        logger.info(f"Found next task: '{task.title}' (ID: {task.id})")
        self._debug(f"Working on task '{task.title}' (ID: {task.id})")
        workflow_result = {"task_id": task.id, "task_title": task.title}

        owner = None

        async def enter_phase(task_id: str, phase: TaskPhase, reason: str) -> None:
            updated = await self.project_manager.update_task_phase_async(
                task_id, phase, reason, **({"claim_id": owner} if owner else {})
            )
            if updated is False:
                raise RuntimeError("Lost task ownership before phase transition")

        def settle(task_id: str, status: TaskStatus, reason: str | None = None) -> bool:
            if owner:
                return self.project_manager.release_task_claim(
                    task_id, owner, failed=status == TaskStatus.FAILED, reason=reason
                )
            if reason is None:
                return self.project_manager.update_task_status(task_id, status)
            return self.project_manager.update_task_status(task_id, status, reason)

        try:
            if isinstance(self.project_manager, ProjectManager):
                owner = f"workflow-{uuid.uuid4().hex}"
                claimed = await acquire_task(self.project_manager, task.id, owner)
                if claimed is None:
                    return None
                task = claimed
            elif not self.project_manager.update_task_status(task.id, TaskStatus.RUNNING):
                return None
            await enter_phase(
                task.id,
                TaskPhase.IMPLEMENT,
                "Task claimed by orchestrator; starting implementation.",
            )
            logger.info(f"Task '{task.title}' marked as RUNNING")
            self._debug("Task status set to RUNNING and phase set to IMPLEMENT")

            # 2. Execute the task
            self._debug("Executing task via ProjectTaskExecutor")
            exec_result = await execute_claim(
                self.project_manager, task.id, owner,
                lambda: self.task_executor.execute_task(task),
            )
            self._debug(f"Execution result: {exec_result}")
            executor_status = exec_result.get("status")
            if (
                executor_status is None
                or not isinstance(executor_status, str)
                or executor_status.strip() == ""
            ):
                raise ValueError(
                    f"Malformed executor result for task {task.id} ({task.title}): {exec_result!r}"
                )
            if executor_status == "error":
                raise Exception(f"Task execution failed: {exec_result['message']}")

            if executor_status not in {"completed", "pending_review", "success"}:
                logger.info(
                    "Task '%s' returned non-terminal executor status '%s'; leaving workflow in RUNNING.",
                    task.title,
                    executor_status,
                )
                return {
                    "task_id": task.id,
                    "task_title": task.title,
                    "status": executor_status,
                    "message": exec_result.get("message", "Task execution returned a non-terminal status."),
                    "run_mode_completion_type": exec_result.get("run_mode_completion_type"),
                    "run_mode_result": exec_result.get("run_mode_result"),
                    "final_status": TaskStatus.RUNNING.value,
                }

            changed_files = exec_result.get("changed_files", [])

            # 3. Reload task and validate the post-execution state.
            # RunMode no longer owns terminal project-task transitions.
            updated_task = self.project_manager.get_task(task.id)
            self._debug(f"Reloaded task after execution: {updated_task!r}")
            if not updated_task:
                raise Exception(f"Task {task.id} not found after execution")

            if updated_task.status in [TaskStatus.FAILED, TaskStatus.CANCELLED]:
                logger.warning(f"Task '{task.title}' ended with status {updated_task.status.value}")
                return {
                    "task_id": task.id,
                    "task_title": task.title,
                    "status": updated_task.status.value,
                    "message": f"Task ended with status {updated_task.status.value}"
                }

            # 4. Only proceed with validation if task is still RUNNING
            if updated_task.status == TaskStatus.RUNNING:
                await enter_phase(
                    task.id,
                    TaskPhase.TEST,
                    "Implementation finished; running validation checks.",
                )
                validation_result = await execute_claim(
                    self.project_manager, task.id, owner,
                    lambda: self.validation_manager.validate_task_completion(task, changed_files),
                )
                workflow_result["validation"] = validation_result

                if (
                    validation_result.get("validated") is not True
                    or (
                        not owner
                        and validation_result.get("acceptance_criteria_gate_passed", True)
                        is not True
                    )
                ):
                    # Validation failed - mark as failed
                    success = settle(
                        task.id, TaskStatus.FAILED
                    )
                    if not success:
                        logger.error(f"Failed to update task status to FAILED for task {task.id}")
                    return {
                        "task_id": task.id,
                        "task_title": task.title,
                        "status": "validation_failed",
                        "validation_result": validation_result
                    }

                if owner:
                    await asyncio.to_thread(
                        record_validation, self.project_manager.storage,
                        updated_task, owner, validation_result,
                    )

                if getattr(updated_task, "recipe", None):
                    await enter_phase(
                        task.id,
                        TaskPhase.USE,
                        "Validation passed; running usage recipe.",
                    )
                    try:
                        resolved_recipe = await self.project_manager.resolve_task_recipe_async(task.id)
                        use_result = await execute_claim(
                            self.project_manager, task.id, owner,
                            lambda: self._execute_use_recipe(resolved_recipe),
                        )
                        workflow_result["use"] = use_result
                    except Exception as exc:
                        success = settle(
                            task.id,
                            TaskStatus.FAILED,
                            f"Usage recipe failed: {exc}",
                        )
                        if not success:
                            logger.error(f"Failed to update task status to FAILED for task {task.id}")
                        return {
                            "task_id": task.id,
                            "task_title": task.title,
                            "status": "use_failed",
                            "final_status": TaskStatus.FAILED.value,
                            "error": str(exc),
                        }

                    if use_result.get("success") is not True:
                        success = settle(
                            task.id,
                            TaskStatus.FAILED,
                            "Usage recipe failed.",
                        )
                        if not success:
                            logger.error(f"Failed to update task status to FAILED for task {task.id}")
                        return {
                            "task_id": task.id,
                            "task_title": task.title,
                            "status": "use_failed",
                            "final_status": TaskStatus.FAILED.value,
                            "use_result": use_result,
                        }

                    if owner:
                        await asyncio.to_thread(
                            record_usage, self.project_manager.storage,
                            updated_task, owner, use_result,
                        )

                await enter_phase(
                    task.id,
                    TaskPhase.VERIFY,
                    "Validation passed; verifying completion artifacts.",
                )

                if owner:
                    verification = await execute_claim(
                        self.project_manager, task.id, owner,
                        lambda: self.validation_manager.verify_task_completion(
                            self.project_manager.storage, task.id, owner,
                        ),
                    )
                    validation_result.update(verification)
                    # Run the full review gate before any publication side effect.
                    await asyncio.to_thread(
                        self.project_manager.mark_task_execution_ready_for_review,
                        task.id, claim_id=owner, dry_run=True,
                        context={"changed_files": changed_files},
                    )

                # 6. Create PR for validated task
                self._debug("Creating pull-request for validated task")
                pr_result = await self.git_manager.create_pr_for_task(
                    task, {**validation_result, "changed_files": changed_files}
                )
                self._debug(f"PR creation result: {pr_result}")

                # 7. Move the task into the canonical review-owned state. The
                # ProjectManager helper owns the coupled DONE/PENDING_REVIEW
                # transition so phase/status invariants stay synchronized.
                await self.project_manager.mark_task_execution_ready_for_review_async(
                    task_id=task.id,
                    executor_id="workflow_orchestrator",
                    response=(
                        exec_result.get("response")
                        or exec_result.get("assistant_response")
                        or exec_result.get("message")
                        or ""
                    ),
                    task_prompt=f"Workflow execution: {task.title}",
                    context={
                        "source": "workflow_orchestrator",
                        "changed_files": changed_files,
                    },
                    **({"claim_id": owner} if owner else {}),
                )
                logger.info(
                    "Task '%s' marked as PENDING_REVIEW after validation. PR: %s",
                    task.title,
                    pr_result.get('pr_url'),
                )

                workflow_result['pr_result'] = pr_result
                workflow_result['final_status'] = TaskStatus.PENDING_REVIEW.value
                return workflow_result
            else:
                # Task is in an unexpected state
                logger.warning(f"Task '{task.title}' in unexpected state {updated_task.status.value} after execution")
            return {
                    "task_id": task.id,
                    "task_title": task.title,
                    "status": updated_task.status.value,
                    "message": f"Task in unexpected state {updated_task.status.value}"
            }
            
        except asyncio.CancelledError:
            # A cancelled run is not a failed task. Hand it back so it can be
            # picked up again instead of staying RUNNING with no owner.
            logger.info("Workflow for task '%s' was cancelled", task.title)
            try:
                current_task = self.project_manager.get_task(task.id)
                if current_task and current_task.status == TaskStatus.RUNNING:
                    settle(
                        task.id, TaskStatus.ACTIVE
                    )
            except Exception as status_error:
                logger.error(
                    "Could not return cancelled task %s to ACTIVE: %s",
                    task.id,
                    status_error,
                )
            raise
        except Exception as e:
            logger.error(f"Workflow for task '{task.title}' failed: {e}", exc_info=True)
            self._debug(f"Exception encountered: {e}")
            
            # Check current task status before attempting to mark as failed
            current_task = self.project_manager.get_task(task.id)
            if current_task and current_task.status not in [TaskStatus.FAILED, TaskStatus.COMPLETED, TaskStatus.CANCELLED]:
                # Only try to mark as failed if not already in a terminal state.
                # The status move can itself be rejected (a task that never
                # reached RUNNING cannot become FAILED); report the original
                # error either way.
                try:
                    settle(
                        task.id, TaskStatus.FAILED
                    )
                    logger.info(f"Task '{task.title}' marked as FAILED due to workflow error")
                except Exception as status_error:
                    logger.error(
                        "Could not mark task %s as FAILED from %s: %s",
                        task.id,
                        current_task.status.value,
                        status_error,
                    )
            else:
                logger.info(f"Task '{task.title}' already in terminal state {current_task.status.value if current_task else 'unknown'}, not changing status")
            
            workflow_result['error'] = str(e)
            workflow_result['final_status'] = 'FAILED'
            return workflow_result

        return workflow_result
