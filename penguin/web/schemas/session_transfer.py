"""Versioned native Penguin session snapshots for the dedicated Link service."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from penguin.system.session_paths import validate_session_id
from penguin.system.state import MessageCategory

__all__ = [
    "MAX_TRANSFER_SESSIONS",
    "NativeSession",
    "SessionTransfer",
    "TransferModel",
    "TransferRevision",
]

# A byte limit alone does not bound the number of disk transactions in a bundle.
MAX_TRANSFER_SESSIONS = 256


class _Native(BaseModel):
    # Never hydrate unknown fields into runtime objects or echo them to the caller.
    model_config = ConfigDict(strict=True, extra="ignore", allow_inf_nan=False)


class _NativeMessage(_Native):
    id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    content: Any
    category: str
    timestamp: str
    metadata: dict[str, Any]
    tokens: int = Field(ge=0)
    agent_id: str | None = None
    recipient_id: str | None = None
    message_type: str = "message"

    @field_validator("category")
    @classmethod
    def _category(cls, value: str) -> str:
        if value not in MessageCategory.__members__:
            raise ValueError("Invalid native message category")
        return value

    @field_validator("timestamp")
    @classmethod
    def _timestamp(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value


class NativeSession(_Native):
    """A complete native snapshot, including categories and tool history."""

    id: str
    created_at: str
    last_active: str
    metadata: dict[str, Any]
    messages: list[_NativeMessage]
    llm_request_lifecycles: list[dict[str, Any]]
    tool_call_records: list[dict[str, Any]]
    tool_result_records: list[dict[str, Any]]

    @field_validator("id")
    @classmethod
    def _session_id(cls, value: str) -> str:
        return validate_session_id(value)

    @field_validator("created_at", "last_active")
    @classmethod
    def _timestamp(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def _references(self) -> NativeSession:
        for key in ("agent_id", "parent_agent_id"):
            value = self.metadata.get(key)
            if value is not None and (
                not isinstance(value, str)
                or not re.fullmatch(r"[a-z0-9_-]{1,64}", value)
            ):
                raise ValueError("Invalid agent ID")
        for key in (
            "parentID",
            "parent_id",
            "continued_from",
            "continued_to",
            "archived_from",
        ):
            if self.metadata.get(key) is not None:
                validate_session_id(self.metadata[key])
        parents = {
            self.metadata[key]
            for key in ("parentID", "parent_id")
            if self.metadata.get(key)
        }
        if len(parents) > 1:
            raise ValueError("Conflicting session parents")
        for key in ("continuation_index", "source_session_tokens"):
            if key in self.metadata:
                value = self.metadata[key]
                if type(value) is not int or value < 0:
                    raise ValueError("Invalid continuation counter")
        return self


class TransferRevision(_Native):
    """Root message position and content checksum for the complete bundle."""

    message_count: int = Field(ge=0)
    last_message_id: str | None
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class TransferModel(_Native):
    """Model identifiers only. Provider settings and credentials stay local."""

    providerID: str | None = None
    modelID: str | None = None
    variant: str | None = None


class SessionTransfer(_Native):
    """One root and the flat list of its sub-agent and continuation sessions."""

    schema_version: int = Field(ge=1, le=1)
    format: Literal["penguin.session"]
    penguin_version: str = Field(min_length=1)
    revision: TransferRevision
    session: NativeSession
    children: list[NativeSession] = Field(
        default_factory=list, max_length=MAX_TRANSFER_SESSIONS - 1
    )
    directory: str = Field(min_length=1)
    agent_mode: Literal["build", "plan"]
    model: TransferModel

    @model_validator(mode="after")
    def _tree(self) -> SessionTransfer:
        sessions = [self.session, *self.children]
        ids = {item.id.casefold() for item in sessions}
        if len(ids) != len(sessions):
            raise ValueError("Duplicate or aliased session ID")
        members = {item.id for item in sessions}
        edges: dict[str, set[str]] = {}
        for item in sessions:
            meta = item.metadata
            parent = meta.get("parentID") or meta.get("parent_id")
            if parent:
                if item is not self.session and parent not in members:
                    raise ValueError("Invalid parent")
                edges.setdefault(parent, set()).add(item.id)
            archive = meta.get("continued_from")
            if archive:
                edges.setdefault(item.id, set()).add(archive)

        # A redundant parent edge on an archived child is valid. Cycles are not.
        visiting: set[str] = set()
        reachable: set[str] = set()

        def visit(current: str) -> None:
            if current in visiting:
                raise ValueError("Session lineage cycle")
            if current in reachable:
                return
            visiting.add(current)
            for child in edges.get(current, ()):
                visit(child)
            visiting.remove(current)
            reachable.add(current)

        visit(self.session.id)
        if reachable != members:
            raise ValueError("Detached child or absent continuation")
        return self
