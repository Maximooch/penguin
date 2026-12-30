"""Read bounded, producer-declared artifact files without executing their contents."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from fnmatch import fnmatchcase
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from penguin.security.scoped_paths import execution_roots
from penguin.tools.core.file_reads import open_no_follow

from .exceptions import ValidationError

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

    from .models import ArtifactEvidence

__all__ = ["check_file"]

_MAX_FILE_BYTES = 8 * 1024 * 1024
_MAX_TEXT_BYTES = 2 * 1024 * 1024
_PRIVATE = {
    "checkpoints",
    "conversations",
    "logs",
    "memory_db",
    "server-logs",
    "tool-results",
    "sessions",
    "projects.db",
    "config.yml",
    "config.yaml",
}
_SENSITIVE = (
    ".*",
    "*secret*",
    "*credential*",
    "*password*",
    "*.key",
    "*.pem",
    "*.pfx",
    "*.p12",
    "*.db*",
    "*.sqlite*",
    "*token*",
    "id_rsa*",
    "id_ed25519*",
)
_TYPES = {
    "array": (list,),
    "boolean": (bool,),
    "integer": (int,),
    "null": (type(None),),
    "number": (int, float),
    "object": (dict,),
    "string": (str,),
}


class _Schema(BaseModel):
    """A non-executable, reference-free subset of JSON Schema."""

    model_config = ConfigDict(strict=True, extra="forbid")
    type: Literal["array", "boolean", "integer", "null", "number", "object", "string"]
    properties: dict[str, _Schema] = Field(default_factory=dict)
    required: list[str] = Field(default_factory=list)
    additionalProperties: bool = True
    items: _Schema | None = None

    @model_validator(mode="after")
    def _check_keywords(self) -> _Schema:
        allowed = {"type"}
        if self.type == "array" and self.items is not None:
            allowed.add("items")
        if self.type == "object":
            allowed.update({"properties", "required", "additionalProperties"})
        if self.model_fields_set - allowed or len(self.required) != len(
            set(self.required)
        ):
            raise ValueError("Invalid schema fields")
        return self

    def matches(self, value: Any) -> bool:
        """Match without treating true and false as numbers."""
        if type(value) not in _TYPES[self.type]:
            return False
        if self.type == "array" and self.items is not None:
            return all(self.items.matches(item) for item in value)
        if self.type == "object":
            return all(key in value for key in self.required) and all(
                self.properties[key].matches(item)
                if key in self.properties
                else self.additionalProperties
                for key, item in value.items()
            )
        return True


def _strings(value: Any) -> list[str]:
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= 32
        or any(
            not isinstance(entry, str)
            or not entry.strip()
            or len(entry) > 256
            or "\x00" in entry
            for entry in value
        )
        or len(set(value)) != len(value)
    ):
        raise ValidationError("Expected distinct non-empty artifact checks")
    return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return value


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _check_contents(kind: str, data: bytes, metadata: dict[str, Any]) -> None:
    options = {"required_keys", "schema", "status_code", "exit_code", "success_markers"}
    if kind in {"json", "api_response"}:
        options -= {"required_keys", "schema"}
        if kind == "api_response":
            options.remove("status_code")
            status = metadata.get("status_code")
            if type(status) is not int or not 200 <= status < 300:
                raise ValidationError("Expected a successful API response")
        value = json.loads(
            data.decode("utf-8-sig"),
            object_pairs_hook=_unique_object,
            parse_float=_finite,
            parse_constant=_finite,
        )
        if "required_keys" in metadata:
            required = _strings(metadata["required_keys"])
            if not isinstance(value, dict) or not all(key in value for key in required):
                raise ValidationError("Required artifact keys are missing")
        if "schema" in metadata:
            schema = _Schema.model_validate(metadata["schema"])
            if not schema.matches(value):
                raise ValidationError("Artifact does not match its schema")
    elif kind in {"command", "command_output"}:
        options -= {"exit_code", "success_markers"}
        code = metadata.get("exit_code")
        markers = _strings(metadata.get("success_markers"))
        output = data.decode("utf-8-sig")
        if (
            type(code) is not int
            or code != 0
            or "\x00" in output
            or not all(marker in output for marker in markers)
        ):
            raise ValidationError(
                "Expected a successful command and all output markers"
            )
    elif kind == "screenshot":
        if not (
            data.startswith(
                (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")
            )
            or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")
        ):
            raise ValidationError("Unrecognized screenshot format")
    elif kind != "file":
        raise ValidationError("Unsupported artifact kind")
    if options.intersection(metadata):
        raise ValidationError("Artifact check does not apply to this kind")


def _read(path: Path, limit: int) -> tuple[bytes, int]:
    with open_no_follow(path) as descriptor:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or not 0 <= info.st_size <= limit
        ):
            raise ValidationError("Expected a bounded, regular artifact file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        after = os.fstat(descriptor)
        with open_no_follow(path) as current_fd:
            current = os.fstat(current_fd)
        if (
            len(data) != info.st_size
            or after.st_size != info.st_size
            or after.st_mtime_ns != info.st_mtime_ns
            or after.st_ctime_ns != info.st_ctime_ns
            or after.st_nlink != 1
            or not os.path.samestat(current, info)
        ):
            raise ValidationError("Artifact changed during validation")
        return data, info.st_mtime_ns


def check_file(
    root: Path,
    artifact: ArtifactEvidence,
    *,
    created: datetime,
    now: datetime,
) -> dict[str, Any]:
    """Check a normalized declaration and return a receipt without file contents."""
    if not artifact.path:
        raise ValidationError("A valid artifact requires a saved workspace file")
    path = root / artifact.path
    roots = execution_roots()
    if (
        not root.is_absolute()
        or not path.is_relative_to(root)
        or (roots is not None and not any(path.is_relative_to(item) for item in roots))
        or any(
            name.casefold() in _PRIVATE
            or "~" in name
            or any(fnmatchcase(name.casefold(), pattern) for pattern in _SENSITIVE)
            for name in path.relative_to(root).parts
        )
    ):
        raise ValidationError("Artifact path is unavailable to this execution")
    limit = (
        _MAX_FILE_BYTES if artifact.kind in {"file", "screenshot"} else _MAX_TEXT_BYTES
    )
    try:
        data, mtime = _read(path, limit)
        if mtime > now.timestamp() * 1_000_000_000 + 2_000_000_000:
            raise ValidationError("Artifact file timestamp is in the future")
        if "max_age_seconds" in artifact.metadata:
            lifetime = artifact.metadata["max_age_seconds"]
            if type(lifetime) is not int or lifetime <= 0:
                raise ValidationError("Expected a positive integer artifact lifetime")
            if now.timestamp() - min(created.timestamp(), mtime / 1e9) > lifetime:
                raise ValidationError("Artifact is stale")
        _check_contents(artifact.kind, data, artifact.metadata)
    except (OSError, ValueError, OverflowError, RecursionError):
        # No path, parsed content, schema input or OS details in API errors.
        raise ValidationError("Unreadable or invalid artifact file or schema") from None
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "mtime_ns": mtime,
        "size": len(data),
    }
