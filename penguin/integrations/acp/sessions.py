"""ACP workspace ownership and replay stored with native Penguin sessions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from acp import RequestError
from acp.helpers import text_block
from acp.schema import ContentToolCallContent, SessionNotification, ToolCallProgress

from penguin.system.session_paths import is_session_id

__all__ = ["SessionRegistry"]


class SessionRegistry:
    """Use the core's transaction-safe session store without a second database."""

    def __init__(self, core: Any, allowed_roots: tuple[Path, ...]) -> None:
        manager = getattr(core, "conversation_manager", None)
        self.store = getattr(manager, "session_manager", None)
        self.allowed_roots = allowed_roots

    @property
    def available(self) -> bool:
        return self.store is not None

    def get(self, sid: str) -> Any:
        """Load only indexed, syntactically safe IDs; never interpolate paths."""
        if not self.available or not is_session_id(sid):
            raise RequestError.invalid_params({"reason": "Unknown ACP session"})
        if sid not in self.store.session_index:
            raise RequestError.invalid_params({"reason": "Unknown ACP session"})
        previous = self.store.current_session
        try:
            session = self.store.load_session(sid)
        finally:
            self.store.current_session = previous
        if session is None or session.id != sid:
            raise RequestError.internal_error(
                {"reason": "Session could not be restored"}
            )
        return session

    def validate_roots(
        self, cwd: Path, additional: list[str] | None
    ) -> tuple[Path, ...]:
        if additional is not None and (
            not isinstance(additional, list) or len(additional) > 32
        ):
            raise RequestError.invalid_params(
                {"reason": "Invalid additional directories"}
            )
        roots = [cwd]
        for raw in additional or []:
            if not isinstance(raw, str) or not Path(raw).is_absolute():
                raise RequestError.invalid_params(
                    {"reason": "Additional roots must be absolute"}
                )
            path = Path(raw).resolve()
            if not path.is_dir() or not any(
                path.is_relative_to(root) for root in self.allowed_roots
            ):
                raise RequestError.invalid_params(
                    {"reason": "Additional root is outside authorized directories"}
                )
            if path not in roots:
                roots.append(path)
        return tuple(roots)

    def create(self, sid: str, cwd: Path, roots: tuple[Path, ...] = ()) -> None:
        if not self.available:
            return
        session = self.get(sid)
        session.metadata["acp_workspace"] = str(cwd)
        session.metadata["acp_history"] = []
        session.metadata["acp_additional_directories"] = [
            str(root) for root in roots if root != cwd
        ]
        session.metadata["execution_allowed_roots"] = [
            str(root) for root in self.execution_roots(sid, roots or (cwd,))
        ]
        self.save(session)

    def discard_new(self, sid: str, previous: Any) -> None:
        """Undo only the just-created native session before it has an owner."""
        if not is_session_id(sid) or sid not in self.store.session_index:
            return
        current = self.store.current_session
        if not self.store.delete_session(sid):
            raise RequestError.internal_error({"reason": "Session rollback failed"})
        if current is not None and current.id == sid:
            self.store.current_session = previous
        assets = self.store.base_path.resolve() / "acp-assets" / sid
        if assets.resolve() == assets and assets.is_dir() and not any(assets.iterdir()):
            assets.rmdir()

    def execution_roots(self, sid: str, roots: tuple[Path, ...]) -> tuple[Path, ...]:
        """Include only this session's private copies of attached resources."""
        if not self.available:
            return roots
        if not is_session_id(sid):
            raise RequestError.invalid_params({"reason": "Unknown ACP session"})
        base = self.store.base_path.resolve()
        assets = base / "acp-assets" / sid
        if assets.resolve() != assets or not assets.is_relative_to(base):
            raise RequestError.invalid_params({"reason": "Unsafe attachment directory"})
        assets.mkdir(parents=True, exist_ok=True)
        return (*roots, assets)

    def save(self, session: Any) -> None:
        if not self.store.save_session(session):
            raise RequestError.internal_error(
                {"reason": "Could not persist ACP session"}
            )

    def cwd(self, session: Any) -> Path | None:
        """Validate immutable ownership against currently authorized roots."""
        raw = session.metadata.get("acp_workspace")
        if not isinstance(raw, str):
            return None
        path = Path(raw)
        if not path.is_absolute():
            return None
        resolved = path.resolve()
        if str(resolved) != raw or not resolved.is_dir():
            return None
        if not any(resolved.is_relative_to(root) for root in self.allowed_roots):
            return None
        return resolved

    def record(self, sid: str, update: Any) -> None:
        """Append one update without rewriting the growing transcript."""
        self.append(sid, update.model_dump(by_alias=True, exclude_none=True))

    def append(self, sid: str, payload: dict[str, Any]) -> None:
        """Append a validated update or a child-targeted replay envelope."""
        if not self.available:
            return
        session = self.get(sid)
        path = self._journal_path(session)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with path.open("x", encoding="utf-8") as output:
                for record in session.metadata.get("acp_history", []):
                    output.write(json.dumps(record) + "\n")
        with path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(payload) + "\n")

    def checkpoint(self, sid: str) -> None:
        """Persist native model state once at the turn boundary."""
        if self.available:
            session = self.get(sid)
            if self._journal_path(session).exists():
                session.metadata.pop("acp_history", None)
            self.save(session)

    def commit_replay(
        self, session: Any, roots: tuple[Path, ...], updates: list[dict[str, Any]]
    ) -> None:
        """Publish replay results and roots together after transport delivery."""
        with self.store._store_lock:
            path = self._journal_path(session)
            metadata = session.metadata
            prior = metadata.copy()
            new_roots = [str(root) for root in self.execution_roots(session.id, roots)]
            if updates and not path.exists():
                updates = [*metadata.get("acp_history", []), *updates]
            payload = "".join(json.dumps(item) + "\n" for item in updates).encode()
            initial = path.stat() if path.exists() else None
            offset = initial.st_size if initial else 0
            try:
                if payload:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("ab" if initial else "xb") as journal:
                        journal.write(payload)
                metadata["acp_additional_directories"] = [
                    str(root) for root in roots[1:]
                ]
                metadata["execution_allowed_roots"] = new_roots
                self.save(session)
            except BaseException:
                metadata.clear()
                metadata.update(prior)
                if payload and path.exists():
                    with path.open("r+b") as journal:
                        journal.seek(offset)
                        # Never truncate another session writer's records.
                        if journal.read(len(payload) + 1) == payload:
                            journal.truncate(offset)
                    if initial is None and path.stat().st_size == 0:
                        path.unlink()
                raise

    def _journal_path(self, session: Any) -> Path:
        if not is_session_id(session.id):
            raise RequestError.invalid_params({"reason": "Invalid replay storage"})
        base = self.store.base_path.resolve()
        path = base / "acp-history" / (session.id + ".jsonl")
        if self.cwd(session) is None or not path.resolve().is_relative_to(base):
            raise RequestError.invalid_params({"reason": "Invalid replay storage"})
        return path

    def _records(self, session: Any) -> list[dict[str, Any]]:
        path = self._journal_path(session)
        if not path.exists():
            return session.metadata.get("acp_history", [])
        records = []
        offset = 0
        with path.open("rb") as source:
            lines = source.readlines()
        for index, line in enumerate(lines):
            try:
                records.append(json.loads(line))
            except (ValueError, UnicodeError):
                if index != len(lines) - 1 or line.endswith(b"\n"):
                    raise RequestError.internal_error(
                        {"reason": "Invalid replay journal"}
                    ) from None
                # A crash may leave an incomplete final append. Keep all complete
                # records and remove the uncommitted tail before future appends.
                with path.open("r+b") as output:
                    output.truncate(offset)
            offset += len(line)
        return records

    def history(self, session: Any) -> list[Any]:
        """Validate stored updates before replay; fail rather than omit records.

        Tool calls that never reported completion end with a synthesized
        failure. Nothing is written; see ``replay_history``.
        """
        return self.replay_history(session)[0]

    def replay_history(self, session: Any) -> tuple[list[Any], list[Any]]:
        """Return the replay and, separately, the failures it synthesized.

        The caller records the synthesized failures once the load that uses
        them has succeeded, so a refused or failed load changes no history.
        """
        try:
            updates = [
                item
                if "acp_target" in item
                else SessionNotification(session_id=session.id, update=item).update
                for item in self._records(session)
            ]
        except (TypeError, ValueError):
            raise RequestError.internal_error(
                {"reason": "Invalid ACP replay history"}
            ) from None
        pending: set[str] = set()
        background: set[str] = set()
        # Native child envelopes: (child, call id) still open at the end.
        child_pending: dict[tuple[str, str], None] = {}
        for update in updates:
            if isinstance(update, dict):
                inner = update.get("update")
                if not isinstance(inner, dict) or inner.get("sessionUpdate") not in {
                    "tool_call",
                    "tool_call_update",
                }:
                    continue
                call = (str(update.get("acp_target")), str(inner.get("toolCallId")))
                meta = inner.get("_meta")
                if isinstance(meta, dict) and meta.get("penguin_process"):
                    continue  # background processes are settled by ProcessTracker
                if inner.get("status") in {"completed", "failed"}:
                    child_pending.pop(call, None)
                else:
                    child_pending[call] = None
                continue
            if update.session_update not in {"tool_call", "tool_call_update"}:
                continue
            if (getattr(update, "field_meta", None) or {}).get("penguin_process"):
                background.add(update.tool_call_id)
            if update.status in {"completed", "failed"}:
                pending.discard(update.tool_call_id)
            else:
                pending.add(update.tool_call_id)
        synthesized: list[Any] = []
        for call_id in sorted(pending - background):
            failed = ToolCallProgress(
                session_update="tool_call_update",
                tool_call_id=call_id,
                status="failed",
                content=[
                    ContentToolCallContent(
                        type="content",
                        content=text_block(
                            "Connection ended before this tool reported completion."
                        ),
                    )
                ],
            )
            synthesized.append(failed)
        for target, call_id in child_pending:
            synthesized.append(
                {
                    "acp_target": target,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": call_id,
                        "status": "failed",
                        "content": [
                            {
                                "type": "content",
                                "content": {
                                    "type": "text",
                                    "text": "Connection ended before this tool "
                                    "reported completion.",
                                },
                            }
                        ],
                    },
                }
            )
        return updates + synthesized, synthesized
