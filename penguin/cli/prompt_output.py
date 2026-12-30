"""Frame direct-prompt output and keep terminal diagnostics off the JSON channel."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from contextlib import redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Any

import typer
from rich.panel import Panel
from rich.text import Text

from penguin.llm.provider_events import public_provider_error
from penguin.prompt.workspace import workspace_session

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import TextIO

__all__ = ["direct_prompt", "structured_command"]

logger = logging.getLogger(__name__)


@dataclass
class _Output:
    stream: TextIO
    mode: str
    no_streaming: bool = False
    done: bool = False

    def write(self, payload: Mapping[str, Any], *, event: str = "result") -> None:
        """Flush one complete JSON record without terminal wrapping or styling."""
        if self.done:
            return
        record = dict(payload)
        if self.mode == "stream-json":
            record["type"] = event
        data = json.dumps(record, allow_nan=False, separators=(",", ":"))
        self.stream.write(data + "\n")
        self.stream.flush()
        self.done = event != "assistant_chunk"

    async def receive(self, text: str, message_type: str = "assistant") -> None:
        """Forward visible assistant deltas only, never private reasoning."""
        if text and message_type == "assistant" and isinstance(text, str):
            self.write({"text": text}, event="assistant_chunk")

    def error(self, message: str) -> None:
        """Report a terminal error without raw provider or configuration data."""
        self.write(
            {"error": message, "assistant_response": "", "action_results": []},
            event="error",
        )


_output: ContextVar[_Output | None] = ContextVar("cli_output", default=None)


def structured_command(command: Callable[..., Any]) -> Callable[..., Any]:
    """Reserve stdout for the duration of one synchronous headless invocation."""

    @wraps(command)
    def invoke(*args: Any, **kwargs: Any) -> Any:
        mode = str(kwargs.get("output_format", "text")).lower()
        if mode not in {"json", "stream-json"} or kwargs.get("version"):
            return command(*args, **kwargs)
        output = _Output(sys.stdout, mode, bool(kwargs.get("no_streaming")))
        token = _output.set(output)
        try:
            with redirect_stdout(sys.stderr):
                return command(*args, **kwargs)
        except (typer.BadParameter, typer.Exit):
            output.error("Penguin could not run this command.")
            raise
        except (asyncio.CancelledError, KeyboardInterrupt):
            output.error("Request cancelled.")
            raise
        except BrokenPipeError:
            raise typer.Exit(1) from None
        except Exception as exc:
            logger.error("CLI invocation failed (%s)", type(exc).__name__)
            output.error("Penguin could not complete this request.")
            raise typer.Exit(1) from None
        finally:
            _output.reset(token)

    return invoke


def _render_text(response: Mapping[str, Any], console: Any) -> None:
    message = response.get("assistant_response")
    if message:
        console.print(Text(str(message)))
    for index, action in enumerate(response.get("action_results") or [], 1):
        if index == 1 and message:
            console.print("")
        body = Text()
        for label, value in (
            ("Action", action.get("action", action.get("action_name", "Unknown"))),
            ("Status", action.get("status", "unknown")),
            ("Result", action.get("result", action.get("output", "N/A"))),
        ):
            if body.plain:
                body.append("\n")
            body.append(label + " ", style="bold cyan")
            body.append(str(value))
        console.print(
            Panel(body, title=f"Action Result {index}", border_style="yellow")
        )


async def direct_prompt(
    core: Any,
    prompt: str,
    mode: str,
    *,
    console: Any,
    stdin: TextIO | None = None,
) -> None:
    """Send one prompt. Stream a JSON record per delta and one terminal event."""
    mode = mode.lower()
    if mode not in {"text", "json", "stream-json"}:
        raise typer.BadParameter("Choose text, json or stream-json.")
    output = _output.get() or _Output(sys.stdout, mode)
    if prompt == "-":
        source = stdin or sys.stdin
        prompt = "" if source.isatty() else source.read().strip()
    if not prompt.strip():
        if mode == "text":
            console.print("No prompt provided.")
        else:
            output.error("No prompt provided.")
        raise typer.Exit(1)
    streaming = mode == "stream-json" and not output.no_streaming
    options = {"stream_callback": output.receive} if streaming else {}
    try:
        with workspace_session():
            result = await core.process(
                {"text": prompt}, streaming=streaming, **options
            )
        failure = public_provider_error(result)
        if (
            failure
            or result.get("error")
            or result.get("status") in {"error", "failed", "cancelled", "interrupted"}
        ):
            message = failure["message"] if failure else "The request did not complete."
            if mode == "text":
                console.print(Text(message, style="red"))
            else:
                output.error(message)
            raise typer.Exit(1)
        if mode == "text":
            _render_text(result, console)
        else:
            output.write(result)
    except (asyncio.CancelledError, KeyboardInterrupt):
        if mode != "text":
            output.error("Request cancelled.")
        raise
    except (typer.Exit, BrokenPipeError):
        raise
    except Exception as exc:
        logger.error("Direct prompt failed (%s)", type(exc).__name__)
        if mode == "text":
            console.print("Penguin could not complete this request.")
        else:
            output.error("Penguin could not complete this request.")
        raise typer.Exit(1) from None
