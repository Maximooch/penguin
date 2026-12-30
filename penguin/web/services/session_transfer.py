"""Link-only native session export and guarded, non-merging restoration."""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi.responses import JSONResponse, Response

from penguin.core_runtime import process_lifecycle, session_lookup
from penguin.core_runtime.session_goal_store import get_session_goal_lock
from penguin.system.session_manager import SessionManager
from penguin.system.session_paths import is_indirect_path
from penguin.system.session_snapshots import (
    SnapshotConflict,
    SnapshotLimit,
    StoredSession,
    locked_copies,
)
from penguin.web.middleware.upload_limit import max_upload_bytes
from penguin.web.schemas.session_transfer import MAX_TRANSFER_SESSIONS
from penguin.web.services import (
    session_restore as restore,
    session_transfer_codec as codec,
)
from penguin.web.services.session_admission import SessionAdmissionError, validate_ids

if TYPE_CHECKING:
    from fastapi import Request

    from penguin.system.state import Session
    from penguin.web.schemas.session_transfer import SessionTransfer

__all__ = ["capabilities", "export_session", "import_session"]

logger = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}


def capabilities() -> dict[str, Any]:
    """Return the live transfer contract without probing the filesystem."""
    return codec.transfer_capabilities(max_upload_bytes())


def _stores(core: Any) -> tuple[SessionManager, list[SessionManager]]:
    manager = getattr(core, "conversation_manager", None)
    registered = session_lookup.iter_session_managers(manager)
    default = getattr(manager, "agent_session_managers", {}).get("default")
    default = default or getattr(manager, "session_manager", None)
    if not isinstance(default, SessionManager):
        raise SessionAdmissionError(503, "session_store_unavailable")
    workspace = (
        getattr(manager, "workspace_path", None)
        or getattr(getattr(core, "config", None), "workspace_path", None)
        or getattr(getattr(core, "runtime_config", None), "workspace_root", None)
    )
    if (
        not workspace
        or is_indirect_path(default.base_path)
        or not default.base_path.resolve().is_relative_to(Path(workspace).resolve())
    ):
        raise SessionAdmissionError(403, "invalid_session_store")
    return default, [store for store in registered if isinstance(store, SessionManager)]


def _local_bundle(core: Any, tree: dict[str, StoredSession]) -> SessionTransfer:
    sessions = [item.session for item in tree.values()]
    directory = restore.effective_directory(core, sessions[0])
    return codec.build_envelope(core, sessions, directory)


def _export(core: Any, session_id: str, limit: int) -> bytes:
    with locked_copies(*_stores(core)) as stores:
        tree = stores.tree(
            session_id, max_sessions=MAX_TRANSFER_SESSIONS, max_bytes=limit
        )
        if not tree:
            raise SessionAdmissionError(404, "session_not_found")
        for item in tree.values():
            restore.resolve_directory(
                core, restore.effective_directory(core, item.session)
            )
        bundle = _local_bundle(core, tree)
    return codec.encode_envelope(bundle, limit)


def _storage_error(exc: Exception, limit: int) -> JSONResponse:
    if isinstance(exc, SessionAdmissionError):
        return exc.response()
    if isinstance(exc, SnapshotLimit):
        return SessionAdmissionError(
            413, "session_too_large", max_bytes=limit
        ).response()
    if isinstance(exc, SnapshotConflict):
        return SessionAdmissionError(409, "session_conflict").response()
    if isinstance(exc, OSError):
        logger.error("Session transfer I/O failed", exc_info=True)
        return SessionAdmissionError(503, "session_store_unavailable").response()
    return SessionAdmissionError(422, "invalid_session_transfer").response()


async def export_session(core: Any, session_id: str) -> Response:
    """Send a complete native snapshot without blocking the event loop."""
    limit = max_upload_bytes()
    try:
        validate_ids(session_id)
        data = await asyncio.to_thread(_export, core, session_id, limit)
        return Response(data, media_type="application/json", headers=_NO_STORE)
    except (
        SessionAdmissionError,
        ValueError,
        TypeError,
        RecursionError,
        OSError,
    ) as exc:
        return _storage_error(exc, limit)


def _outcome(status: str, bundle: SessionTransfer) -> dict[str, Any]:
    return {
        "status": status,
        "session_id": bundle.session.id,
        "child_count": len(bundle.children),
        "revision": bundle.revision.model_dump(),
        "lossy": False,
    }


def _restore(
    core: Any,
    incoming: SessionTransfer,
    targets: list[Session],
    replace: bool,
    limit: int,
) -> dict[str, Any]:
    root = targets[0]
    with locked_copies(*_stores(core)) as stores:
        tree = stores.tree(root.id, max_sessions=MAX_TRANSFER_SESSIONS, max_bytes=limit)
        local = _local_bundle(core, tree) if tree else None
        if (
            local
            and incoming.revision == local.revision
            and local.directory == root.metadata["directory"]
        ):
            return _outcome("unchanged", local)

        def conflict() -> SessionAdmissionError:
            detail = {"revision": local.revision.model_dump()} if local else {}
            return SessionAdmissionError(409, "session_conflict", **detail)

        # Omitted children must never turn a replacement into an implicit merge.
        requested = {session.id for session in targets}
        if tree.keys() - requested or (
            tree and not replace and requested - tree.keys()
        ):
            raise conflict()
        changes = []
        result = {}
        for session in targets:
            current = tree.get(session.id)
            if current is not None:
                if restore.matches_import(current.session, session):
                    result[session.id] = current
                    continue
                if not replace or restore.history_length(
                    current.session
                ) > restore.history_length(session):
                    raise conflict()
                store = current.manager
            else:
                orphan = stores.find(session.id) if session is not root else None
                if orphan is not None:
                    # A process can die after committing a child but before its
                    # root. Reuse only an unchanged child of this exact import.
                    if restore.matches_import(
                        orphan.session, session, require_provenance=True
                    ):
                        result[session.id] = orphan
                        continue
                    raise conflict()
                store = stores.default
            entry = StoredSession(store, session)
            result[session.id] = entry
            changes.append(entry)

        if not changes and local is not None:
            return _outcome("unchanged", local)
        refs: dict[str, str] = {}
        for entry in changes:
            restore.prepare_history(entry.session, refs)
        stores.install(changes)
        restored = codec.build_envelope(
            core, [item.session for item in result.values()], root.metadata["directory"]
        )
        return _outcome("imported", restored)


async def _install(
    core: Any,
    incoming: SessionTransfer,
    targets: list[Session],
    replace: bool,
    limit: int,
) -> dict[str, Any]:
    ids = {session.id for session in targets}
    if ids & process_lifecycle.busy_session_ids(core):
        raise SessionAdmissionError(409, "session_busy")
    async with AsyncExitStack() as stack:
        # Sharing chat and goal gates prevents interleaved activation or a goal
        # transition from racing comparison with replacement.
        for sid in sorted(ids):
            await stack.enter_async_context(
                process_lifecycle.get_session_request_gate(core, sid)
            )
            goal_lock = get_session_goal_lock(core, sid)
            if goal_lock.locked():
                raise SessionAdmissionError(409, "session_busy")
            await stack.enter_async_context(goal_lock)
        if ids & process_lifecycle.busy_session_ids(core):
            raise SessionAdmissionError(409, "session_busy")
        result = await asyncio.to_thread(
            _restore, core, incoming, targets, replace, limit
        )
        directories = getattr(core, "_opencode_session_directories", None)
        if not isinstance(directories, dict):
            directories = {}
            core._opencode_session_directories = directories
        for session in targets:
            directories[session.id] = session.metadata["directory"]
        return result


async def import_session(
    core: Any,
    session_id: str,
    request: Request,
    *,
    replace: bool,
    directory: str | None,
) -> JSONResponse:
    """Check the complete upload and all target IDs before publishing any files."""
    limit = max_upload_bytes()
    try:
        validate_ids(session_id)
        body, encoding = await codec.read_body(request, limit)
        incoming = await asyncio.to_thread(codec.decode_envelope, body, encoding, limit)
        targets = await asyncio.to_thread(
            restore.restore_targets, core, incoming, session_id, directory
        )
        # A disconnected uploader cannot drop the locks around a worker that
        # is still committing to disk. A retried import observes the same result.
        operation = asyncio.create_task(
            _install(core, incoming, targets, replace, limit)
        )
        try:
            result = await asyncio.shield(operation)
        except asyncio.CancelledError:
            await asyncio.gather(operation, return_exceptions=True)
            raise
        return JSONResponse(result, headers=_NO_STORE)
    except (
        SessionAdmissionError,
        ValueError,
        TypeError,
        RecursionError,
        OSError,
    ) as exc:
        return _storage_error(exc, limit)
