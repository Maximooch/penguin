"""OpenAPI descriptions for handlers that return pre-encoded or streamed bodies."""

from __future__ import annotations

from typing import Any

from penguin.web.schemas.session_transfer import SessionTransfer

__all__ = ["HTML_PAGE", "SERVER_EVENTS", "SESSION_EXPORT", "SESSION_IMPORT"]

# These handlers return a FileResponse when installed assets are present, with
# the default JSON response retained for a package missing an individual asset.
HTML_PAGE = {200: {"content": {"text/html": {}}}}
SERVER_EVENTS = {
    200: {
        "description": "Server-sent events",
        "content": {"text/event-stream": {}},
    }
}
SESSION_EXPORT: dict[int, dict[str, Any]] = {
    200: {"model": SessionTransfer, "description": "Complete native session tree"},
    413: {"description": "The session tree exceeds the configured transfer limit"},
}

# Import consumes a bounded byte stream and optionally decompresses it before
# validation. A normal FastAPI body parameter would buffer the whole request.
SESSION_IMPORT: dict[str, Any] = {
    "requestBody": {
        "description": "Native export, optionally sent with Content-Encoding gzip",
        "required": True,
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/SessionTransfer"}
            }
        },
    },
    "parameters": [
        {
            "in": "header",
            "name": "Content-Encoding",
            "required": False,
            "schema": {"type": "string", "enum": ["identity", "gzip"]},
        }
    ],
}
