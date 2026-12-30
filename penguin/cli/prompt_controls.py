"""Authenticated, loopback-only client for Penguin session prompt preferences."""

from __future__ import annotations

import argparse
import os
import sys
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from penguin.prompt.controls import (
    PromptOptions,
    PromptSelection,
    PromptSettings,
    PromptUpdate,
)
from penguin.system.session_paths import is_session_id

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["main"]

_DEFAULT_URL = "http://127.0.0.1:9000"
_LIMIT = 64 * 1024


class _CommandError(Exception):
    """A safe diagnostic without any server response body or credentials."""


def _origin(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = {"localhost": "127.0.0.1", "127.0.0.1": "127.0.0.1", "::1": "[::1]"}.get(
            parts.hostname or ""
        )
        if (
            host
            and parts.port
            and parts.scheme in {"http", "https"}
            and parts.username is None
            and parts.password is None
            and parts.path in {"", "/"}
            and not parts.query
            and not parts.fragment
        ):
            return f"{parts.scheme}://{host}:{parts.port}"
    except ValueError:
        pass
    raise _CommandError("Use a loopback Penguin URL with an explicit port")


def _credential() -> str:
    # Both names are protected by config_security's process-only auth prefix.
    key = os.environ.get("PENGUIN_AUTH_API_KEY") or os.environ.get(
        "PENGUIN_AUTH_STARTUP_TOKEN"
    )
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise _CommandError(
            "Set PENGUIN_AUTH_API_KEY or PENGUIN_AUTH_STARTUP_TOKEN for local sign-in"
        )
    return key


def _request(
    client: httpx.Client,
    path: str,
    kind: type[PromptOptions] | type[PromptSettings],
    *,
    update: PromptUpdate | None = None,
    agent_id: str | None = None,
) -> Any:
    params = {"agent_id": agent_id} if agent_id else {}
    method = "PATCH" if update else "GET"
    body = update.model_dump(mode="json", exclude_unset=True) if update else None
    with client.stream(method, path, params=params, json=body) as response:
        if response.status_code != 200:
            message = {
                401: "Local sign-in required",
                403: "Local sign-in required",
                404: "Session or prompt API unavailable",
                409: "Settings changed or locked by the application. Read them again",
                422: "Invalid prompt selection",
            }.get(response.status_code, "Prompt request was not accepted")
            raise _CommandError(message)
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > _LIMIT:
                raise _CommandError("Prompt response is too large")
            data.extend(chunk)
    return kind.model_validate_json(data)


def _run(args: argparse.Namespace) -> PromptOptions | PromptSettings:
    base = _origin(args.url)
    key = _credential()
    selection = None
    if args.command != "options" and (
        not is_session_id(args.session_id) or not is_session_id(args.agent)
    ):
        raise _CommandError("Supply a valid session and agent")
    if args.command == "set":
        fields = {
            "work_mode": args.work_mode,
            "quality_overlays": [] if args.clear_overlays else args.overlay,
            "response_style": args.response_style,
            "personality_profile": args.personality,
        }
        selection = PromptSelection.model_validate(
            {name: value for name, value in fields.items() if value is not None}
        )
    with httpx.Client(
        base_url=base,
        headers={"X-API-Key": key, "Accept-Encoding": "identity"},
        follow_redirects=False,
        trust_env=False,
        timeout=10.0,
    ) as client:
        if args.command == "options":
            return _request(client, "/api/v1/prompt/options", PromptOptions)
        path = f"/api/v1/session/{args.session_id}/prompt"
        if args.command == "get":
            return _request(client, path, PromptSettings, agent_id=args.agent)
        revision = args.if_revision
        if revision is None:
            current = _request(client, path, PromptSettings, agent_id=args.agent)
            revision = current.revision
        update = PromptUpdate(expected_revision=revision, changes=selection)
        return _request(
            client, path, PromptSettings, update=update, agent_id=args.agent
        )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the prompt command group without loading a provider or sending chat."""
    parser = argparse.ArgumentParser(
        prog="penguin prompt", description=__doc__, allow_abbrev=False
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, description in (
        ("options", "List public prompt dimensions"),
        ("get", "Read settings, revision and capability diagnostics"),
        ("set", "Change a session's selection for its next turn"),
    ):
        sub = commands.add_parser(name, help=description, allow_abbrev=False)
        sub.add_argument("--url", default=_DEFAULT_URL, help="Local Penguin API origin")
        if name != "options":
            sub.add_argument("session_id")
            sub.add_argument("--agent", default="default")
        if name == "set":
            sub.add_argument("--work-mode")
            overlays = sub.add_mutually_exclusive_group()
            overlays.add_argument(
                "--overlay", action="append", help="Repeat for each overlay"
            )
            overlays.add_argument("--clear-overlays", action="store_true")
            sub.add_argument("--response-style")
            sub.add_argument("--personality")
            sub.add_argument("--if-revision", help="Use a previously read revision")
    try:
        result = _run(parser.parse_args(argv))
    except _CommandError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ValidationError:
        print("Invalid prompt data. Check 'penguin prompt options'.", file=sys.stderr)
        return 2
    except httpx.HTTPError:
        print("Could not reach the local Penguin API", file=sys.stderr)
        return 1
    print(result.model_dump_json(indent=2))
    return 0
