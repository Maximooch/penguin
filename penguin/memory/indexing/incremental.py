"""
Incremental Indexer

Orchestrates the process of scanning directories, processing files,
and adding them to the memory provider.
"""

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from penguin.memory.providers.base import MemoryProvider

from .metadata import IndexMetadata
from .processors import (
    ContentProcessor,
    GenericTextProcessor,
    MarkdownProcessor,
    PythonCodeProcessor,
)

__all__ = ["IncrementalIndexer"]

logger = logging.getLogger(__name__)


class IncrementalIndexer:
    """
    Efficiently indexes files in a workspace by processing only new or
    changed files.
    """

    def __init__(
        self,
        provider: MemoryProvider,
        config: dict[str, Any],
        *,
        path_filter: Callable[[Path], bool] | None = None,
    ) -> None:
        self.provider = provider
        self.config = config
        self._path_filter = path_filter
        self.workspace_path = Path(config.get("workspace_path", ".")).resolve()

        # Initialize metadata manager
        metadata_file = self.workspace_path / ".penguin_index.json"
        self.metadata = IndexMetadata(metadata_file)

        # Initialize content processors (with priority)
        self.processors: list[ContentProcessor] = [
            PythonCodeProcessor(),
            MarkdownProcessor(),
            GenericTextProcessor(),  # Fallback
        ]

        self._queue = asyncio.Queue()
        self._workers: list[asyncio.Task] = []
        self._failed = 0

    async def start_workers(self, num_workers: int = 4) -> None:
        """Start workers once for a scan."""
        if self._workers or num_workers < 1:
            raise ValueError("A scan needs a fresh pool with at least one worker")
        self._failed = 0
        self._workers = [
            asyncio.create_task(self._worker(), name="penguin-memory-index-worker")
            for _ in range(num_workers)
        ]

    async def stop_workers(self, *, drain: bool = True) -> None:
        """Finish queued work or abort, always releasing the worker pool."""
        if not self._workers:
            return
        joined = asyncio.create_task(self._queue.join())
        try:
            if drain:
                done, _ = await asyncio.wait(
                    [joined, *self._workers], return_when=asyncio.FIRST_COMPLETED
                )
                if any(worker in done for worker in self._workers):
                    raise RuntimeError("Memory indexing worker exited unexpectedly")
        finally:
            tasks = [joined, *self._workers]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._workers.clear()
            while not self._queue.empty():
                self._queue.get_nowait()
                self._queue.task_done()
        if drain and self._failed:
            raise RuntimeError(f"Memory indexing failed for {self._failed} files")

    async def _worker(self):
        """The worker task that processes files from the queue."""
        while True:
            file_path = await self._queue.get()
            try:
                await self._process_file(file_path)
            except Exception:
                self._failed += 1
                logger.exception("Failed to index a workspace file")
            finally:
                self._queue.task_done()

    def add_to_queue(self, file_path: str):
        """Add a file to the processing queue."""
        self._queue.put_nowait(file_path)

    def remove_from_index(self, file_path: str):
        """Remove a file from the memory provider and metadata."""
        # This needs to be implemented based on how memory IDs are stored/retrieved
        # For now, we'll just remove metadata.
        # A lookup from file_path to memory_id would be needed.
        logger.info(f"File {file_path} deleted. Removing from metadata.")
        self.metadata.remove_file_metadata(file_path)
        # To fully remove from the provider, we'd need to:
        # memory_id = self.metadata.get_memory_id_for_file(file_path)
        # await self.provider.delete_memory(memory_id)

    async def sync_directory(self, directory: str, force_full: bool = False) -> None:
        """Keep filesystem traversal and content hashing off the event loop."""
        root = Path(directory)
        paths = await asyncio.to_thread(self._changed_files, root, force_full)
        for file_path in paths:
            self.add_to_queue(file_path)

    def _changed_files(self, root: Path, force_full: bool) -> list[str]:
        if not root.is_dir():
            return []
        model = self.provider.embedding_model
        root = root.resolve()
        return [
            str(path)
            for path in root.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and path.resolve().is_relative_to(root)
            and (self._path_filter is None or self._path_filter(path))
            and (force_full or self.metadata.needs_indexing(str(path), model))
        ]

    async def _process_file(self, file_path: str):
        """
        Process a single file: select a processor, extract content, and add to memory.
        """
        if self._path_filter is not None and not self._path_filter(Path(file_path)):
            return
        logger.debug(f"Processing file: {file_path}")

        # 1. Select the right processor
        selected_processor = None
        for processor in self.processors:
            if processor.can_process(file_path):
                selected_processor = processor
                break

        if not selected_processor:
            logger.debug(f"No suitable processor found for {file_path}. Skipping.")
            return

        # 2. Process the file to get content and metadata
        processed_data = await selected_processor.process(file_path)
        if not processed_data:
            logger.debug(f"Processor failed for {file_path}. Skipping.")
            return

        # 3. Add to the memory provider
        previous_id = self.metadata.get_memory_id(file_path)
        memory_id = await self.provider.add_memory(
            content=processed_data["content"],
            metadata=processed_data["metadata"],
            categories=[processed_data["metadata"].get("file_type", "general")],
        )

        # 4. Replace the file's previous memory, added first so a failure here
        # never leaves the file without one.
        if previous_id and previous_id != memory_id:
            try:
                await self.provider.delete_memory(previous_id)
            except Exception as e:
                logger.warning(
                    "Could not remove the previous memory %s for %s: %s",
                    previous_id,
                    file_path,
                    e,
                )

        # 5. Update the index metadata
        content_hash = await asyncio.to_thread(self.metadata._calculate_hash, file_path)
        self.metadata.update_file_metadata(
            file_path,
            content_hash,
            self.provider.embedding_model,
            memory_id=memory_id if isinstance(memory_id, str) else None,
        )
        logger.info(f"Successfully indexed file: {file_path}")
