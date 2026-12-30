"""Interactive transcript restore for a trusted, local MCP stdio host."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from mcp.server.fastmcp import Context
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from penguin.core_runtime.process_lifecycle import get_session_request_gate
from penguin.integrations.mcp.server_tools.base import MCPServerTool
from penguin.system.checkpoint_restore import CheckpointRestoreError, TranscriptRestore

__all__ = ["build_restore_tool"]

logger = logging.getLogger(__name__)


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    session_id: str
    checkpoint_id: str
    dry_run: bool = True


class _Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    confirmed: bool = Field(description="Replace the selected conversation's messages?")


async def _confirm(context: Context, preview: dict[str, Any]) -> None:
    message = (
        "Restore the displayed Penguin conversation checkpoint? "
        "This replaces the current messages after saving an undo checkpoint. "
        "Files, project tasks and tool receipts will not be rolled back.\n"
        + json.dumps(preview)
    )
    try:
        result = await asyncio.wait_for(context.elicit(message, _Confirmation), 120)
    except Exception as exc:
        raise CheckpointRestoreError("approval_unavailable") from exc
    if (
        result.action != "accept"
        or not isinstance(result.data, _Confirmation)
        or result.data.confirmed is not True
    ):
        raise CheckpointRestoreError("approval_declined")


def build_restore_tool(core: Any, selected: str) -> MCPServerTool:
    """Reserve this tool name for an explicitly selected, local session."""

    async def restore(
        ctx: Context,
        session_id: str,
        checkpoint_id: str,
        dry_run: StrictBool = True,
    ) -> str:
        try:
            if not isinstance(ctx, Context) or ctx.request_context.request is not None:
                raise CheckpointRestoreError("native_stdio_context_required")
            if session_id != selected:
                raise CheckpointRestoreError("session_unavailable")
            gate = get_session_request_gate(core, selected)
            if gate.locked():
                raise CheckpointRestoreError("session_busy")
            async with gate:
                plan = TranscriptRestore.prepare(
                    core.conversation_manager, selected, checkpoint_id
                )
                preview = plan.preview()
            if dry_run:
                return json.dumps({"dry_run": True, **preview})
            # Never hold a chat request lock across arbitrary client I/O.
            await _confirm(ctx, preview)
            if gate.locked():
                raise CheckpointRestoreError("session_busy")
            async with gate:
                backup = await plan.apply(core.conversation_manager)
            return json.dumps(
                {"dry_run": False, "backup_checkpoint_id": backup, **preview}
            )
        except CheckpointRestoreError as exc:
            return json.dumps({"error": exc.code, **exc.details})
        except (AttributeError, OSError, TypeError, ValueError, RecursionError) as exc:
            logger.warning("Transcript restore unavailable (%s)", type(exc).__name__)
            return json.dumps({"error": "restore_unavailable"})

    return MCPServerTool(
        name="penguin_checkpoint_restore",
        description=(
            "Preview a same-session transcript restore. Set dry_run=false to "
            "request interactive operator confirmation and a verified undo checkpoint."
        ),
        input_schema=_Request.model_json_schema(),
        handler=lambda _arguments: {"error": "native_stdio_context_required"},
        native_handler=restore,
    )
