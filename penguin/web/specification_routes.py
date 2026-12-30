"""Stateless specification preview for authenticated Link and local clients."""

from __future__ import annotations

from fastapi import APIRouter

from penguin.project.specification_preview import SpecificationPreview
from penguin.web.middleware.limited_json import AuthenticatedJSONRoute
from penguin.web.services.specifications import (
    MAX_BODY_BYTES,
    SpecificationInput,
    preview,
)

__all__ = ["router"]


class _SpecificationRoute(AuthenticatedJSONRoute):
    max_body_bytes = MAX_BODY_BYTES


router = APIRouter(route_class=_SpecificationRoute)


@router.post(
    "/api/v1/specs/parse",
    response_model=SpecificationPreview,
    responses={
        400: {"description": "Invalid JSON or Content-Length"},
        401: {"description": "Authentication required"},
        413: {"description": "Request exceeds 1 MiB or Markdown exceeds 512 KiB"},
        415: {"description": "Expected uncompressed application/json"},
        422: {"description": "Invalid specification or request fields"},
    },
)
async def parse_specification(request: SpecificationInput) -> SpecificationPreview:
    """Preview Markdown without fetching URLs, invoking models or saving tasks."""
    return await preview(request)
