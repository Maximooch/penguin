"""Native OpenAI Responses background submission and recovery helpers.

This module deliberately does not execute tool calls. It only submits a response,
reports its durable ID, and retrieves that response until it reaches a terminal
status. Tool execution belongs to the caller, after it has durably recorded which
calls have already been handled.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .background_task import active_background_task

__all__ = ["main", "run_background"]

_POLL_INTERVAL_SECONDS = 2.0
_RUNNING_STATUSES = frozenset({"queued", "in_progress"})


def _response_field(response: Any, name: str) -> Any:
    if isinstance(response, Mapping):
        return response.get(name)
    return getattr(response, name, None)


async def run_background(
    client: Any,
    body: Mapping[str, Any],
    on_id: Callable[[str], None],
    *,
    resume_id: str | None = None,
) -> Any:
    """Submit and poll one native Responses API background request.

    ``on_id`` is called synchronously exactly once, immediately after successful
    submission, so callers can persist the response ID before the first poll.
    The returned object is the final SDK ``Response`` object. Failed, incomplete,
    and cancelled responses are returned as terminal responses for the caller to
    inspect; transport and SDK errors propagate unchanged.

    The request mapping is copied and forced to non-streaming background mode.
    This function never interprets response output or executes tool calls.
    """

    request = dict(body)
    request["background"] = True
    request["stream"] = False
    task = active_background_task()
    if task is not None:
        resume_id = task.before_request(client, request, resume_id)

    response = (
        await client.responses.retrieve(resume_id)
        if resume_id
        else await client.responses.create(**request)
    )
    response_id = _response_field(response, "id")
    if not isinstance(response_id, str) or not response_id:
        raise ValueError("OpenAI background submission returned no response ID")

    if resume_id and response_id != resume_id:
        raise ValueError("Wrong OpenAI background response retrieved")
    if task is not None:
        task.accepted(response)
    on_id(response_id)

    while _response_field(response, "status") in _RUNNING_STATUSES:
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
        response = await client.responses.retrieve(response_id)
        if _response_field(response, "id") != response_id:
            raise ValueError("Wrong OpenAI background response retrieved")

    if task is not None:
        task.returned(response)
    return response


def _render_response(response: Any) -> str:
    model_dump_json = getattr(response, "model_dump_json", None)
    if callable(model_dump_json):
        return model_dump_json(indent=2)

    model_dump = getattr(response, "model_dump", None)
    if callable(model_dump):
        response = model_dump(mode="json")
    elif not isinstance(response, Mapping):
        to_dict = getattr(response, "to_dict", None)
        if callable(to_dict):
            response = to_dict()

    return json.dumps(response, indent=2, default=str)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect or cancel an OpenAI Responses background request."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect_parser = subparsers.add_parser(
        "inspect", help="Retrieve the current response state by ID."
    )
    inspect_parser.add_argument("response_id")

    cancel_parser = subparsers.add_parser(
        "cancel", help="Cancel a background response by ID."
    )
    cancel_parser.add_argument("response_id")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    from openai import OpenAI

    client = OpenAI()
    if args.command == "inspect":
        response = client.responses.retrieve(args.response_id)
    else:
        response = client.responses.cancel(args.response_id)

    print(_render_response(response))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
