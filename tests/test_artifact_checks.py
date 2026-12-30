"""Machine-checked, producer-bound file evidence through the real scheduler."""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import pytest

from penguin.project.artifacts import artifact_ready
from penguin.project.exceptions import ValidationError
from penguin.project.manager import ProjectManager
from penguin.project.models import ArtifactEvidence, TaskDependency
from penguin.system.execution_context import ExecutionContext, execution_context_scope

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def manager(tmp_path: Path) -> ProjectManager:
    return ProjectManager(tmp_path)


def proof(kind: str = "file", **metadata: object) -> ArtifactEvidence:
    return ArtifactEvidence(
        key="bundle", kind=kind, path="artifact", metadata=metadata, valid=True
    )


_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "items": {"type": "integer"}},
        "label": {"type": "string"},
    },
    "required": ["items"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("declaration", "data"),
    [
        (proof(), b"plain"),
        (
            proof("json", required_keys=["label"], schema=_SCHEMA),
            b'{"items":[2],"label":"ok"}',
        ),
        (proof("command", success_markers=["one", "two"], exit_code=0), b"one\ntwo"),
        (proof("command_output", success_markers=["done"], exit_code=0), b"done"),
        (proof("api_response", status_code=201, required_keys=["id"]), b'{"id":42}'),
        (proof("screenshot"), b"\x89PNG\r\n\x1a\nexample"),
    ],
)
def test_record_preview_restart_and_recheck(
    manager: ProjectManager, tmp_path: Path, declaration: ArtifactEvidence, data: bytes
) -> None:
    task = manager.create_task("Producer", "bundle")
    path = tmp_path / "artifact"
    path.write_bytes(data)
    preview = manager.record_artifact(task.id, declaration, dry_run=True)
    assert artifact_ready(tmp_path, preview, "bundle")
    assert not manager.get_task(task.id).artifact_evidence
    saved = manager.record_artifact(task.id, declaration)
    assert "_verification" not in declaration.metadata
    assert "_verification" in saved.artifact_evidence[0].metadata
    restarted = ProjectManager(tmp_path)
    task = restarted.get_task(task.id)
    assert artifact_ready(tmp_path, task, "bundle")
    assert not artifact_ready(tmp_path, task, "other")
    stat = path.stat()
    path.write_bytes(data[:-1] + b"!")
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert not artifact_ready(tmp_path, task, "bundle")
    path.unlink()
    assert not artifact_ready(tmp_path, task, "bundle")
    revoked = manager.record_artifact(task.id, replace(declaration, valid=False))
    assert not revoked.artifact_evidence[0].valid


@pytest.mark.parametrize(
    ("declaration", "data"),
    [
        (proof("other"), b"document"),
        (proof("file", required_keys=["bad"]), b"{}"),
        (proof("json"), b'{"key":1,"key":2}'),
        (proof("json"), b"[NaN]"),
        (proof("json"), b"1e500"),
        (proof("json"), b"\xff"),
        (proof("json", required_keys=["missing"]), b"{}"),
        (proof("json", required_keys="missing"), b"{}"),
        (proof("json", schema=_SCHEMA), b'{"items":[true]}'),
        (proof("json", schema=_SCHEMA), b'{"items":[],"extra":1}'),
        (
            proof("json", schema={"type": "object", "$ref": "https://invalid.example"}),
            b"{}",
        ),
        (proof("json", schema={"type": "array", "items": None}), b"[]"),
        (
            proof(
                "json",
                schema={"type": "object", "properties": {"x": {"type": "other"}}},
            ),
            b"{}",
        ),
        (proof("command", success_markers=["done"], exit_code=False), b"done"),
        (proof("command", success_markers=["done"], exit_code=1), b"done"),
        (proof("command", success_markers=["done", "more"], exit_code=0), b"done"),
        (proof("command", success_markers=[""], exit_code=0), b"done"),
        (proof("command", exit_code=0), b"done"),
        (proof("api_response", status_code=401), b"{}"),
        (proof("screenshot"), b"text"),
        (proof(max_age_seconds=True), b"document"),
    ],
)
def test_invalid_checks_never_publish(
    manager: ProjectManager, tmp_path: Path, declaration: ArtifactEvidence, data: bytes
) -> None:
    task = manager.create_task("Producer", "bundle")
    (tmp_path / "artifact").write_bytes(data)
    for dry_run in (True, False):
        with pytest.raises(ValidationError):
            manager.record_artifact(task.id, declaration, dry_run=dry_run)
    assert manager.get_task(task.id).artifact_evidence == []


def test_claim_rechecks_the_file_inside_the_transaction(
    manager: ProjectManager, tmp_path: Path
) -> None:
    project = manager.create_project("Build", "artifact-gated")
    producer = manager.create_task("Producer", "bundle", project.id)
    consumer = manager.create_task("Consumer", "use", project.id)
    consumer.dependencies = [producer.id]
    consumer.dependency_specs = [
        TaskDependency(
            task_id=producer.id, policy="artifact_ready", artifact_key="bundle"
        )
    ]
    manager.storage.update_task(consumer)
    path = tmp_path / "artifact"
    path.write_bytes(b"built")
    manager.record_artifact(producer.id, proof())
    assert consumer.id in {item.id for item in manager.get_ready_tasks(project.id)}
    path.write_bytes(b"changed")
    assert manager.claim_task(consumer.id, owner="consumer") is None
    manager.record_artifact(producer.id, proof())
    producer = manager.claim_task(producer.id, owner="builder")
    assert not producer.artifact_evidence[0].valid
    assert manager.claim_task(consumer.id, owner="consumer") is None
    manager.record_artifact(producer.id, proof(), claim_id="builder")
    assert manager.release_task_claim(producer.id, "builder")
    assert manager.claim_task(consumer.id, owner="consumer") is None
    manager.claim_task(producer.id, owner="builder")
    manager.record_artifact(producer.id, proof(), claim_id="builder")
    assert manager.claim_task(consumer.id, owner="consumer")


def test_stale_malformed_and_copied_receipts_are_ineligible(
    manager: ProjectManager, tmp_path: Path
) -> None:
    task = manager.create_task("Producer", "bundle")
    path = tmp_path / "artifact"
    path.write_bytes(b"original")
    earlier = datetime.now(timezone.utc) - timedelta(days=1)
    os.utime(path, (earlier.timestamp(),) * 2)
    with pytest.raises(ValidationError, match="stale"):
        manager.record_artifact(task.id, proof(max_age_seconds=3600))
    with pytest.raises(ValidationError, match="stale"):
        manager.record_artifact(
            task.id, replace(proof(), created_at=earlier.isoformat())
        )
    task = manager.record_artifact(task.id, proof())
    receipt = task.artifact_evidence[0]
    assert artifact_ready(tmp_path, task, "bundle")
    for item in [
        replace(receipt, producer_task_id="other"),
        replace(receipt, created_at=None),
        replace(receipt, metadata={"_verification": "forged"}),
        replace(receipt, valid="true"),
        replace(receipt, kind="json"),
    ]:
        task.artifact_evidence = [item]
        assert not artifact_ready(tmp_path, task, "bundle")
    task.artifact_evidence = [receipt, receipt]
    assert not artifact_ready(tmp_path, task, "bundle")
    task.artifact_evidence = [replace(receipt, key="copied")]
    assert not artifact_ready(tmp_path, task, "copied")


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        "credentials.json",
        "memory_db/a.json",
        "logs/output",
        ".git/config",
        "secret.pem",
    ],
)
def test_project_stores_and_private_files_are_not_evidence_sources(
    manager: ProjectManager, tmp_path: Path, path: str
) -> None:
    task = manager.create_task("Producer", "bundle")
    file = tmp_path / path
    file.parent.mkdir(exist_ok=True)
    file.write_bytes(b"text")
    with pytest.raises(ValidationError, match="unavailable"):
        manager.record_artifact(task.id, replace(proof(), path=path))


def test_scope_and_bounded_reads(manager: ProjectManager, tmp_path: Path) -> None:
    task = manager.create_task("Producer", "bundle")
    path = tmp_path / "artifact"
    with pytest.raises(ValidationError):
        manager.record_artifact(task.id, proof())
    with path.open("wb") as output:
        output.truncate(8 * 1024 * 1024 + 1)
    with pytest.raises(ValidationError):
        manager.record_artifact(task.id, proof())
    path.write_bytes(b"ok")
    child = tmp_path / "child"
    child.mkdir()
    task = manager.record_artifact(task.id, proof())
    with execution_context_scope(ExecutionContext(allowed_roots=(str(child),))):
        assert not artifact_ready(tmp_path, task, "bundle")
        with pytest.raises(ValidationError):
            manager.record_artifact(task.id, proof())
    path.unlink()
    path.mkdir()
    with pytest.raises(ValidationError):
        manager.record_artifact(task.id, proof())


@pytest.mark.parametrize("source", ["symlink", "parent", "hardlink"])
def test_indirect_paths_are_ineligible(
    manager: ProjectManager, tmp_path: Path, source: str
) -> None:
    task = manager.create_task("Producer", "bundle")
    trusted = tmp_path / "source"
    trusted.mkdir()
    original = trusted / "file"
    original.write_bytes(b"text")
    link = tmp_path / "artifact"
    try:
        if source == "parent":
            link.symlink_to(trusted, target_is_directory=True)
        elif source == "symlink":
            link.symlink_to(original)
        else:
            link.hardlink_to(original)
    except OSError:
        pytest.skip("Link creation not supported on this filesystem")
    path = "artifact/file" if source == "parent" else "artifact"
    with pytest.raises(ValidationError):
        manager.record_artifact(task.id, replace(proof(), path=path))
