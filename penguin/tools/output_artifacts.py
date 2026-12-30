"""Content-addressed tool output artifacts for bounded model requests."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from penguin.tools.output_handles import OutputOwner, ToolOutputHandleStore

__all__ = [
    "artifact_directory",
    "legacy_output_ref",
    "output_ref",
    "restore_output_artifact",
    "write_output_artifact",
]

logger = logging.getLogger(__name__)


def artifact_directory(workspace: str | Path, session_id: str) -> Path:
    """Derive a trusted directory from the runtime workspace, never from a tool."""
    session = re.sub(r"[^A-Za-z0-9_-]+", "_", session_id).strip("_") or "unknown"
    root = Path(workspace).resolve()
    directory = root / "conversations" / "tool-results" / session
    if directory.resolve() != directory:
        raise ValueError("Tool output directories must not redirect to another path")
    return directory


def output_ref(digest: str) -> str:
    """Use a deterministic identifier independent of provider call ID syntax."""
    return f"output_{digest[:24]}"


def legacy_output_ref(call_id: str | None, digest: str) -> str:
    """Recognize previous call-derived filenames without accepting path input."""
    raw = str(call_id or "").strip()
    if raw and all(char.isalnum() or char in {"-", "_", "."} for char in raw):
        return raw[:96]
    return digest[:16]


def _path(directory: Path, digest: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid tool output digest")
    return directory / f"tool-output-{output_ref(digest)}.txt"


def write_output_artifact(directory: Path, text: str, digest: str) -> Path:
    """Store a full UTF-8 snapshot without writing through an existing symlink."""
    path = _path(directory, digest)
    if directory.resolve() != directory.absolute():
        raise ValueError("Tool output directories must not redirect to another path")
    directory.mkdir(parents=True, exist_ok=True)
    if directory.resolve() != directory.absolute():
        raise ValueError("Tool output directories must not redirect to another path")
    # A retry or another tool may produce the same bytes.
    if path.is_file() and not path.is_symlink():
        if hashlib.sha256(path.read_bytes()).hexdigest() == digest:
            return path
    fd, name = tempfile.mkstemp(prefix=".tool-output-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(text.encode("utf-8"))
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    return path


def restore_output_artifact(
    record: dict[str, Any],
    *,
    directory: Path | None,
    owner: OutputOwner,
    store: ToolOutputHandleStore,
) -> str | None:
    """Re-register a verified local artifact after eviction or a restart.

    Never open a path from session metadata. Imported records can only identify
    a matching content-addressed file under this session's trusted directory.
    """
    digest = record.get("output_hash")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        return None
    ref_id = output_ref(digest)
    existing = store.lookup(ref_id, owner=owner)
    if existing is not None and existing.output_hash == digest:
        return ref_id
    if directory is None or not record.get("artifact_path"):
        return None
    candidates = [_path(directory, digest)]
    if record.get("call_id"):
        legacy = legacy_output_ref(record["call_id"], digest)
        candidates.append(directory / f"tool-output-{legacy}.txt")
    for path in candidates:
        try:
            if not path.is_file() or path.resolve(strict=True) != path.absolute():
                continue
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                # Older Windows writes used text-mode newline translation.
                data = data.replace(b"\r\n", b"\n")
                if hashlib.sha256(data).hexdigest() != digest:
                    logger.warning(
                        "Ignoring mismatched tool output artifact %s", ref_id
                    )
                    continue
            text = data.decode("utf-8")
        except (OSError, UnicodeError, RuntimeError):
            logger.debug("Tool output artifact unavailable %s", ref_id, exc_info=True)
            continue
        store.register(
            ref_id, text, owner=owner, output_hash=digest, artifact_path=str(path)
        )
        return ref_id
    return None
