"""Select a CLI invocation mode and resolve saved conversations explicitly."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import typer

from penguin.core_runtime.conversations import load_process_conversation

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = ["Invocation", "resume_conversation"]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Invocation:
    """Options for a single top-level command, with no process-global state."""

    prompt: str | None = None
    output_format: str = "text"
    resume: str | None = None
    continue_last: bool = False
    run_task: str | None = None
    continuous: bool = False
    time_limit: int | None = None
    description: str | None = None
    subcommand: str | None = None

    def validate(self) -> None:
        """Refuse incompatible modes before loading configuration or a provider."""
        if self.output_format not in {"json", "stream-json", "text"}:
            raise typer.BadParameter("Choose text, json or stream-json.")
        if self.output_format != "text" and self.prompt is None:
            raise typer.BadParameter("--output-format requires --prompt.")
        if self.resume is not None and (not self.resume.strip() or self.continue_last):
            raise typer.BadParameter("Choose either --continue or a --resume ID.")
        asks_for_session = self.resume is not None or self.continue_last
        run_mode = self.run_task is not None or self.continuous
        if run_mode and (self.prompt is not None or asks_for_session):
            raise typer.BadParameter(
                "RunMode flags cannot be combined with a prompt or session selection."
            )
        if self.subcommand and (
            self.prompt is not None or asks_for_session or run_mode
        ):
            raise typer.BadParameter("Use one command or one top-level mode at a time.")
        if self.run_task is not None and not self.run_task.strip():
            raise typer.BadParameter("Provide a task name with --run.")
        if self.description is not None and self.run_task is None:
            raise typer.BadParameter("--description requires --run.")
        if self.time_limit is not None and not run_mode:
            raise typer.BadParameter("--time-limit requires --run or --continuous.")

    async def dispatch(
        self,
        *,
        direct: Callable[..., Awaitable[None]],
        session: Callable[..., Awaitable[None]],
        run: Callable[..., Awaitable[None]],
        chat: Callable[[], Awaitable[None]],
    ) -> None:
        """Delegate only once. Preserve the actual RunMode outcome."""
        if self.subcommand:
            return
        if self.run_task is not None or self.continuous:
            await run(self.run_task, self.continuous, self.time_limit, self.description)
        elif self.resume is not None or self.continue_last:
            await session(
                self.continue_last, self.resume, self.prompt, self.output_format
            )
        elif self.prompt is not None:
            await direct(self.prompt, self.output_format)
        else:
            await chat()


def _most_recent(core: Any) -> str | None:
    """Skip empty startup transcripts, child sessions and archived entries."""
    offset = 0
    while True:
        page = core.list_conversations(limit=50, offset=offset)
        for item in page:
            if (
                item.get("id")
                and item.get("message_count") != 0
                and not item.get("parent_agent_id")
                and not item.get("parent_session_id")
                and not item.get("archived")
            ):
                return str(item["id"])
        if len(page) < 50:
            return None
        offset += len(page)


def resume_conversation(core: Any, requested: str | None) -> str | None:
    """Select a real saved session, never create one for a missing resume ID."""
    session_id = requested if requested is not None else _most_recent(core)
    if session_id is None:
        return None
    try:
        result = load_process_conversation(
            core.conversation_manager,
            session_id,
            log=logger,
            require_existing_session=True,
        )
    except (ValueError, OSError) as exc:
        raise typer.BadParameter("Unable to open the saved conversation.") from exc
    if not result.ok:
        raise typer.BadParameter("The requested conversation is unavailable.")
    return session_id
