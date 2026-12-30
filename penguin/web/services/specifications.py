"""Validate a Link specification preview without contacting any external service."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from penguin.project.exceptions import ValidationError
from penguin.project.markdown import MAX_MARKDOWN_BYTES
from penguin.project.spec_parser import ProjectSpecificationParser

if TYPE_CHECKING:
    from penguin.project.specification_preview import SpecificationPreview

__all__ = ["MAX_BODY_BYTES", "SpecificationInput", "capabilities", "preview"]

MAX_BODY_BYTES = 1024 * 1024


class ProjectContext(BaseModel):
    """Untrusted labels. The repository URL is never opened or returned."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: str | None = Field(None, min_length=1, max_length=1024)
    github_url: str | None = Field(None, min_length=1, max_length=2048)

    @field_validator("github_url")
    @classmethod
    def repository_label(cls, value: str | None) -> str | None:
        """Decline embedded credentials, query tokens and local filesystem paths."""
        if value is None:
            return None
        parts = urlsplit(value)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or "\\" in value
            or any(char.isspace() for char in value)
        ):
            raise ValueError("Expected an HTTPS repository label")
        return value


class SpecificationInput(BaseModel):
    """Inline Markdown only. No file inputs, imports, tool calls or model use."""

    model_config = ConfigDict(extra="forbid", strict=True)

    content: str = Field(min_length=1, description="UTF-8 Markdown, at most 512 KiB.")
    project_context: ProjectContext | None = None


def capabilities() -> dict[str, Any]:
    """Report public limits so a Link client can preflight a request."""
    return {
        "version": 1,
        "endpoint": "/api/v1/specs/parse",
        "method": "POST",
        "max_content_bytes": MAX_MARKDOWN_BYTES,
        "max_request_bytes": MAX_BODY_BYTES,
        "preview_only": True,
    }


async def preview(request: SpecificationInput) -> SpecificationPreview:
    """Read only the supplied fields and return a safe, bounded validation error."""
    try:
        if len(request.content.encode("utf-8")) > MAX_MARKDOWN_BYTES:
            raise HTTPException(413, "Specification exceeds 512 KiB")
        return await asyncio.to_thread(
            ProjectSpecificationParser.preview,
            request.content,
            project_name=request.project_context.name
            if request.project_context
            else None,
        )
    except ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    except UnicodeError as exc:
        raise HTTPException(422, "Expected UTF-8 Markdown") from exc
