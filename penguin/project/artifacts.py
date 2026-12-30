"""Validation and replacement rules for producer-scoped artifact records."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from .artifact_checks import check_file
from .exceptions import ValidationError
from .models import ArtifactEvidence, TaskStatus

if TYPE_CHECKING:
    from .models import Task

__all__ = ["artifact_ready", "prepare_artifact"]

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_MAX_METADATA_BYTES = 16 * 1024


def _timestamp(value: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc)
    except (AttributeError, OverflowError, TypeError, ValueError) as exc:
        raise ValidationError("Expected an ISO artifact timestamp") from exc


def _path(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 1024
        or any(ord(char) < 32 for char in value)
    ):
        raise ValidationError("Expected a workspace-relative artifact path")
    path = PureWindowsPath(value)
    parts = PurePosixPath(value.replace("\\", "/")).parts
    if (
        path.anchor
        or not parts
        or any(
            item in {"..", "."}
            or item.endswith((".", " "))
            or ":" in item
            or PureWindowsPath(item).is_reserved()
            for item in parts
        )
    ):
        raise ValidationError("Expected a workspace-relative artifact path")
    return "/".join(parts)


def prepare_artifact(
    task: Task, artifact: ArtifactEvidence, *, workspace: Path
) -> ArtifactEvidence:
    """Normalize a declaration and bind its checked bytes to this producer and key."""
    if not isinstance(artifact, ArtifactEvidence):
        raise ValidationError("Expected ArtifactEvidence")
    if any(
        not isinstance(value, str) or not _IDENTIFIER.fullmatch(value)
        for value in (artifact.key, artifact.kind)
    ):
        raise ValidationError(
            "Expected an artifact key and kind with stable identifiers"
        )
    if artifact.producer_task_id is not None and artifact.producer_task_id != task.id:
        raise ValidationError("Artifact producer does not match the task")
    if type(artifact.valid) is not bool or not isinstance(artifact.metadata, dict):
        raise ValidationError("Expected boolean validity and object metadata")
    try:
        data = json.dumps(artifact.metadata, allow_nan=False)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValidationError("Artifact metadata must be JSON") from exc
    if len(data) > _MAX_METADATA_BYTES:
        raise ValidationError("Artifact metadata exceeds 16 KiB")
    path = _path(artifact.path) if artifact.path is not None else None
    if artifact.kind in {"file", "json", "screenshot"} and not path:
        raise ValidationError("This artifact kind requires a relative path")
    now = datetime.now(timezone.utc)
    created = (
        _timestamp(artifact.created_at) if artifact.created_at is not None else now
    )
    if created > now:
        raise ValidationError("Artifact timestamp is in the future")
    if created < _timestamp(task.created_at):
        raise ValidationError("Artifact is stale for this producer")
    result = replace(
        artifact,
        path=path,
        producer_task_id=task.id,
        created_at=created.isoformat(),
        metadata=json.loads(data),
    )
    result.metadata.pop("_verification", None)
    if result.valid:
        snapshot = check_file(workspace, result, created=created, now=now)
        declaration = json.dumps([result.to_dict(), snapshot], sort_keys=True)
        result.metadata["_verification"] = hashlib.sha256(
            declaration.encode("utf-8")
        ).hexdigest()
        if len(json.dumps(result.metadata)) > _MAX_METADATA_BYTES:
            raise ValidationError("Verified artifact metadata exceeds 16 KiB")
    for previous in task.artifact_evidence:
        if previous.key != result.key or not previous.created_at:
            continue
        old = _timestamp(previous.created_at)
        if old > created or (old == created and previous != result):
            raise ValidationError(
                "Artifact update is stale or conflicts with its version"
            )
    return result


def artifact_ready(workspace: Path, task: Task, key: str) -> bool:
    """Recheck the sole persisted declaration for a key, failing closed on drift."""
    if task.status in {TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.ARCHIVED}:
        return False
    try:
        matches = [entry for entry in task.artifact_evidence if entry.key == key]
        if len(matches) != 1:
            return False
        item = matches[0]
        return (
            item.valid is True
            and item.producer_task_id == task.id
            and bool(item.created_at)
            and item == prepare_artifact(task, item, workspace=workspace)
        )
    except (AttributeError, TypeError, ValueError, ValidationError):
        return False
