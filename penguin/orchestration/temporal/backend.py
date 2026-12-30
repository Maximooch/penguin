"""Temporal orchestration backend implementation.

Provides durable workflow execution via Temporal with:
- Bounded phase attempts and idempotent claim cleanup
- Signals for pause/resume/cancel
- Queries for status and artifacts
- State persistence that survives restarts
"""

import logging
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..backend import (
    OrchestrationBackend,
    PhaseResult,
    WorkflowInfo,
    WorkflowPhase,
    WorkflowResult,
    WorkflowStatus,
)
from ..config import OrchestrationConfig
from ..state import WorkflowState, WorkflowStateStorage
from .client import TemporalClient
from .workflows import ITUVWorkflow, ITUVWorkflowInput

__all__ = ["TemporalBackend"]

logger = logging.getLogger(__name__)

# Check if temporalio is available
try:
    from temporalio.client import Client
    from temporalio.common import WorkflowIDReusePolicy

    TEMPORAL_AVAILABLE = True
except ImportError:
    TEMPORAL_AVAILABLE = False
    Client = None
    WorkflowIDReusePolicy = None


class TemporalBackend(OrchestrationBackend):
    """Temporal-based orchestration backend for durable ITUV workflows."""

    def __init__(
        self,
        config: OrchestrationConfig,
        storage_path: Path,
    ):
        """Initialize Temporal backend.

        Args:
            config: Orchestration configuration.
            storage_path: Path to SQLite database for local state tracking.
        """
        if not TEMPORAL_AVAILABLE:
            raise ImportError(
                "temporalio package not installed. Use uv sync --extra orchestration"
            )

        self.config = config
        self.storage = WorkflowStateStorage(storage_path)

        # Temporal client (lazy initialization)
        self._temporal_client: TemporalClient | None = None
        self._client: Client | None = None

        logger.info("TemporalBackend initialized")

    async def _get_client(self) -> Client:
        """Get or create Temporal client."""
        if self._client is None:
            self._temporal_client = TemporalClient(
                address=self.config.temporal.address,
                namespace=self.config.temporal.namespace,
                auto_start=self.config.temporal.auto_start,
            )
            self._client = await self._temporal_client.connect()
        return self._client

    async def start_workflow(
        self,
        task_id: str,
        blueprint_id: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> str:
        """Start an ITUV workflow for a task."""
        client = await self._get_client()

        workflow_id = f"ituv-{task_id}-{uuid.uuid4().hex}"
        now = datetime.utcnow()

        # Never pass untrusted request settings, shell commands or credentials
        # into the durable history. Operator limits belong to the worker.
        workflow_config = {"phase_timeouts": dict(self.config.phase_timeouts)}

        # Create workflow input
        workflow_input = ITUVWorkflowInput(
            task_id=task_id,
            blueprint_id=blueprint_id,
            config=workflow_config,
        )

        # Start workflow
        await client.start_workflow(
            ITUVWorkflow.run,
            workflow_input,
            id=workflow_id,
            task_queue=self.config.temporal.task_queue,
            execution_timeout=timedelta(
                seconds=self.config.temporal.workflow_execution_timeout
            ),
            run_timeout=timedelta(seconds=self.config.temporal.workflow_run_timeout),
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        )

        # Track locally
        state = WorkflowState(
            workflow_id=workflow_id,
            task_id=task_id,
            blueprint_id=blueprint_id,
            status=WorkflowStatus.RUNNING,
            phase=WorkflowPhase.IMPLEMENT,
            started_at=now,
            updated_at=now,
            config=workflow_config,
        )
        self.storage.save_state(state)

        logger.info(f"Started Temporal workflow {workflow_id} for task {task_id}")
        return workflow_id

    async def get_workflow_status(self, workflow_id: str) -> WorkflowInfo | None:
        """Get current status of a workflow."""
        # First check local state
        state = self.storage.get_state(workflow_id)
        if not state:
            return None

        # Try to get live status from Temporal
        try:
            client = await self._get_client()
            handle = client.get_workflow_handle(workflow_id)

            # Query workflow status
            status = await handle.query(ITUVWorkflow.get_status)

            # Update local state
            state.phase = WorkflowPhase(status["phase"])
            state.progress = status["progress"]

            if status["phase"] == "cancelled":
                state.status = WorkflowStatus.CANCELLED
            elif status["paused"]:
                state.status = WorkflowStatus.PAUSED
            elif status["phase"] == "completed":
                state.status = WorkflowStatus.COMPLETED
            elif status["phase"] == "failed":
                state.status = WorkflowStatus.FAILED
                state.error_message = status.get("error_message")
            else:
                state.status = WorkflowStatus.RUNNING

            state.updated_at = datetime.utcnow()
            self.storage.save_state(state)

        except Exception as e:
            logger.debug(f"Could not query Temporal workflow {workflow_id}: {e}")

        return state.to_info()

    async def get_workflow_result(self, workflow_id: str) -> WorkflowResult | None:
        """Get the final result of a completed workflow."""
        state = self.storage.get_state(workflow_id)
        if not state:
            return None

        # Try to get result from Temporal
        try:
            client = await self._get_client()
            handle = client.get_workflow_handle_for(ITUVWorkflow.run, workflow_id)
            result = await handle.result()

            # Update local state
            state.phase = WorkflowPhase(result.phase.value)
            if state.phase == WorkflowPhase.CANCELLED:
                state.status = WorkflowStatus.CANCELLED
            elif result.success is True and state.phase == WorkflowPhase.COMPLETED:
                state.status = WorkflowStatus.COMPLETED
            else:
                state.status = WorkflowStatus.FAILED
            state.phase_results = [
                PhaseResult(
                    phase=WorkflowPhase(item["phase"]),
                    success=item["success"],
                    started_at=datetime.fromisoformat(item["started_at"]),
                    completed_at=datetime.fromisoformat(item["completed_at"]),
                    artifacts=item.get("artifacts", {}),
                    error_message=item.get("error_message"),
                )
                for item in result.phase_results
                if item.get("started_at") and item.get("completed_at")
            ]
            if state.status == WorkflowStatus.COMPLETED:
                state.progress = 100
            state.artifacts = result.artifacts
            state.error_message = result.error_message
            state.completed_at = datetime.utcnow()
            self.storage.save_state(state)

            # Calculate duration
            duration = 0.0
            if state.started_at and state.completed_at:
                duration = (state.completed_at - state.started_at).total_seconds()

            return WorkflowResult(
                workflow_id=workflow_id,
                task_id=state.task_id,
                status=state.status,
                phase_results=state.phase_results,
                total_duration_sec=duration,
                artifacts=result.artifacts,
                error_message=result.error_message,
            )

        except Exception as e:
            logger.error(f"Could not get Temporal workflow result {workflow_id}: {e}")
            return None

    async def signal_workflow(
        self,
        workflow_id: str,
        signal: str,
        payload: dict[str, Any] | None = None,
    ) -> bool:
        """Send a signal to a running workflow."""
        state = self.storage.get_state(workflow_id)
        if not state or state.status in {
            WorkflowStatus.COMPLETED,
            WorkflowStatus.CANCELLED,
            WorkflowStatus.FAILED,
        }:
            return False
        try:
            client = await self._get_client()
            handle = client.get_workflow_handle(workflow_id)

            if signal == "pause":
                await handle.signal(ITUVWorkflow.pause)
            elif signal == "resume":
                await handle.signal(ITUVWorkflow.resume)
            elif signal == "cancel":
                await handle.signal(ITUVWorkflow.cancel)
            elif signal == "inject_feedback":
                await handle.signal(ITUVWorkflow.inject_feedback, payload or {})
            else:
                logger.warning(f"Unknown signal: {signal}")
                return False

            logger.info(f"Sent signal '{signal}' to workflow {workflow_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to signal workflow {workflow_id}: {e}")
            return False

    async def query_workflow(
        self,
        workflow_id: str,
        query: str,
    ) -> Any | None:
        """Query a running workflow for information."""
        try:
            client = await self._get_client()
            handle = client.get_workflow_handle(workflow_id)

            if query == "status":
                return await handle.query(ITUVWorkflow.get_status)
            elif query == "progress":
                return await handle.query(ITUVWorkflow.get_progress)
            elif query == "artifacts":
                return await handle.query(ITUVWorkflow.get_artifacts)
            elif query == "phase_results":
                return await handle.query(ITUVWorkflow.get_phase_results)
            else:
                logger.warning(f"Unknown query: {query}")
                return None

        except Exception as e:
            logger.error(f"Failed to query workflow {workflow_id}: {e}")
            return None

    async def cancel_workflow(self, workflow_id: str) -> bool:
        """Cancel a running workflow."""
        # Do not hard-cancel the workflow after signalling. Its release
        # activity must run before a cancellation is reported as terminal.
        return await self.signal_workflow(workflow_id, "cancel")

    async def list_workflows(
        self,
        project_id: str | None = None,
        status_filter: list[WorkflowStatus] | None = None,
        limit: int = 100,
    ) -> list[WorkflowInfo]:
        """List workflows with optional filtering."""
        # Use local storage for listing
        states = self.storage.list_states(project_id, status_filter, limit)
        return [s.to_info() for s in states]

    async def cleanup_completed(
        self,
        older_than_days: int = 30,
    ) -> int:
        """Clean up old completed workflows."""
        return self.storage.cleanup_old(older_than_days)
