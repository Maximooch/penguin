"""
File Memory Provider

Simple file-based memory provider for basic functionality without external dependencies.
Uses a single JSONL file for storage and performs in-memory vector search.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import tempfile
import uuid
import zipfile
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import numpy as np

    NUMPY_AVAILABLE = True
except ImportError:
    NUMPY_AVAILABLE = False

from penguin.memory.embedding import get_embedder
from penguin.system.atomic_storage import atomic_write_text, replace_file

from .base import MemoryProvider

__all__ = ["FileMemoryProvider"]

logger = logging.getLogger(__name__)


class FileMemoryProvider(MemoryProvider):
    """
    Simple file-based memory provider using a single JSONL file.

    Features:
    - Stores all memories in a single `memories.jsonl` file.
    - No external dependencies (except numpy for vector search).
    - Performs in-memory vector search if embeddings are enabled.
    - Human-readable storage format.
    """

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)

        self.storage_path = Path(config.get("storage_path", "./memory_db"))
        self.storage_dir = self.storage_path / config.get("storage_dir", "file_memory")
        self.storage_dir.mkdir(parents=True, exist_ok=True)

        # Alias for backward compatibility with older tests expecting `memories_dir`
        # Both `storage_dir` and `memories_dir` refer to the same directory.
        self.memories_dir = self.storage_dir

        self.memory_file = self.storage_dir / "memories.jsonl"

        self.enable_embeddings = config.get("enable_embeddings", True)
        if self.enable_embeddings and not NUMPY_AVAILABLE:
            logger.warning(
                "Numpy not installed. Disabling embedding support for FileProvider."
            )
            self.enable_embeddings = False

        self._embedder = None
        if self.enable_embeddings:
            self._embedder = get_embedder(self.embedding_model)

        self._in_memory_db: list[dict[str, Any]] = []
        self._lock = asyncio.Lock()

    async def _initialize_provider(self) -> None:
        """Load existing memories from the JSONL file."""
        async with self._lock:
            if not self.memory_file.exists():
                self._in_memory_db = []
            else:
                with open(self.memory_file, encoding="utf-8") as f:
                    self._in_memory_db = [json.loads(line) for line in f]

        self._stats["total_memories"] = len(self._in_memory_db)
        logger.info(
            f"File memory provider initialized with {len(self._in_memory_db)} memories."
        )

    async def add_memory(
        self,
        content: str,
        metadata: dict[str, Any] | None = None,
        categories: list[str] | None = None,
    ) -> str:
        """Add a new memory to the JSONL file."""
        memory_id = str(uuid.uuid4())

        record = {
            "id": memory_id,
            "content": content,
            "metadata": metadata or {},
            "categories": categories or [],
            "created_at": datetime.now().isoformat(),
            "embedding": None,
        }

        if self.enable_embeddings and self._embedder:
            vector = self._embedder([content])[0]
            # Ensure vector is a plain list for JSON serialization
            record["embedding"] = (
                vector.tolist() if hasattr(vector, "tolist") else list(vector)
            )

        async with self._lock:
            line = json.dumps(record, allow_nan=False) + "\n"
            flags = (
                os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            )
            descriptor = os.open(self.memory_file, flags, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as output:
                output.write(line)
            self._in_memory_db.append(json.loads(line))

            self._update_stats("add")

        return memory_id

    async def search_memory(
        self,
        query: str,
        max_results: int = 5,
        filters: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Search memories using vector search (if enabled) or keyword search."""
        async with self._lock:
            if not self._in_memory_db:
                return []

            if self.enable_embeddings and self._embedder:
                results = self._vector_search(query, max_results)
            else:
                results = self._keyword_search(query, max_results)

        self._update_stats("search")
        # Filtering would be applied here if needed
        return results

    def _vector_search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        """Perform in-memory vector search."""
        query_vector = np.array(self._embedder([query])[0])

        memories_with_embeddings = [m for m in self._in_memory_db if m.get("embedding")]
        if not memories_with_embeddings:
            return []

        db_vectors = np.array([m["embedding"] for m in memories_with_embeddings])

        # Cosine similarity
        query_norm = query_vector / np.linalg.norm(query_vector)
        db_norms = np.linalg.norm(db_vectors, axis=1)
        db_vectors_normalized = db_vectors / db_norms[:, np.newaxis]
        scores = np.dot(db_vectors_normalized, query_norm)

        top_indices = np.argsort(scores)[::-1][:max_results]

        return [
            {
                "id": memories_with_embeddings[i]["id"],
                "content": memories_with_embeddings[i]["content"],
                "metadata": deepcopy(memories_with_embeddings[i]["metadata"]),
                "score": scores[i],
            }
            for i in top_indices
            if scores[i] > 0
        ]

    def _keyword_search(self, query: str, max_results: int) -> list[dict[str, Any]]:
        """Perform simple case-insensitive keyword search."""
        query_lower = query.lower()
        results = []
        for record in self._in_memory_db:
            if query_lower in record["content"].lower():
                results.append(
                    {
                        "id": record["id"],
                        "content": record["content"],
                        "metadata": deepcopy(record["metadata"]),
                        "score": 1.0,  # Simple score
                    }
                )
        # A more sophisticated scoring could be added here
        return results[:max_results]

    async def get_memory(self, memory_id: str) -> dict[str, Any] | None:
        """Get a specific memory by ID."""
        async with self._lock:
            for record in self._in_memory_db:
                if record["id"] == memory_id:
                    return deepcopy(record)
        return None

    async def delete_memory(self, memory_id: str) -> bool:
        """Delete a memory by filtering it out and rewriting the file."""
        async with self._lock:
            remaining = [r for r in self._in_memory_db if r["id"] != memory_id]
            if len(remaining) == len(self._in_memory_db):
                return False
            self._commit(remaining)
            self._update_stats("delete")
            return True

    async def update_memory(
        self,
        memory_id: str,
        content: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """Compute the replacement without exposing a partially updated record."""
        async with self._lock:
            for index, old in enumerate(self._in_memory_db):
                if old["id"] != memory_id:
                    continue
                record = old.copy()
                if content is not None:
                    record["content"] = content
                    record["embedding"] = None
                    if self.enable_embeddings and self._embedder:
                        vector = self._embedder([content])[0]
                        record["embedding"] = (
                            vector.tolist()
                            if hasattr(vector, "tolist")
                            else list(vector)
                        )
                if metadata is not None:
                    record["metadata"] = deepcopy(metadata)
                next_rows = self._in_memory_db.copy()
                next_rows[index] = record
                self._commit(next_rows)
                return True
            return False

    def _commit(self, rows: list[dict[str, Any]]) -> None:
        """Publish a complete replacement before moving the in-memory view."""
        payload = "".join(json.dumps(row, allow_nan=False) + "\n" for row in rows)
        atomic_write_text(self.memory_file, payload)
        self._in_memory_db = rows

    async def get_memory_stats(self) -> dict[str, Any]:
        file_size = self.memory_file.stat().st_size if self.memory_file.exists() else 0
        return {
            "provider": "file",
            "total_memories": len(self._in_memory_db),
            "file_size_bytes": file_size,
        }

    async def health_check(self) -> dict[str, Any]:
        return {"status": "ok" if self.memory_file.parent.exists() else "error"}

    async def backup_memories(self, backup_path: str) -> bool:
        """Back up the provider's JSONL alone in a private ZIP archive."""
        target = Path(backup_path)
        temporary = None
        try:
            if target.resolve() == self.memory_file.resolve():
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            async with self._lock:
                with tempfile.NamedTemporaryFile(
                    dir=target.parent, delete=False
                ) as output:
                    temporary = Path(output.name)
                    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
                        with archive.open(self.memory_file.name, "w") as stream:
                            for record in self._in_memory_db:
                                line = json.dumps(record, allow_nan=False) + "\n"
                                stream.write(line.encode("utf-8"))
                    output.flush()
                    os.fsync(output.fileno())
                replace_file(temporary, target)
            return True
        except (OSError, TypeError, ValueError, zipfile.LargeZipFile) as exc:
            logger.error("Memory backup failed (%s)", type(exc).__name__)
            return False
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    async def restore_memories(self, backup_path: str) -> bool:
        """Validate the single memory stream before replacing live data."""
        try:
            async with self._lock:
                with zipfile.ZipFile(backup_path, "r") as backup:
                    matches = [
                        item
                        for item in backup.infolist()
                        if item.filename == self.memory_file.name
                    ]
                    if len(matches) != 1 or matches[0].flag_bits & 1:
                        return False
                    rows: list[dict[str, Any]] = []
                    ids: set[str] = set()
                    with backup.open(matches[0]) as source:
                        for line in io.TextIOWrapper(source, encoding="utf-8"):
                            row = json.loads(line)
                            if (
                                not isinstance(row, dict)
                                or not isinstance(row.get("id"), str)
                                or not row["id"]
                                or row["id"] in ids
                                or not isinstance(row.get("content"), str)
                                or not isinstance(row.get("metadata"), dict)
                            ):
                                return False
                            ids.add(row["id"])
                            rows.append(row)
                self._commit(rows)
                self._stats["total_memories"] = len(rows)
            return True
        except (
            OSError,
            ValueError,
            RecursionError,
            NotImplementedError,
            zipfile.BadZipFile,
        ) as exc:
            logger.warning("Memory restore failed (%s)", type(exc).__name__)
            return False
