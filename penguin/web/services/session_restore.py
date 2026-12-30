"""Prepare native history for a new host without dispatching historical actions."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from penguin.core_runtime.opencode_transcript import abort_running_tool_parts
from penguin.system.session_paths import is_indirect_path
from penguin.system.state import Message, MessageCategory, Session
from penguin.system.tool_environment import build_tool_environment
from penguin.web.services import session_view
from penguin.web.services.session_admission import SessionAdmissionError
from penguin.web.services.session_transfer_codec import fingerprint

if TYPE_CHECKING:
    from penguin.web.schemas.session_transfer import SessionTransfer

__all__ = [
    "effective_directory",
    "history_length",
    "matches_import",
    "prepare_history",
    "resolve_directory",
    "restore_targets",
]

_PROVENANCE = "_penguin_transfer_v1"
_RESTORE_NOTE = "session_restore"
_INTERRUPTED = "interrupted; machine replaced; outcome unknown"
_UNFINISHED = {"pending", "running", "in_progress", "started", "requires_approval"}


def effective_directory(core: Any, session: Session) -> str:
    """Prefer an existing binding over fallback runtime roots."""
    runtime = getattr(core, "runtime_config", None)
    directories = getattr(core, "_opencode_session_directories", {})
    return str(
        directories.get(session.id)
        or session.metadata.get("directory")
        or getattr(runtime, "active_root", None)
        or getattr(runtime, "project_root", None)
        or getattr(runtime, "workspace_root", None)
        or getattr(getattr(core, "config", None), "workspace_path", "")
    )


def resolve_directory(core: Any, directory: str) -> str:
    """Require a local directory inside a configured runtime root, after symlinks."""
    runtime = getattr(core, "runtime_config", None)
    roots = (
        getattr(runtime, "project_root", None),
        getattr(runtime, "workspace_root", None)
        or getattr(getattr(core, "config", None), "workspace_path", None),
    )
    if (
        not isinstance(directory, str)
        or not directory
        or directory.startswith(("//", "\\\\"))
        or not Path(directory).is_absolute()
        or ".." in Path(directory).parts
    ):
        raise SessionAdmissionError(422, "invalid_session_directory")
    try:
        target = Path(directory)
        for root in roots:
            if not root:
                continue
            configured = Path(root).expanduser().absolute()
            boundary = configured.resolve()
            start = configured if target.is_relative_to(configured) else boundary
            if not target.is_relative_to(start):
                continue
            # Check every component before resolving the next one. In particular,
            # a Windows junction must never trigger a probe of a remote share.
            cursor = start
            for part in target.relative_to(start).parts:
                cursor /= part
                if is_indirect_path(cursor):
                    raise SessionAdmissionError(422, "invalid_session_directory")
            resolved = target.resolve(strict=True)
            if resolved.is_relative_to(boundary) and resolved.is_dir():
                return str(resolved)
    except (ValueError, OSError, RuntimeError):
        pass
    raise SessionAdmissionError(422, "invalid_session_directory")


def _current_ref(directory: str) -> str:
    """Read only the local commit ID, with no fetch, shell or imported command."""
    git = shutil.which("git")
    if not git or (os.name == "nt" and Path(git).suffix.lower() != ".exe"):
        return "unknown"
    env = {
        key: value
        for key, value in build_tool_environment().items()
        if not key.upper().startswith("GIT_")
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="",
    )
    try:
        result = subprocess.run(
            [git, "-C", directory, "rev-parse", "--verify", "HEAD"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=3,
            shell=False,
            check=False,
        )
        ref = result.stdout.strip().decode("ascii")
        if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", ref):
            return ref
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        pass
    return "unknown"


def _bind_transcript(session: Session) -> None:
    transcript = session.metadata.get(session_view.TRANSCRIPT_KEY)
    if not isinstance(transcript, dict):
        return
    messages = transcript.get("messages", {})
    if not isinstance(messages, dict):
        raise ValueError("Invalid transcript")
    for entry in messages.values():
        if not isinstance(entry, dict):
            continue
        info = entry.get("info")
        if isinstance(info, dict):
            info["sessionID"] = session.id
        parts = entry.get("parts", {})
        if not isinstance(parts, dict):
            continue
        for part in parts.values():
            if not isinstance(part, dict):
                continue
            part["sessionID"] = session.id
            state = part.get("state")
            if (
                part.get("type") == "tool"
                and isinstance(state, dict)
                and state.get("status") == "pending"
            ):
                state["status"] = "running"
    abort_running_tool_parts(
        metadata=session.metadata,
        ended_at_ms=int(time.time() * 1000),
        reason=_INTERRUPTED,
    )


def restore_targets(
    core: Any,
    bundle: SessionTransfer,
    target_id: str,
    directory: str | None,
) -> list[Session]:
    """Bind a caller-selected root ID and trusted directories before writing."""
    if any(child.id.casefold() == target_id.casefold() for child in bundle.children):
        raise ValueError("Root ID collides with a child")
    root_directory = resolve_directory(
        core, directory if directory is not None else bundle.directory
    )
    sessions = [
        Session.from_dict(item.model_dump())
        for item in [bundle.session, *bundle.children]
    ]
    root = sessions[0]
    source_id = root.id
    root.id = target_id
    # A standalone import of a child cannot attach itself to an unrelated session.
    for key in ("parentID", "parent_id", "continued_to", "archived_from"):
        root.metadata.pop(key, None)
    root.metadata[session_view.AGENT_MODE_KEY] = bundle.agent_mode
    for key, value in (
        (session_view.PROVIDER_ID_KEY, bundle.model.providerID),
        (session_view.MODEL_ID_KEY, bundle.model.modelID),
        (session_view.VARIANT_KEY, bundle.model.variant),
    ):
        if value:
            root.metadata[key] = value
    for session in sessions:
        meta = session.metadata
        for key in (
            "parentID",
            "parent_id",
            "continued_from",
            "continued_to",
            "archived_from",
        ):
            if meta.get(key) == source_id:
                meta[key] = target_id
        nested = meta.get("directory")
        if directory is None and nested is not None:
            nested = resolve_directory(core, nested)
            if session is root and nested != root_directory:
                raise SessionAdmissionError(422, "invalid_session_directory")
        meta["directory"] = (
            root_directory if directory is not None else nested or root_directory
        )
    return sessions


def _call_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError("Invalid tool call ID")
    return value.strip()


def _result_message(
    call_id: str, function: dict[str, Any], record: dict[str, Any] | None
) -> Message:
    if record is None:
        text = _INTERRUPTED
        status = "interrupted"
    else:
        text = (
            record.get("output_preview")
            or "Tool result recorded, full output unavailable."
        )
        status = record.get("status", "completed")
    message = Message(
        "tool",
        text,
        MessageCategory.SYSTEM_OUTPUT,
        message_type="action",
        metadata={
            "tool_call_id": call_id,
            "action_type": function.get("name"),
            "tool_arguments": function.get("arguments"),
            "status": status,
            "synthetic": _RESTORE_NOTE,
        },
    )
    message.tokens = message.fallback_estimate_tokens()
    return message


def _repair_tools(session: Session) -> None:
    """Keep existing results and complete unfinished native batches in place."""
    names = {
        _call_id(record.get("call_id")): record.get("name")
        for record in session.tool_call_records
    }
    for record in session.tool_result_records:
        if record.get("status") in _UNFINISHED:
            names.setdefault(_call_id(record.get("call_id")), record.get("name"))
    session.tool_result_records = [
        record
        for record in session.tool_result_records
        if record.get("status") not in _UNFINISHED
    ]
    records = {
        _call_id(record.get("call_id")): record
        for record in session.tool_result_records
    }
    declared: dict[str, dict[str, Any]] = {}
    results: dict[str, Message] = {}
    positions = {}
    for index, message in enumerate(session.messages):
        if message.role == "assistant":
            calls = message.metadata.get("tool_calls") or []
            if not isinstance(calls, list):
                raise ValueError("Invalid tool batch")
            for call in calls:
                if not isinstance(call, dict) or not isinstance(
                    call.get("function"), dict
                ):
                    raise ValueError("Invalid tool call")
                call_id = _call_id(call.get("id"))
                if call_id in declared:
                    raise ValueError("Duplicate tool call")
                declared[call_id] = call["function"]
                names[call_id] = call["function"].get("name")
        elif message.role == "tool" and message.metadata.get("tool_call_id"):
            call_id = _call_id(message.metadata["tool_call_id"])
            if message.metadata.get("status") in _UNFINISHED:
                names.setdefault(call_id, message.metadata.get("action_type"))
                continue
            if call_id in results:
                raise ValueError("Duplicate tool result")
            results[call_id] = message
            positions[call_id] = index

    # Reattach results to their original declaration even if a context insert or
    # a user turn separated them. Never convert historical text into a command.
    repaired = []
    for message in session.messages:
        if message.role == "tool" and message.metadata.get("tool_call_id") in declared:
            continue
        if (
            message.category == MessageCategory.CONTEXT
            and message.metadata.get("source") == _RESTORE_NOTE
        ):
            continue
        repaired.append(message)
        if message.role == "assistant":
            calls = message.metadata.get("tool_calls") or []
            # Completed parallel results can have arrived out of declaration
            # order. Preserve that order and append only missing results.
            ids = [_call_id(call["id"]) for call in calls]
            for call_id in sorted(
                ids, key=lambda cid: positions.get(cid, len(session.messages))
            ):
                repaired.append(
                    results.get(call_id)
                    or _result_message(call_id, declared[call_id], records.get(call_id))
                )
    session.messages = repaired

    # Record-only calls can be captured before the assistant message is durable.
    # Do not invent an assistant declaration from a truncated arguments preview.
    for call_id, name in names.items():
        if call_id in results or call_id in records:
            continue
        session.tool_result_records.append(
            {
                "record_type": "tool_result",
                "call_id": call_id,
                "name": name,
                "status": "interrupted",
                "output_preview": _INTERRUPTED,
                "output_hash": hashlib.sha256(_INTERRUPTED.encode()).hexdigest(),
                "byte_count": len(_INTERRUPTED),
                "line_count": 1,
                "synthetic": _RESTORE_NOTE,
            }
        )
    session.metadata["tool_result_record_count"] = len(session.tool_result_records)


def history_length(session: Session) -> int:
    """Compare original history, excluding only additions made during restore."""
    return sum(
        message.metadata.get("synthetic") != _RESTORE_NOTE
        and not (
            message.category == MessageCategory.CONTEXT
            and message.metadata.get("source") == _RESTORE_NOTE
        )
        for message in session.messages
    )


def matches_import(
    local: Session, source: Session, *, require_provenance: bool = False
) -> bool:
    """A replay is safe only if the local history still matches its saved copy."""
    local_hash = fingerprint(local)
    source_hash = fingerprint(source)
    marker = local.metadata.get(_PROVENANCE)
    return (not require_provenance and local_hash == source_hash) or (
        isinstance(marker, dict)
        and marker.get("source") == source_hash
        and marker.get("restored") == local_hash
    )


def prepare_history(session: Session, refs: dict[str, str]) -> None:
    """Settle stale work and add one model-visible machine-change notice."""
    source_hash = fingerprint(session)
    _repair_tools(session)
    _bind_transcript(session)
    goal = session.metadata.get(session_view.GOAL_KEY)
    if isinstance(goal, dict) and goal.get("status") == "active":
        goal["status"] = "paused"
    directory = session.metadata["directory"]
    if directory not in refs:
        refs[directory] = _current_ref(directory)
    note = Message(
        "system",
        f"Session restored on a new machine. Current Git ref: {refs[directory]}. "
        "Background processes are gone. Previous tool calls are history. "
        "Do not retry interrupted work without checking its outcome.",
        MessageCategory.CONTEXT,
        metadata={"source": _RESTORE_NOTE},
    )
    note.tokens = note.fallback_estimate_tokens()
    session.add_message(note)
    session.metadata[_PROVENANCE] = {
        "source": source_hash,
        "restored": fingerprint(session),
    }
