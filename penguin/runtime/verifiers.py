"""Typed, bounded operator checks for delivered files and Python patches."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import stat
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from penguin.daemon.state import indirect

__all__ = [
    "Check",
    "CodeCheck",
    "FileCheck",
    "Finding",
    "Snapshot",
    "capture",
    "check_file",
    "digest",
    "read_input",
    "validator_bytes",
]

_MAX_BYTES = 16 * 1024 * 1024


def digest(data: bytes) -> str:
    """Hash exact bytes, including newlines and encoding."""
    return hashlib.sha256(data).hexdigest()


def _relative(value: str) -> str:
    path = PureWindowsPath(value)
    if (
        not path.parts
        or path.anchor
        or ".." in path.parts
        or ":" in value
        or "\x00" in value
        or len(value) > 512
        or ".git" in path.parts
        or path.as_posix() != value
        or path.is_reserved()
    ):
        raise ValueError("Expected a project-relative POSIX file path")
    return value


class _Criterion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    criterion: str = Field(min_length=1, max_length=4096)


class FileCheck(_Criterion):
    """Require the downstream reader to find the approved fields in one record."""

    kind: Literal["file"] = "file"
    path: str
    reader: Literal["json", "csv"]
    expected: dict[str, JsonValue] = Field(min_length=1, max_length=100)

    _path = field_validator("path")(_relative)

    @model_validator(mode="after")
    def validate_expected(self) -> FileCheck:
        if not all(key.strip() for key in self.expected):
            raise ValueError("Expected named fields")
        if self.reader == "csv" and not all(
            isinstance(value, str) for value in self.expected.values()
        ):
            raise ValueError("Expected CSV fields must be strings")
        json.dumps(self.expected, allow_nan=False)
        return self

    @property
    def version(self) -> str:
        return f"file.{self.reader}.1"


class CodeCheck(_Criterion):
    """Pin a pytest validator and exercise one CLI against declared source inputs."""

    kind: Literal["code"] = "code"
    base_revision: str = Field(pattern=r"^([a-f0-9]{40}|[a-f0-9]{64})$")
    inputs: tuple[str, ...] = Field(min_length=1, max_length=128)
    validator: Path
    regression: str = Field(pattern=r"^test_[a-zA-Z0-9_]{1,180}$")
    entrypoint: str
    arguments: tuple[str, ...] = Field(default=(), max_length=100)
    expected_stdout: str = Field(min_length=1, max_length=8192)
    timeout_seconds: int = Field(default=60, ge=1, le=600)

    @model_validator(mode="after")
    def validate_sources(self) -> CodeCheck:
        paths = {_relative(name).casefold() for name in self.inputs}
        if (
            len(paths) != len(self.inputs)
            or self.entrypoint not in self.inputs
            or not self.entrypoint.endswith(".py")
            or not self.validator.is_absolute()
            or not self.expected_stdout.strip()
            or "test_penguin_verifier.py" in paths
        ):
            raise ValueError("Expected unique inputs, a CLI and an external validator")
        return self

    @property
    def version(self) -> str:
        return "code.pytest.1"


Check = Annotated[FileCheck | CodeCheck, Field(discriminator="kind")]


@dataclass(frozen=True)
class Snapshot:
    """The exact in-memory inputs consumed by a verifier."""

    identity: str
    validator_digest: str
    files: dict[str, bytes] = field(repr=False)
    revision: str | None = None
    validator: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Finding:
    """A typed observation. Raw output never enters the Run journal."""

    outcome: Literal["passed", "failed", "unavailable", "stale"]
    reason: str
    counts: dict[str, int] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)


def read_input(path: Path, *, limit: int = _MAX_BYTES) -> bytes:
    """Refuse link traversal, special files and oversized verifier inputs."""
    if path.resolve() != path or indirect(path):
        raise ValueError("Unsafe verification input")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError("Expected a bounded regular file")
    with path.open("rb") as handle:
        content = handle.read(limit + 1)
    if len(content) > limit or len(content) != info.st_size:
        raise ValueError("Verification input changed size")
    return content


def validator_bytes(check: CodeCheck, root: Path, workspace: Path) -> bytes:
    """An approved code validator lives outside both worker-writable roots."""
    source = check.validator
    if source.is_relative_to(root) or source.is_relative_to(workspace):
        raise ValueError("Validator is inside a worker root")
    return read_input(source, limit=1024 * 1024)


def capture(check: Check, root: Path, workspace: Path) -> Snapshot:
    """Capture only approved files. Missing inputs cannot silently disappear."""
    if isinstance(check, FileCheck):
        content = read_input(root / check.path)
        return Snapshot(
            digest(content),
            digest(check.version.encode()),
            {check.path: content},
        )
    from .code_verifier import head_revision

    source = validator_bytes(check, root, workspace)
    files: dict[str, bytes] = {}
    remaining = _MAX_BYTES
    for name in check.inputs:
        content = read_input(root / name, limit=remaining)
        files[name] = content
        remaining -= len(content)
    head = head_revision(root)
    manifest = json.dumps([head, [(k, digest(v)) for k, v in files.items()]])
    return Snapshot(digest(manifest.encode()), digest(source), files, head, source)


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Ambiguous JSON object")
    return obj


def _matches(expected: dict[str, Any], actual: Any) -> bool:
    return isinstance(actual, dict) and all(
        key in actual
        and json.dumps(value, sort_keys=True) == json.dumps(actual[key], sort_keys=True)
        for key, value in expected.items()
    )


def check_file(check: FileCheck, snapshot: Snapshot) -> Finding:
    """Exercise the requested reader and verify content, not just existence."""
    raw = snapshot.files[check.path]
    if not raw.strip():
        return Finding("failed", "empty_artifact")
    try:
        text = raw.decode("utf-8-sig")
        if check.reader == "json":
            value = json.loads(text, object_pairs_hook=_unique)
            json.dumps(value, allow_nan=False)
            matched = _matches(check.expected, value)
            count = 1
        else:
            reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
            names = reader.fieldnames
            if not names or len(set(names)) != len(names) or not all(names):
                return Finding("failed", "invalid_header")
            count = 0
            matched = False
            for item in reader:
                if None in item or None in item.values():
                    return Finding("failed", "invalid_row")
                count += 1
                matched |= _matches(check.expected, item)
    except (UnicodeError, ValueError, csv.Error, RecursionError):
        return Finding("failed", "reader_rejected")
    counts = {"records": count, "bytes": len(raw)}
    if not matched:
        return Finding("failed", "content_mismatch", counts)
    return Finding("passed", "reader_confirmed", counts)
