"""Native Link export/import, privacy, replay and storage failure contracts."""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from penguin.core_runtime.session_goals import create_goal
from penguin.system.conversation import ConversationSystem
from penguin.system.session_manager import SessionManager
from penguin.system.state import Message, MessageCategory, Session
from penguin.web import routes
from penguin.web.services import session_restore, session_view

_EXPORT = "/api/v1/link/session/root/export"
_IMPORT = "/api/v1/link/session/root/import"
_CAPS = "/api/v1/link/capabilities"
_CONTEXT = MessageCategory.CONTEXT
_DIALOG = MessageCategory.DIALOG


def _export(runtime: Any, path: str = _EXPORT) -> dict[str, Any]:
    result = runtime.client.get(path, headers=runtime.link)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    return result.json()


def _put(runtime: Any, body: Any, path: str = _IMPORT, **params: Any) -> Any:
    return runtime.client.put(path, json=body, headers=runtime.link, params=params)


def _replace_machine(runtime: Any) -> SessionManager:
    """Remove every in-memory identity, retaining only the test server and roots."""
    runtime.store = SessionManager(
        str(runtime.workspace / "new" / "conversations"), auto_save_interval=0
    )
    runtime.core.conversation_manager.session_manager = runtime.store
    runtime.core.conversation_manager.agent_session_managers = {
        "default": runtime.store
    }
    runtime.core._opencode_session_directories = {}
    return runtime.store


def _seed(runtime: Any, *, children: bool = False) -> dict[str, Any]:
    root = Session(id="root")
    root.metadata = {
        "title": "Named session",
        "directory": str(runtime.project),
        "permission": [{"permission": "*", "action": "allow"}],
        "approval_policy": {"shell": "allow"},
        "secret": "forbidden-token",
        "_opencode_revert_snapshot_v1": {"path": "do-not-migrate"},
        session_view.MODEL_ID_KEY: "gpt-5",
        session_view.PROVIDER_ID_KEY: "openai",
        session_view.AGENT_MODE_KEY: "plan",
        session_view.VARIANT_KEY: "high",
        session_view.GOAL_KEY: {
            **create_goal("Finish work"),
            "active_run_owner": "owner-secret",
        },
        session_view.TODO_KEY: [{"content": "Check", "status": "pending"}],
        session_view.TRANSCRIPT_KEY: {
            "order": ["m"],
            "messages": {
                "m": {
                    "info": {"id": "m", "role": "assistant", "sessionID": "root"},
                    "part_order": ["p"],
                    "parts": {
                        "p": {
                            "type": "tool",
                            "sessionID": "root",
                            "state": {"status": "running", "input": {"arg": "v"}},
                        }
                    },
                }
            },
        },
    }
    for msg in (
        Message("system", "Keep this prompt.", MessageCategory.SYSTEM, tokens=5),
        Message("system", "Loaded context", _CONTEXT, metadata={"source": "README"}),
        Message(
            "user",
            [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}],
            _DIALOG,
            tokens=34,
        ),
        Message(
            "assistant",
            "",
            _DIALOG,
            metadata={
                "tool_calls": [
                    {
                        "id": cid,
                        "type": "function",
                        "function": {
                            "name": "execute_command",
                            "arguments": '{"command":"do not run"}',
                        },
                    }
                    for cid in ("done", "lost")
                ],
                "permission_mode": "full_access",
            },
        ),
        Message(
            "tool",
            "done once",
            MessageCategory.SYSTEM_OUTPUT,
            metadata={"tool_call_id": "done", "status": "completed"},
        ),
        Message("user", "next turn", _DIALOG, tokens=3),
    ):
        root.add_message(msg)
    root.llm_request_lifecycles = [{"request_id": "req", "status": "completed"}]
    root.tool_call_records = [
        {"call_id": name, "name": "execute_command", "arguments_preview": "{}"}
        for name in ("done", "lost", "record-only")
    ]
    root.tool_result_records = [
        {"call_id": "done", "status": "completed", "output_preview": "done once"}
    ]
    assert runtime.store.save_session(root)
    if children:
        # An unregistered agent store simulates a cold-start export.
        agent = SessionManager(
            str(runtime.store.base_path / "worker"), auto_save_interval=0
        )
        for sid, parent in (("child", "root"), ("grand", "child")):
            child = Session(
                id=sid,
                metadata={
                    "agent_id": "worker",
                    "parentID": parent,
                    "permissions": {"all": True},
                },
            )
            child.add_message(Message("user", sid, _DIALOG))
            assert agent.save_session(child)
        unrelated = Session(id="unrelated", metadata={"parentID": "other"})
        assert agent.save_session(unrelated)
    return _export(runtime)


def _checksum(payload: dict[str, Any]) -> None:
    """Independently compute a v1 checksum for a deliberately edited fixture."""
    body = {
        key: value
        for key, value in payload.items()
        if key not in {"revision", "penguin_version"}
    }
    raw = json.dumps(
        body, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()
    payload["revision"]["sha256"] = hashlib.sha256(raw).hexdigest()


def test_auth_scopes_only_allow_exact_service_methods(link_runtime: Any) -> None:
    rt = link_runtime
    for method, path in (
        ("GET", _EXPORT),
        ("PUT", _IMPORT),
    ):
        assert rt.client.request(method, path).status_code == 401
        assert rt.client.request(method, path, headers=rt.ordinary).status_code == 403
    for method, path in (
        ("POST", _IMPORT),
        ("GET", _IMPORT),
        ("PUT", _EXPORT),
        ("GET", _EXPORT + "/extra"),
        ("GET", _EXPORT.replace("root", "bad.name")),
        ("GET", _EXPORT.replace("root", "nested%2Ffile")),
        ("GET", _EXPORT.replace("root", "session_index")),
        ("GET", "/api/v1/session/root/message"),
    ):
        assert rt.client.request(method, path, headers=rt.link).status_code == 403
    missing = rt.client.get(_EXPORT, headers=rt.link)
    assert missing.status_code == 404
    assert missing.json() == {"code": "session_not_found"}


def test_transfer_requires_dedicated_key_even_without_middleware(
    link_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = link_runtime
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_core] = lambda: rt.core
    with TestClient(app) as client:
        assert client.get(_EXPORT, headers=rt.ordinary).status_code == 403
        assert client.put(_IMPORT, content=b"invalid").status_code == 403
        assert (
            client.put(_IMPORT.replace("root", "bad.id"), headers=rt.link).status_code
            == 422
        )
        monkeypatch.delenv("LINK_API_KEY")
        assert client.get(_EXPORT, headers=rt.link).status_code == 503


def test_native_round_trip_preserves_history_and_repairs_incomplete_calls(
    link_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = link_runtime
    source = _seed(rt, children=True)
    assert source["format"] == "penguin.session"
    assert source["schema_version"] == 1
    assert source["penguin_version"]
    assert source["revision"]["message_count"] == 6
    assert (
        source["revision"]["last_message_id"] == source["session"]["messages"][-1]["id"]
    )
    checked = copy.deepcopy(source)
    _checksum(checked)
    assert checked == source
    assert source["model"] == {
        "providerID": "openai",
        "modelID": "gpt-5",
        "variant": "high",
    }
    assert source["agent_mode"] == "plan"
    assert [s["id"] for s in source["children"]] == ["child", "grand"]
    raw = json.dumps(source)
    for secret in (
        "forbidden-token",
        "owner-secret",
        "full_access",
        "do-not-migrate",
        "permissions",
        "approval_policy",
    ):
        assert secret not in raw
    assert rt.store.read_session("root").session.metadata["permission"]

    # Extra fields neither change the portable checksum nor become authority.
    source["session"]["metadata"]["permission"] = [{"action": "allow"}]
    source["session"]["metadata"]["execution_allowed_roots"] = ["C:/"]
    source["children"][0]["metadata"]["approval_policy"] = {"shell": "allow"}
    source["permissions"] = ["*"]
    source["session"]["messages"][0]["metadata"]["permissionMode"] = "full_access"
    store = _replace_machine(rt)
    monkeypatch.setattr(session_restore, "_current_ref", lambda directory: "f" * 40)
    response = rt.client.put(
        _IMPORT,
        content=gzip.compress(json.dumps(source).encode()),
        headers={
            **rt.link,
            "Content-Encoding": "gzip",
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "imported"
    assert response.json()["lossy"] is False
    assert response.json()["child_count"] == 2
    assert response.headers["cache-control"] == "no-store"
    assert set(store.session_index) == {"root", "child", "grand"}
    assert store.current_session is None
    assert rt.core._opencode_session_directories == dict.fromkeys(
        ("root", "child", "grand"), str(rt.project.resolve())
    )
    session = store.read_session("root").session
    assert "permission" not in session.metadata
    assert "execution_allowed_roots" not in session.metadata
    assert "permissionMode" not in session.messages[0].metadata
    assert "approval_policy" not in store.read_session("child").session.metadata
    assert session.messages[0].category == MessageCategory.SYSTEM
    assert session.messages[2].content == source["session"]["messages"][2]["content"]
    assert session.messages[2].tokens == 34
    assert (
        session.messages[3].metadata["tool_calls"][0]["function"]["arguments"]
        == '{"command":"do not run"}'
    )
    assert session.metadata[session_view.GOAL_KEY]["status"] == "paused"
    assert session.metadata[session_view.GOAL_KEY]["active_run_owner"] is None
    assert session.metadata[session_view.TODO_KEY][0]["content"] == "Check"
    assert session.llm_request_lifecycles == source["session"]["llm_request_lifecycles"]
    assert session.metadata[session_view.AGENT_MODE_KEY] == "plan"
    assert session.metadata[session_view.MODEL_ID_KEY] == "gpt-5"
    assert session.messages[4].content == "done once"
    assert session.messages[5].role == "tool"
    assert session.messages[5].metadata["tool_call_id"] == "lost"
    assert session.messages[5].metadata["status"] == "interrupted"
    assert "outcome unknown" in session.messages[5].content
    assert session.messages[6].content == "next turn"
    assert {
        record["call_id"]: record["status"] for record in session.tool_result_records
    } == {"done": "completed", "lost": "interrupted", "record-only": "interrupted"}
    transcript = session.metadata[session_view.TRANSCRIPT_KEY]["messages"]["m"]
    assert transcript["parts"]["p"]["state"]["status"] == "error"
    assert "outcome unknown" in transcript["parts"]["p"]["state"]["error"]
    notes = [
        m for m in session.messages if m.metadata.get("source") == "session_restore"
    ]
    assert len(notes) == 1 and notes[0].category == _CONTEXT
    assert (
        "f" * 40 in notes[0].content
        and "Background processes are gone" in notes[0].content
    )
    # Verify the actual provider-facing order, not just serialized message order.
    conversation = ConversationSystem.__new__(ConversationSystem)
    replay = conversation._format_session_messages(session)
    index = next(i for i, m in enumerate(replay) if m.get("tool_calls"))
    assert [m.get("tool_call_id") for m in replay[index + 1 : index + 3]] == [
        "done",
        "lost",
    ]
    assert replay[index + 3]["role"] == "user"
    assert _export(rt)["revision"] == response.json()["revision"]
    assert not (rt.workspace / "chat-requests.sqlite3").exists()


def test_same_payload_no_op_survives_disk_reopen_and_detects_divergence(
    link_runtime: Any,
) -> None:
    rt = link_runtime
    source = _seed(rt, children=True)
    assert _put(rt, source).json()["status"] == "unchanged"
    store = _replace_machine(rt)
    assert _put(rt, source).json()["status"] == "imported"
    files = {
        f: (f.stat().st_mtime_ns, f.read_bytes())
        for f in store.base_path.glob("*.json")
    }
    reopened = _replace_machine(rt)
    assert _put(rt, source).json()["status"] == "unchanged"
    assert files == {f: (f.stat().st_mtime_ns, f.read_bytes()) for f in files}
    loaded = reopened.load_session("root")
    loaded.metadata["title"] = "Locally edited"
    assert reopened.save_session(loaded)
    current = _export(rt)
    conflict = _put(rt, source)
    assert conflict.status_code == 409
    assert conflict.json() == {
        "code": "session_conflict",
        "revision": current["revision"],
    }
    assert _put(rt, source, replace=True).json()["status"] == "imported"
    assert loaded.metadata["title"] == "Named session"
    assert reopened.current_session is loaded
    loaded.add_message(Message("user", "newer", _DIALOG))
    reopened.track_modified_session(loaded)
    assert _put(rt, source, replace=True).status_code == 409
    assert reopened.current_session.messages[-1].content == "newer"


def test_import_rebinds_target_id_and_every_child_to_local_directory(
    link_runtime: Any,
) -> None:
    rt = link_runtime
    source = _seed(rt, children=True)
    store = _replace_machine(rt)
    # The previous machine may have used another OS and project location.
    source["directory"] = "/previous/project"
    source["session"]["metadata"]["directory"] = "/previous/project"
    source["children"][0]["metadata"]["directory"] = "/previous/child"
    _checksum(source)
    path = _IMPORT.replace("root", "chosen-id")
    response = _put(rt, source, path)
    assert response.status_code == 422
    assert response.json() == {"code": "invalid_session_directory"}
    assert not store.session_index
    target = rt.project / "checkout"
    target.mkdir()
    restored = _put(rt, source, path, directory=str(target))
    assert restored.status_code == 200, restored.text
    assert restored.json()["session_id"] == "chosen-id"
    assert store.read_session("root").status == "missing"
    root = store.read_session("chosen-id").session
    assert root.metadata["directory"] == str(target.resolve())
    transcript = root.metadata[session_view.TRANSCRIPT_KEY]["messages"]["m"]
    assert transcript["info"]["sessionID"] == "chosen-id"
    assert transcript["parts"]["p"]["sessionID"] == "chosen-id"
    child = store.read_session("child").session
    assert child.metadata["parentID"] == "chosen-id"
    assert child.metadata["directory"] == str(target.resolve())
    assert store.read_session("grand").session.metadata["parentID"] == "child"
    assert _put(rt, source, path, directory=str(target)).json()["status"] == "unchanged"


def test_invalid_or_escaping_directories_cannot_write(link_runtime: Any) -> None:
    rt = link_runtime
    source = _seed(rt, children=True)
    store = _replace_machine(rt)
    outside = rt.project.parent / "project-other"
    outside.mkdir()
    for directory in (
        str(outside),
        str(rt.project / ".." / outside.name),
        str(rt.project / "missing"),
        "C:relative",
        ".",
        "",
        "//some-host/share",
        "\\\\server\\share",
    ):
        result = _put(rt, source, directory=directory)
        assert result.status_code == 422, result.text
        assert result.json() == {"code": "invalid_session_directory"}
    source["children"][0]["metadata"]["directory"] = str(outside)
    _checksum(source)
    assert _put(rt, source).status_code == 422
    assert not store.session_index
    assert not rt.core._opencode_session_directories


def test_transfer_boundaries_reject_bad_schema_hash_and_disconnected_graph(
    link_runtime: Any,
) -> None:
    rt = link_runtime
    source = _seed(rt, children=True)
    store = _replace_machine(rt)
    for change in (
        lambda b: b.update(schema_version=2),
        lambda b: b.update(schema_version=True),
        lambda b: b.update(format="link.transcript"),
        lambda b: b["session"].update(id="../other"),
        lambda b: b["session"]["messages"][0].update(tokens=-1),
        lambda b: b["session"]["messages"][0].update(category="MADE_UP"),
        lambda b: b["session"]["messages"][0].update(content="changed after checksum"),
        lambda b: b["children"][0].update(id="ROOT"),
        lambda b: b["children"][0]["metadata"].update(parentID="grand"),
        lambda b: b["children"][0]["metadata"].update(parentID="detached"),
        lambda b: b["children"][0]["metadata"].update(parent_id="unrelated"),
        lambda b: b["revision"].update(message_count=999),
    ):
        body = copy.deepcopy(source)
        change(body)
        reply = _put(rt, body)
        assert reply.status_code == 422, reply.text
        assert set(reply.json()) == {"code"}
    assert _put(rt, source, _IMPORT.replace("root", "child")).status_code == 422
    assert not store.session_index


def test_wire_and_decoded_size_limits_cover_gzip_and_chunked_uploads(
    link_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = link_runtime
    source = _seed(rt)
    data = json.dumps(source).encode()
    assert len(gzip.compress(data)) < len(data) - 1
    monkeypatch.setenv("PENGUIN_MAX_UPLOAD_BYTES", str(len(data) - 1))
    caps = rt.client.get(_CAPS, headers=rt.link).json()
    assert caps["session_transfer"]["format"] == "penguin.session"
    assert caps["session_transfer"]["max_bytes"] == len(data) - 1
    assert "gzip" in caps["session_transfer"]["content_encodings"]
    assert caps["session_transfer"]["includes_receipts"] is False
    store = _replace_machine(rt)
    for body, headers in (
        (data, {}),
        (iter([data[:256], data[256:]]), {}),
        (gzip.compress(data), {"Content-Encoding": "gzip"}),
        (gzip.compress(b" " * 2_000_000), {"Content-Encoding": "gzip"}),
        (b"", {"Content-Length": "9" * 5000}),
    ):
        reply = rt.client.put(_IMPORT, content=body, headers={**rt.link, **headers})
        assert reply.status_code == 413, reply.text
        assert reply.json()["code"] == "session_too_large"
    assert not store.session_index
    monkeypatch.setenv("PENGUIN_MAX_UPLOAD_BYTES", str(len(data)))
    assert (
        rt.client.put(
            _IMPORT,
            content=gzip.compress(data),
            headers={**rt.link, "Content-Encoding": "gzip"},
        ).status_code
        == 200
    )
    assert rt.client.get(_EXPORT, headers=rt.link).status_code == 413


def test_bad_json_and_gzip_are_rejected_without_exposing_body(
    link_runtime: Any,
) -> None:
    rt = link_runtime
    compressed = gzip.compress(b'{"secret":"never echo"}')
    for body, encoding in (
        (compressed[:-1], "gzip"),
        (compressed + gzip.compress(b"second"), "gzip"),
        (compressed + b"extra", "gzip"),
        (b"not a gzip stream", "gzip"),
        (b'{"a":1,"a":2}', "identity"),
        (b"[" * 2000 + b"]" * 2000, "identity"),
        (b'{"secret":"never echo","x":NaN}', "identity"),
        (bytes([255]), "identity"),
    ):
        response = rt.client.put(
            _IMPORT, content=body, headers={**rt.link, "Content-Encoding": encoding}
        )
        assert response.status_code == 422
        assert response.json() == {"code": "invalid_session_transfer"}
    assert (
        rt.client.put(
            _IMPORT, content=b"x", headers={**rt.link, "Content-Encoding": "br"}
        ).status_code
        == 415
    )
    assert not rt.store.session_index


def test_replacement_cannot_clobber_unrelated_or_longer_children(
    link_runtime: Any,
) -> None:
    rt = link_runtime
    body = _seed(rt, children=True)
    store = _replace_machine(rt)
    alien = Session(id="child")
    assert store.save_session(alien)
    assert _put(rt, body, replace=True).status_code == 409
    assert set(store.session_index) == {"child"}
    assert store.delete_session("child")
    assert _put(rt, body).status_code == 200
    child = store.load_session("child")
    child.add_message(Message("assistant", "new local work", _DIALOG))
    assert store.save_session(child)
    before = (store.base_path / "root.json").read_bytes()
    assert _put(rt, body, replace=True).status_code == 409
    assert (store.base_path / "root.json").read_bytes() == before
    assert store.read_session("child").session.messages[-1].content == "new local work"


def test_import_busy_session_and_busy_child_are_rejected(link_runtime: Any) -> None:
    rt = link_runtime
    body = _seed(rt, children=True)
    store = _replace_machine(rt)
    for sid in ("root", "child", "grand"):
        rt.core._opencode_stream_states = {sid: {"active": True}}
        result = _put(rt, body, replace=True)
        assert result.status_code == 409
        assert result.json() == {"code": "session_busy"}
        assert not store.session_index


def test_simultaneous_imports_share_a_single_restoration(
    link_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = link_runtime
    source = _seed(rt, children=True)
    store = _replace_machine(rt)
    entered = threading.Event()
    release = threading.Event()
    calls = []
    save = store.save_session

    def blocked_save(session: Session) -> bool:
        calls.append(session.id)
        entered.set()
        assert release.wait(timeout=8)
        return save(session)

    monkeypatch.setattr(store, "save_session", blocked_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_put, rt, source)
        assert entered.wait(timeout=5)
        try:
            second = pool.submit(_put, rt, source)
            assert rt.client.get(_CAPS, headers=rt.link).status_code == 200
        finally:
            release.set()
        assert first.result(timeout=8).json()["status"] == "imported"
        assert second.result(timeout=8).json()["status"] == "unchanged"
    assert sorted(calls) == ["child", "grand", "root"]


def test_failed_root_save_rolls_back_children_index_and_pending_saves(
    link_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = link_runtime
    body = _seed(rt, children=True)
    store = _replace_machine(rt)
    old = Session(id="root")
    old.add_message(Message("user", "previous contents", _DIALOG))
    assert store.save_session(old)
    old = store.load_session("root")
    store.request_save(old, debounce_seconds=60)
    originals = {p.name: p.read_bytes() for p in store.base_path.glob("*.json*")}
    save = store.save_session

    def fail_after_write(session: Session) -> bool:
        success = save(session)
        return success and session.id != "root"

    with monkeypatch.context() as injected:
        injected.setattr(store, "save_session", fail_after_write)
        result = _put(rt, body, replace=True)
    assert result.status_code == 503
    assert result.json()["code"] == "session_store_unavailable"
    assert {
        p.name: p.read_bytes() for p in store.base_path.glob("*.json*")
    } == originals
    assert set(store.session_index) == {"root"}
    assert store.current_session is old
    assert store.sessions["root"] == (old, True)
    assert store.flush_pending_saves() == 1
    assert _put(rt, body, replace=True).json()["status"] == "imported"
    assert set(store.session_index) == {"root", "child", "grand"}


def test_continuation_archive_and_live_id_both_move(link_runtime: Any) -> None:
    rt = link_runtime
    root = Session(id="root")
    for index in range(12):
        root.add_message(Message("user", f"part-{index}", _DIALOG))
    rt.store.max_messages_per_session = 6
    assert rt.store.save_session(root)
    continuation = rt.store.create_continuation_session(root)
    archive_id = continuation.metadata["continued_from"]
    source = _export(rt)
    assert source["children"][0]["id"] == archive_id
    store = _replace_machine(rt)
    result = _put(rt, source)
    assert result.status_code == 200, result.text
    assert store.read_session("root").session.metadata["continued_from"] == archive_id
    archive = store.read_session(archive_id).session
    assert archive.metadata["continued_to"] == "root"
    assert [m.content for m in archive.messages[:12]] == [
        f"part-{i}" for i in range(12)
    ]
    assert _put(rt, source).json()["status"] == "unchanged"


@pytest.mark.parametrize(
    "filename", ["root.json", "root.json.bak", "session_index.json.lock"]
)
def test_hard_link_to_another_file_is_never_used_for_storage(
    link_runtime: Any, filename: str
) -> None:
    rt = link_runtime
    body = _seed(rt)
    store = _replace_machine(rt)
    destination = store.base_path / filename
    destination.unlink(missing_ok=True)
    sentinel = rt.project / "sentinel"
    sentinel.write_text("untouched", encoding="utf-8")
    destination.hardlink_to(sentinel)
    assert _put(rt, body, replace=True).status_code == 422
    assert sentinel.read_text(encoding="utf-8") == "untouched"
    assert destination.samefile(sentinel)
    assert not store.session_index


def test_intermediate_directory_link_is_rejected_before_probing_git(
    link_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = link_runtime
    body = _seed(rt)
    store = _replace_machine(rt)
    intermediate = rt.project / "intermediate"
    nested = intermediate / "nested"
    nested.mkdir(parents=True)
    original = session_restore.is_indirect_path
    monkeypatch.setattr(
        session_restore, "is_indirect_path", lambda p: p == intermediate or original(p)
    )
    monkeypatch.setattr(
        session_restore, "_current_ref", lambda _: pytest.fail("should not probe Git")
    )
    reply = _put(rt, body, directory=str(nested))
    assert reply.status_code == 422 and reply.json() == {
        "code": "invalid_session_directory"
    }
    assert not store.session_index


def test_git_ref_probe_uses_only_fixed_argv_and_local_checkout(
    link_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    rt = link_runtime
    body = _seed(rt)
    _replace_machine(rt)
    target = rt.project / "folder & echo hello"
    target.mkdir()
    seen = []

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        seen.append(args)
        assert kwargs["shell"] is False
        assert kwargs["timeout"] == 3
        assert kwargs["env"]["GIT_ALLOW_PROTOCOL"] == ""
        assert "GIT_DIR" not in kwargs["env"]
        return SimpleNamespace(returncode=0, stdout=b"a" * 40 + b"\n")

    monkeypatch.setenv("GIT_DIR", "untrusted")
    monkeypatch.setattr(session_restore.shutil, "which", lambda name: "git.exe")
    monkeypatch.setattr(session_restore.subprocess, "run", run)
    assert _put(rt, body, directory=str(target)).status_code == 200
    assert seen == [
        ["git.exe", "-C", str(target.resolve()), "rev-parse", "--verify", "HEAD"]
    ]


def test_retry_can_finish_identical_children_if_process_died_before_root(
    link_runtime: Any,
) -> None:
    rt = link_runtime
    body = _seed(rt, children=True)
    store = _replace_machine(rt)
    assert _put(rt, body).status_code == 200
    assert store.delete_session("root")
    path = store.base_path / "child.json"
    before = path.read_bytes()
    store = _replace_machine(rt)
    result = _put(rt, body)
    assert result.status_code == 200, result.text
    assert path.read_bytes() == before
    assert set(store.session_index) == {"root", "child", "grand"}
    assert store.delete_session("root")
    child = store.read_session("child").session
    child.metadata["title"] = "edited independently"
    assert store.save_session(child)
    assert _put(rt, body, replace=True).status_code == 409


def test_child_only_revision_change_is_not_an_implicit_merge(link_runtime: Any) -> None:
    rt = link_runtime
    body = _seed(rt)
    store = _replace_machine(rt)
    assert _put(rt, body).status_code == 200
    child = Session(id="child", metadata={"parentID": "root"})
    body["children"].append(child.to_dict())
    _checksum(body)
    assert _put(rt, body).status_code == 409
    assert "child" not in store.session_index
    assert _put(rt, body, replace=True).json()["status"] == "imported"
    assert "child" in store.session_index


def test_incomplete_batches_use_durable_previews_and_never_revive_pending_tools(
    link_runtime: Any,
) -> None:
    rt = link_runtime
    session = Session(id="root")
    calls = [
        {"id": name, "type": "function", "function": {"name": name, "arguments": "{}"}}
        for name in ("one", "two", "preview", "pending")
    ]
    session.add_message(
        Message("assistant", "", _DIALOG, metadata={"tool_calls": calls})
    )
    for name in ("two", "one"):
        session.add_message(
            Message(
                "tool",
                name,
                MessageCategory.SYSTEM_OUTPUT,
                metadata={"tool_call_id": name},
            )
        )
    session.add_message(Message("user", "next", _DIALOG))
    session.tool_result_records = [
        {
            "call_id": "preview",
            "status": "completed",
            "output_preview": "preserved result",
        },
        {"call_id": "pending", "status": "running"},
    ]
    assert rt.store.save_session(session)
    source = _export(rt)
    store = _replace_machine(rt)
    assert _put(rt, source).status_code == 200
    saved = store.read_session("root").session
    assert [m.content for m in saved.messages[1:4]] == [
        "two",
        "one",
        "preserved result",
    ]
    assert saved.messages[4].metadata["status"] == "interrupted"
    assert saved.messages[5].content == "next"
    assert saved.tool_result_records[1]["status"] == "interrupted"


def test_full_history_survives_past_normal_conversation_boundary(
    link_runtime: Any,
) -> None:
    rt = link_runtime
    session = Session(id="root")
    for index in range(5_005):
        session.add_message(Message("user", f"entry {index}", _DIALOG, tokens=2))
    assert rt.store.save_session(session)
    body = _export(rt)
    assert body["revision"]["message_count"] == 5_005
    store = _replace_machine(rt)
    assert _put(rt, body).status_code == 200
    restored = store.read_session("root").session
    assert [m.id for m in restored.messages[:-1]] == [m.id for m in session.messages]
    assert restored.messages[-1].metadata["source"] == "session_restore"
    assert _put(rt, body).json()["status"] == "unchanged"


def test_transfer_rejects_a_store_outside_its_workspace(link_runtime: Any) -> None:
    rt = link_runtime
    body = _seed(rt)
    alien = SessionManager(str(rt.project / "foreign"), auto_save_interval=0)
    rt.core.conversation_manager.session_manager = alien
    rt.core.conversation_manager.agent_session_managers = {"default": alien}
    assert rt.client.get(_EXPORT, headers=rt.link).status_code == 403
    assert _put(rt, body).status_code == 403
    assert not alien.session_index
