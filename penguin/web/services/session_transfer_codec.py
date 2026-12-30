"""Bounded wire decoding and deterministic checksums for native session transfer."""

from __future__ import annotations

import hashlib
import json
import zlib
from typing import TYPE_CHECKING, Any, NoReturn

from penguin import __version__
from penguin.core_runtime.session_goals import normalize_goal
from penguin.web.schemas.session_transfer import (
    MAX_TRANSFER_SESSIONS,
    NativeSession,
    SessionTransfer,
    TransferRevision,
)
from penguin.web.services import session_view
from penguin.web.services.session_admission import SessionAdmissionError

if TYPE_CHECKING:
    from fastapi import Request

    from penguin.system.state import Session

__all__ = [
    "build_envelope",
    "decode_envelope",
    "encode_envelope",
    "fingerprint",
    "read_body",
    "transfer_capabilities",
]

# Tool arguments, outputs and message content are inert history. Session-level
# settings, local snapshots, approval state and execution credentials are not.
_METADATA = frozenset(
    {
        "title",
        "title_source",
        "tags",
        "agent_id",
        "agent_mode",
        "parent_agent_id",
        "parent_id",
        "parentID",
        "directory",
        "model_id",
        "provider_id",
        "providerID",
        "modelID",
        "variant",
        "message_count",
        "token_count",
        "tool_call_record_count",
        "tool_result_record_count",
        "llm_request_lifecycle_count",
        "continued_from",
        "continued_to",
        "archived_from",
        "original_created_at",
        "continuation_index",
        "source_session_tokens",
        "continuation_time",
        "archived_at_ms",
        session_view.GOAL_KEY,
        session_view.TODO_KEY,
        session_view.TRANSCRIPT_KEY,
        session_view.USAGE_KEY,
        session_view.AGENT_MODE_KEY,
        session_view.MODEL_ID_KEY,
        session_view.PROVIDER_ID_KEY,
        session_view.VARIANT_KEY,
        session_view.TITLE_SOURCE_KEY,
    }
)
_LOCAL_FIELDS = frozenset(
    {
        "permission",
        "permissions",
        "permissionmode",
        "permissionrules",
        "approvalpolicy",
        "allowedroots",
        "executionallowedroots",
        "grants",
        "security",
        "securitymode",
        "authorization",
        "apikey",
        "accesstoken",
        "refreshtoken",
        "credentials",
        "secret",
        "linkapikey",
        "headers",
        "authorizationheader",
        "password",
        "cookie",
        "linkexecution",
        "externalsubscriptionexecution",
        "executioncontext",
    }
)


def transfer_capabilities(limit: int) -> dict[str, Any]:
    """Describe the endpoints, validation policy and both wire and decoded limits."""
    return {
        "version": 1,
        "schema_version": 1,
        "format": "penguin.session",
        "export": "/api/v1/link/session/{id}/export",
        "import": "/api/v1/link/session/{id}/import",
        "max_bytes": limit,
        "max_sessions": MAX_TRANSFER_SESSIONS,
        "content_encodings": ["identity", "gzip"],
        "require_existing_session": True,
        "includes_children": True,
        "includes_receipts": False,
    }


async def read_body(request: Request, limit: int) -> tuple[bytearray, str]:
    """Read no more than the wire limit, including for chunked requests."""
    encoding = request.headers.get("content-encoding", "identity").lower().strip()
    if encoding not in {"identity", "gzip"}:
        raise SessionAdmissionError(415, "unsupported_content_encoding")
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdecimal():
            raise SessionAdmissionError(400, "invalid_content_length")
        digits = length.lstrip("0") or "0"
        if (len(digits), digits) > (len(str(limit)), str(limit)):
            raise SessionAdmissionError(413, "session_too_large", max_bytes=limit)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise SessionAdmissionError(413, "session_too_large", max_bytes=limit)
        body.extend(chunk)
    return body, encoding


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _reject_constant(_: str) -> NoReturn:
    raise ValueError("Non-finite JSON number")


def _integer(value: str) -> int:
    # Bound decimal conversion on Python builds predating the int digit limit.
    if len(value) > 1024:
        raise ValueError("Oversized JSON integer")
    return int(value)


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _checksum(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _portable(value: Any) -> Any:
    """Remove authority fields without altering tool evidence or visible text."""
    if isinstance(value, dict):
        return {
            key: item
            if key in {"arguments", "tool_arguments", "input", "output", "content"}
            else _portable(item)
            for key, item in value.items()
            if key.lower().replace("_", "").replace("-", "") not in _LOCAL_FIELDS
        }
    if isinstance(value, list):
        return [_portable(item) for item in value]
    return value


def _sanitize(native: NativeSession) -> None:
    native.metadata = _portable(
        {key: value for key, value in native.metadata.items() if key in _METADATA}
    )
    if session_view.GOAL_KEY in native.metadata:
        goal = normalize_goal(native.metadata[session_view.GOAL_KEY])
        if goal is None:
            raise ValueError("Invalid goal")
        # A run owner and its lease belong to a single running machine.
        for key in ("active_run_id", "active_run_owner", "active_run_started_at"):
            goal[key] = None
        native.metadata[session_view.GOAL_KEY] = goal
    for message in native.messages:
        message.metadata = _portable(message.metadata)
    native.llm_request_lifecycles = _portable(native.llm_request_lifecycles)
    native.tool_call_records = _portable(native.tool_call_records)
    native.tool_result_records = _portable(native.tool_result_records)


def fingerprint(session: Session) -> str:
    """Hash portable state independently of timestamps changed by a local save."""
    native = NativeSession.model_validate(session.to_dict())
    _sanitize(native)
    for key in ("message_count", "token_count"):
        native.metadata.pop(key, None)
    return _checksum(native.model_dump(exclude={"last_active"}))


def _revision(bundle: SessionTransfer) -> TransferRevision:
    for native in [bundle.session, *bundle.children]:
        _sanitize(native)
    bundle.children.sort(key=lambda item: item.id)
    messages = bundle.session.messages
    return TransferRevision(
        message_count=len(messages),
        last_message_id=messages[-1].id if messages else None,
        sha256=_checksum(bundle.model_dump(exclude={"revision", "penguin_version"})),
    )


def build_envelope(
    core: Any, sessions: list[Session], directory: str
) -> SessionTransfer:
    """Construct a validated export without mutating the live session graph."""
    root = sessions[0]
    meta = root.metadata
    model = session_view._resolve_session_model_state(core, root)
    envelope = SessionTransfer.model_validate(
        {
            "format": "penguin.session",
            "schema_version": 1,
            "penguin_version": __version__,
            "session": root.to_dict(),
            "children": [session.to_dict() for session in sessions[1:]],
            "directory": directory,
            "agent_mode": meta.get(session_view.AGENT_MODE_KEY)
            or meta.get("agent_mode")
            or "build",
            "model": model,
            "revision": {
                "message_count": 0,
                "last_message_id": None,
                "sha256": "0" * 64,
            },
        }
    )
    envelope.revision = _revision(envelope)
    return envelope


def encode_envelope(bundle: SessionTransfer, limit: int) -> bytes:
    """Reject snapshots larger than a future import can accept."""
    data = _canonical(bundle.model_dump())
    if len(data) > limit:
        raise SessionAdmissionError(413, "session_too_large", max_bytes=limit)
    return data


def decode_envelope(body: bytearray, encoding: str, limit: int) -> SessionTransfer:
    """Inflate a single complete gzip member, verify schema and check revision."""
    try:
        raw: bytes | bytearray = body
        if encoding == "gzip":
            inflater = zlib.decompressobj(zlib.MAX_WBITS | 16)
            raw = inflater.decompress(body, limit + 1)
            if len(raw) > limit or inflater.unconsumed_tail:
                raise SessionAdmissionError(413, "session_too_large", max_bytes=limit)
            if not inflater.eof or inflater.unused_data:
                raise ValueError("Truncated or concatenated gzip stream")
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_int=_integer,
        )
        bundle = SessionTransfer.model_validate(data)
        if _revision(bundle) != bundle.revision:
            raise SessionAdmissionError(422, "invalid_session_revision")
        return bundle
    except (TypeError, ValueError, OverflowError, RecursionError, zlib.error) as exc:
        # Do not reflect source messages, credential fields or host paths.
        raise SessionAdmissionError(422, "invalid_session_transfer") from exc
