"""Temporal worker for ITUV activities.

The worker registers activities and handles their execution.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from typing import Any

from .activities import WorkflowActivities
from .workflows import ITUVWorkflow

__all__ = ["ITUVWorker", "main", "run_worker"]

logger = logging.getLogger(__name__)

# Check if temporalio is available
try:
    from temporalio.client import Client
    from temporalio.worker import Worker

    TEMPORAL_AVAILABLE = True
except ImportError:
    TEMPORAL_AVAILABLE = False
    Client = None
    Worker = None


class ITUVWorker:
    """Worker for executing ITUV workflow activities."""

    def __init__(
        self,
        client: Client,
        task_queue: str = "penguin-ituv",
        *,
        core: Any = None,
    ):
        """Initialize worker.

        Args:
            client: Temporal client instance.
            task_queue: Task queue name.
            core: Penguin runtime dedicated to this worker's trusted workspace.
        """
        if not TEMPORAL_AVAILABLE:
            raise ImportError(
                "temporalio package not installed. Use uv sync --extra orchestration"
            )

        self.client = client
        self.task_queue = task_queue
        self._core = core
        self._worker: Worker | None = None
        self._running = False

    async def start(self) -> None:
        """Start the worker."""
        if self._running:
            return

        if self._core is None:
            from penguin.web.app import get_or_create_core

            self._core = await asyncio.to_thread(get_or_create_core)
        if not all(
            getattr(self._core, name, None) is not None
            for name in ("engine", "project_manager", "tool_manager")
        ):
            raise RuntimeError("ITUV worker requires a fully initialized core")
        self._worker = Worker(
            self.client,
            task_queue=self.task_queue,
            workflows=[ITUVWorkflow],
            activities=WorkflowActivities(self._core).registered(),
        )
        self._running = True
        try:
            await self._worker.run()
        finally:
            self._running = False

    async def stop(self) -> None:
        """Drain activities before disposing of the worker."""
        if self._running and self._worker is not None:
            await self._worker.shutdown()

    @property
    def running(self) -> bool:
        """Check if worker is running."""
        return self._running


async def run_worker(
    address: str = "localhost:7233",
    namespace: str = "penguin",
    task_queue: str = "penguin-ituv",
) -> None:
    """Run the ITUV worker.

    This is a standalone function for running the worker as a separate process.

    Args:
        address: Temporal server address.
        namespace: Temporal namespace.
        task_queue: Task queue name.
    """
    if not TEMPORAL_AVAILABLE:
        raise ImportError(
            "temporalio package not installed. Use uv sync --extra orchestration"
        )

    # Connect to Temporal
    client = await Client.connect(address, namespace=namespace)

    # Create worker
    worker = ITUVWorker(client, task_queue)

    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown_event.set)
            installed.append(sig)
        except NotImplementedError:
            # Windows asyncio.run handles Ctrl+C by cancelling the main task.
            break
    worker_task = asyncio.create_task(worker.start())
    stopped = asyncio.create_task(shutdown_event.wait())
    try:
        await asyncio.wait((worker_task, stopped), return_when=asyncio.FIRST_COMPLETED)
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        stopped.cancel()
        await asyncio.gather(stopped, return_exceptions=True)
        if worker.running:
            await worker.stop()
        elif not worker_task.done():
            worker_task.cancel()
        await worker_task

    logger.info("Worker stopped")


# CLI entry point
def main() -> None:
    """CLI entry point for running the worker."""
    import argparse

    parser = argparse.ArgumentParser(description="Run ITUV Temporal worker")
    parser.add_argument(
        "--address",
        default="localhost:7233",
        help="Temporal server address",
    )
    parser.add_argument(
        "--namespace",
        default="penguin",
        help="Temporal namespace",
    )
    parser.add_argument(
        "--task-queue",
        default="penguin-ituv",
        help="Task queue name",
    )

    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    asyncio.run(
        run_worker(
            address=args.address,
            namespace=args.namespace,
            task_queue=args.task_queue,
        )
    )


if __name__ == "__main__":
    main()
