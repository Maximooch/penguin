"""Real auth middleware, SQLite, transcript store and RunMode with an offline Engine."""

from __future__ import annotations

import asyncio
import json
import logging
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from penguin.cli.events import EventBus
from penguin.core_runtime.process_lifecycle import get_session_request_gate
from penguin.core_runtime.runmode_events import handle_run_mode_event
from penguin.core_runtime.runmode_facade import RunModeCoreFacade
from penguin.core_runtime.stream_events import emit_ui_event
from penguin.project.manager import ProjectManager
from penguin.security.approval_owner import approval_owner, approval_owner_scope
from penguin.system.execution_context import get_current_execution_context
from penguin.system.runtime_event_ledger import RuntimeEventLedger
from penguin.system.session_manager import SessionManager
from penguin.system.state import Session
from penguin.tools.providers.mcp_service import web_mcp_owner
from penguin.web import sse_events
from penguin.web.middleware.auth import AuthConfig, AuthenticationMiddleware
from penguin.web.routes import get_core, router
from penguin.web.schemas.task_execution import TaskRequest
from penguin.web.services.task_execution import queue_task
from tests.api.loopback import loopback, open_socket

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

_ROUTE = "/api/v1/tasks/stream"
_TASKS = "/api/v1/tasks"
_KEY = {"X-API-Key": "operator-a"}
_OTHER = {"X-API-Key": "operator-b"}
_INPUT = {"name": "Release", "conversation_id": "selected"}
_ASK = {"status": "waiting_input", "question": "Private format?", "iterations": 2}
_DONE = {
    "status": "pending_review",
    "assistant_response": "Ready.",
    "finish_status": "done",
    "iterations": 3,
}


class _Engine:
    default_agent_id = "default"

    def __init__(self, owner: _Core) -> None:
        self.owner = owner
        self.settings = SimpleNamespace(streaming_default=False)
        self._pending_scoped_conversation_managers: dict[tuple[str, str], Any] = {}
        self.calls = []
        self.mcp_owners: list[str | None] = []
        self.results = []
        self.entered = Event()
        self.exited = Event()

    def get_conversation_manager(self, actor: str) -> Any:
        current = SimpleNamespace(session=Session(id="scratch"))

        def load(key: str, *, require_existing_session: bool) -> bool:
            assert require_existing_session
            current.session = self.owner.store.read_session(key, refresh=True).session
            return current.session is not None

        current.load = load
        return SimpleNamespace(conversation=current)

    def prime_scoped_conversation_manager(self, actor: str, view: Any) -> None:
        scope = get_current_execution_context()
        self._pending_scoped_conversation_managers[scope.request_id, actor] = view

    async def run_task(self, *, agent_id: str, **arguments: Any) -> dict[str, Any]:
        scope = get_current_execution_context()
        view = self._pending_scoped_conversation_managers.pop(
            (scope.request_id, agent_id)
        )
        assert view.conversation.session.id == scope.session_id == "selected"
        assert get_session_request_gate(self.owner, "selected").locked()
        assert scope.agent_id == agent_id == "default"
        assert scope.agent_mode == "build" and scope.require_existing_session
        assert scope.allowed_roots == (str(self.owner.root),)
        self.calls.append((scope, approval_owner(), arguments))
        self.mcp_owners.append(web_mcp_owner())
        self.entered.set()
        try:
            result = self.results.pop(0)
            if result is None:
                await asyncio.Event().wait()
            if isinstance(result, Exception):
                raise result
            return result
        finally:
            self.exited.set()


class _Core(RunModeCoreFacade):
    def __init__(self, root: Path) -> None:
        self.root = root
        self.runtime_config = SimpleNamespace(project_root=root)
        self.project_manager = ProjectManager(root)
        self.project = self.project_manager.create_project("Test", "Release")
        self.task = self.project_manager.create_task(
            "Release", "Package", self.project.id
        )
        self.store = SessionManager(str(root / "sessions"), auto_save_interval=0)
        self.ambient = self.store.create_session()
        self.conversation_manager = SimpleNamespace(
            session_manager=self.store,
            conversation=SimpleNamespace(session=self.ambient, add_message=Mock()),
            save=Mock(),
        )
        self.saved = Session(
            id="selected",
            metadata={
                "agent_id": "default",
                "agent_mode": "build",
                "directory": str(root),
            },
        )
        assert self.store.save_session(self.saved)
        self.engine = _Engine(self)
        self._interrupted = False
        self.event_bus = EventBus()
        self._handle_stream_chunk = AsyncMock()

    async def emit_ui_event(self, event_type: str, data: Any) -> None:
        await emit_ui_event(self, event_type, data, logger=logging.getLogger(__name__))

    def _prepare_runmode_stream_callback(self, callback: Any) -> Any:
        return callback

    async def _handle_run_mode_event(self, event: dict[str, Any]) -> None:
        await handle_run_mode_event(self, event, logger=logging.getLogger(__name__))

    def finalize_streaming_message(self) -> None:
        return None


@pytest.fixture
def application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[_Core, FastAPI]]:
    for name in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("PENGUIN_AUTH_ENABLED", "true")
    monkeypatch.setenv("PENGUIN_API_KEYS", "operator-a,operator-b")
    monkeypatch.setenv("PENGUIN_SESSION_SECRET", "test-credential-identity")
    monkeypatch.setenv("LINK_API_KEY", "link-service-only")
    core = _Core(tmp_path)
    app = FastAPI()
    app.add_middleware(AuthenticationMiddleware, config=AuthConfig())
    app.include_router(router)
    app.dependency_overrides[get_core] = lambda: core
    yield core, app
    assert core.store.current_session is core.ambient
    assert core.conversation_manager.conversation.session is core.ambient
    core.conversation_manager.conversation.add_message.assert_not_called()
    core.conversation_manager.save.assert_not_called()
    assert not core.engine._pending_scoped_conversation_managers
    assert not get_session_request_gate(core, "selected").locked()
    assert not getattr(core, "_runmode_active", False)
    assert not getattr(core, "_temp_ws_callback", None)
    core.store.close()


@pytest.fixture
def server(application: tuple[_Core, FastAPI]) -> Iterator[tuple[_Core, TestClient]]:
    core, app = application
    with TestClient(app) as client:
        yield core, client


def _frames(socket: Any) -> tuple[list[dict[str, Any]], int]:
    frames = []
    for _ in range(30):
        try:
            frames.append(socket.receive_json())
        except WebSocketDisconnect as exc:
            return frames, exc.code
    raise AssertionError("Expected one bounded RunMode exchange")


@pytest.mark.parametrize("socket_launch", [True, False])
def test_authorized_wait_to_resume_matches_http_and_socket(
    server: tuple[_Core, TestClient],
    socket_launch: bool,
) -> None:
    core, client = server
    core.engine.results.extend([_ASK, _DONE])
    task_path = f"{_TASKS}/{core.task.id}"
    if socket_launch:
        with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as ws:
            ws.send_json(
                {
                    **_INPUT,
                    "context": {"task_id": core.task.id, "project_id": core.project.id},
                }
            )
            frames, code = _frames(ws)
        assert code == 1000
        assert frames[-1]["event"] == "result"
        assert "Private format?" not in json.dumps(frames[:-1])
        assert any(frame["event"] == "clarification_needed" for frame in frames)
        pending = frames[-1]["data"]
        question_id = pending["question_id"]
    else:
        response = client.post(
            task_path + "/execute", headers=_KEY, json={"session_id": "selected"}
        )
        assert response.status_code == 200
        pending = response.json()["result"]
        question_id = response.json()["task"]["clarification_requests"][0][
            "question_id"
        ]
    assert pending["status"] == "waiting_input"
    assert pending["completion_type"] == "clarification_needed"
    assert pending["message"] == "Private format?"
    [(_, caller, _)] = core.engine.calls
    assert caller and "operator-a" not in caller
    reply = {
        "answer": "private-answer",
        "session_id": "selected",
        "question_id": question_id,
    }
    resume = task_path + "/clarification/resume"
    assert client.post(resume, headers=_OTHER, json=reply).status_code == 409
    assert len(core.engine.calls) == 1
    accepted = client.post(resume, headers=_KEY, json=reply)
    assert accepted.status_code == 200
    assert accepted.json()["result"]["status"] == "pending_review"
    assert accepted.json()["result"]["run_id"] == pending["run_id"]
    assert "private-answer" not in accepted.text
    assert len(core.engine.calls) == 2
    assert core.engine.calls[1][1] == caller
    assert core.engine.mcp_owners == [caller, caller]
    assert web_mcp_owner() is None
    assert (
        core.engine.calls[1][2]["task_context"]["clarification_answer"]
        == "private-answer"
    )


@pytest.mark.parametrize("path", ["/execute", "/execute-sync"])
def test_http_checks_authority_and_exact_session_before_launch(
    server: tuple[_Core, TestClient],
    path: str,
) -> None:
    core, client = server
    request = {**_INPUT, "description": "Say hello"}
    for update, code in [
        ({"session_id": "different"}, 422),
        ({"conversation_id": "missing"}, 404),
        ({"directory": str(core.root.parent)}, 422),
        ({"context": {"agent_mode": "build"}}, 422),
    ]:
        refused = client.post(_TASKS + path, headers=_KEY, json={**request, **update})
        assert refused.status_code == code, refused.text
    assert client.post(_TASKS + path, json=request).status_code == 401
    service = client.post(
        _TASKS + path, headers={"X-API-Key": "link-service-only"}, json=request
    )
    assert service.status_code == 403
    assert not core.engine.calls
    core.engine.results.append(_DONE)
    result = client.post(_TASKS + path, headers=_KEY, json=request)
    assert result.status_code == 200, result.text
    if path == "/execute":
        assert result.json() == {"status": "accepted"}
    else:
        assert result.json()["status"] == "pending_review"
        assert result.json()["response"] == "Ready."
    [(_, owner, _)] = core.engine.calls
    assert owner
    assert core.engine.mcp_owners == [owner]


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "link-service-only"}])
def test_socket_rejects_unverified_or_service_authority(
    server: tuple[_Core, TestClient], headers: dict[str, str]
) -> None:
    core, client = server
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect(_ROUTE, headers=headers.copy()),
    ):
        pytest.fail("WebSocket must reject before accepting")
    assert closed.value.code == 1008
    assert not core.engine.calls


@pytest.mark.parametrize(
    "change",
    [
        {"conversation_id": "missing"},
        {"session_id": "other"},
        {"conversation_id": "../secret"},
        {"name": " "},
        {"agent_id": "other"},
        {"time_limit": True},
        {"context": {"task_id": "missing"}},
        {"context": {"task_id": "task", "approval_policy": {"allow": "all"}}},
    ],
)
def test_invalid_socket_does_not_create_or_run(
    server: tuple[_Core, TestClient], change: dict[str, Any]
) -> None:
    core, client = server
    with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as ws:
        ws.send_json({**_INPUT, **change})
        frames, code = _frames(ws)
    assert code == 1008 and frames[-1]["event"] == "error"
    assert not core.engine.calls
    assert "missing" not in core.store.sessions
    assert not core.project_manager.runs.list()


@pytest.mark.parametrize("second_launch", [True, False])
def test_disconnect_or_second_request_drains_running_turn(
    server: tuple[_Core, TestClient],
    second_launch: bool,
) -> None:
    core, client = server
    core.engine.results.append(None)
    with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as ws:
        ws.send_json(_INPUT)
        assert core.engine.entered.wait(4)
        if second_launch:
            ws.send_json({**_INPUT, "name": "Replacement"})
            _, code = _frames(ws)
            assert code == 1008
        else:
            ws.close()
            assert core.engine.exited.wait(4)
    assert core.engine.exited.wait(4)
    assert len(core.engine.calls) == 1
    assert core.project_manager.runs.list()[0].status == "cancelled"


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("private-server-detail"),
        {"status": "provider_error", "assistant_response": "private-server-detail"},
    ],
)
def test_engine_failure_is_bounded_and_does_not_expose_the_exception(
    server: tuple[_Core, TestClient],
    failure: Any,
) -> None:
    core, client = server
    core.engine.results.append(failure)
    with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as ws:
        ws.send_json(_INPUT)
        frames, code = _frames(ws)
    assert code == 1000 and frames[-1]["event"] == "error"
    assert "private-server-detail" not in json.dumps(frames)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plan", None])
async def test_delayed_background_admission_rechecks_scope(
    server: tuple[_Core, TestClient],
    mode: str | None,
) -> None:
    core, _ = server
    jobs = BackgroundTasks()
    with approval_owner_scope("operator"):
        await queue_task(core, TaskRequest(**_INPUT), jobs)
    core.saved.metadata["agent_mode"] = mode
    assert core.store.save_session(core.saved)
    await jobs()
    assert not core.engine.calls
    assert not core.project_manager.runs.list()


@pytest.mark.parametrize("continuous", [True, False])
def test_duplicate_task_names_require_an_explicit_identity(
    server: tuple[_Core, TestClient],
    continuous: bool,
) -> None:
    core, client = server
    manager = core.project_manager
    other = manager.create_project("Other", "private")
    second = manager.create_task("Release", "Unrelated", other.id)
    with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as ws:
        ws.send_json({**_INPUT, "continuous": continuous})
        frames, code = _frames(ws)
    assert code == 1008 and frames[-1]["data"]["status_code"] == 409
    assert not core.engine.calls
    for selection in (
        {"task_id": core.task.id, "project_id": other.id},
        {"task_id": second.id, "project_id": core.project.id},
    ):
        with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as ws:
            ws.send_json({**_INPUT, "context": selection})
            frames, code = _frames(ws)
        assert code == 1008 and frames[-1]["data"]["status_code"] == 409
    assert not core.engine.calls
    core.engine.results.append(_DONE)
    with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as ws:
        ws.send_json({**_INPUT, "context": {"task_id": second.id}})
        frames, code = _frames(ws)
    assert code == 1000 and frames[-1]["data"]["task_id"] == second.id
    assert "Unrelated" in core.engine.calls[0][2]["task_prompt"]


@pytest.mark.parametrize("with_description", [False, True])
def test_continuous_claim_and_subsequent_dag_stay_in_selected_project(
    server: tuple[_Core, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    with_description: bool,
) -> None:
    core, client = server
    manager = core.project_manager
    other = manager.create_project("Other", "Separate queue")
    manager.create_task("Next", "Next package", core.project.id)
    original = core.start_run_mode

    async def after_admission(**kwargs: Any) -> Any:
        manager.create_task("Release", "Unrelated", other.id)
        return await original(**kwargs)

    monkeypatch.setattr(core, "start_run_mode", after_admission)
    title_lookup = Mock(side_effect=AssertionError("No name re-resolution"))
    monkeypatch.setattr(manager, "get_task_by_title", title_lookup)
    core.engine.results.extend([_DONE, _DONE])
    payload = {**_INPUT, "continuous": True}
    if with_description:
        payload["description"] = "Package"
    result = client.post(_TASKS + "/execute-sync", headers=_KEY, json=payload)
    assert result.status_code == 200
    assert result.json()["status"] == "idle"
    assert result.json()["submitted_for_review"] == 2
    assert [args["task_name"] for _, _, args in core.engine.calls] == [
        "Release",
        "Next",
    ]
    title_lookup.assert_not_called()
    assert [t.title for t in manager.get_ready_tasks(other.id)] == ["Release"]
    assert not manager.get_ready_tasks(core.project.id)


def test_continuous_prompt_does_not_acquire_a_late_same_name_task(
    server: tuple[_Core, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, client = server
    manager = core.project_manager
    original = core.start_run_mode

    async def after_admission(**kwargs: Any) -> Any:
        manager.create_task("Ad hoc", "Wrong work", core.project.id)
        return await original(**kwargs)

    monkeypatch.setattr(core, "start_run_mode", after_admission)
    core.engine.results.append(_DONE)
    result = client.post(
        _TASKS + "/execute-sync",
        headers=_KEY,
        json={
            **_INPUT,
            "name": "Ad hoc",
            "description": "Requested",
            "continuous": True,
        },
    )
    assert result.status_code == 200
    [(_, _, args)] = core.engine.calls
    assert "Requested" in args["task_prompt"]
    assert args["task_context"]["id"] == "user_specified"
    assert len(manager.get_ready_tasks(core.project.id)) == 2
    assert not manager.runs.list()


@pytest.mark.parametrize("at_claim", [True, False])
def test_edit_after_admission_cannot_change_the_admitted_work(
    server: tuple[_Core, TestClient],
    monkeypatch: pytest.MonkeyPatch,
    at_claim: bool,
) -> None:
    core, client = server
    manager = core.project_manager

    def edit() -> None:
        task = manager.get_task(core.task.id)
        task.updated_at = "2030-01-01T00:00:00"
        task.description = "Unapproved instructions"
        assert manager.storage.update_task(task)

    if at_claim:
        original_claim = manager.claim_task

        def claim(*args: Any, **kwargs: Any) -> Any:
            edit()
            return original_claim(*args, **kwargs)

        monkeypatch.setattr(manager, "claim_task", claim)
    else:
        original = core.start_run_mode

        async def after_admission(**kwargs: Any) -> Any:
            edit()
            return await original(**kwargs)

        monkeypatch.setattr(core, "start_run_mode", after_admission)

    with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as ws:
        ws.send_json({**_INPUT, "continuous": at_claim})
        frames, code = _frames(ws)
    assert code == 1000 and frames[-1]["data"]["status"] == "blocked"
    assert not manager.runs.list()
    assert not core.engine.calls


@pytest.mark.asyncio
async def test_revoked_saved_mode_during_another_turn_never_becomes_a_caller_grant(
    server: tuple[_Core, TestClient],
) -> None:
    from fastapi import HTTPException

    from penguin.web.services.task_execution import execute_task_sync

    core, _ = server
    gate = get_session_request_gate(core, "selected")
    async with gate:
        waiting = asyncio.create_task(execute_task_sync(core, TaskRequest(**_INPUT)))
        async with asyncio.timeout(5):
            while not gate.claiming:
                if waiting.done():
                    waiting.result()
                await asyncio.sleep(0)
        core.saved.metadata.pop("agent_mode")
        assert core.store.save_session(core.saved)
    with pytest.raises(HTTPException) as denied:
        await asyncio.wait_for(waiting, 5)
    assert denied.value.status_code == 409
    assert not core.engine.calls


async def _next_sse(lines: AsyncIterator[str]) -> dict[str, Any]:
    async with asyncio.timeout(5):
        async for line in lines:
            if line.startswith("data: "):
                return json.loads(line[6:])
    raise AssertionError("Expected an SSE data frame")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "websocket", "ticket"])
async def test_live_authenticated_clarification_exchange(
    application: tuple[_Core, FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    """Run an offline Engine behind real loopback HTTP, WebSocket and SSE clients."""
    core, app = application
    monkeypatch.setattr(sse_events, "_core_instance", None)
    core._runtime_event_ledger_v1 = RuntimeEventLedger(core.root / "events.sqlite3")
    sse_events.set_core_instance(core)
    app.include_router(sse_events.router)
    core.engine.results.extend([_ASK, _DONE])
    base = f"{_TASKS}/{core.task.id}"
    events_path = "/api/v1/events/sse?session_id=selected"

    async with (
        loopback(app) as address,
        httpx.AsyncClient(
            base_url=f"http://{address}", timeout=8, trust_env=False
        ) as http,
    ):
        assert (await http.get(base)).status_code == 401
        async with http.stream("GET", events_path, headers=_OTHER) as events:
            assert events.status_code == 200
            lines = events.aiter_lines()
            assert (await _next_sse(lines))["type"] == "server.connected"
            if transport == "http":
                reply = await http.post(
                    base + "/execute", headers=_KEY, json={"session_id": "selected"}
                )
                assert reply.status_code == 200
                pending = reply.json()["result"]
            else:
                headers = _KEY
                offers = None
                if transport == "ticket":
                    response = await http.post(
                        "/api/v1/auth/ws-ticket", headers=_KEY, json={"path": _ROUTE}
                    )
                    assert response.status_code == 200
                    ticket = response.json()
                    headers = {"Origin": f"http://{address}"}
                    offers = [ticket["protocol"], "penguin.ticket." + ticket["ticket"]]
                async with (
                    open_socket(address, _ROUTE, headers, subprotocols=offers) as ws,
                    asyncio.timeout(8),
                ):
                    if offers:
                        assert ws.subprotocol == "penguin.ws.v1"
                    await ws.send(json.dumps(_INPUT))
                    frames = [json.loads(message) async for message in ws]
                assert frames[-1]["event"] == "result"
                pending = frames[-1]["data"]
            assert pending["status"] == "waiting_input"
            assert pending["message"] == _ASK["question"]
            current = await http.get(base, headers=_KEY)
            assert current.status_code == 200
            [question] = current.json()["clarification_requests"]
            assert question["status"] == "open"
            assert question["question"] == _ASK["question"]
            assert current.json()["status"] == "active"
            assert current.json()["phase"] == core.task.phase.value
            observer = await http.get(base, headers=_OTHER)
            assert observer.status_code == 200
            assert "Private format?" not in observer.text
            needed = await _next_sse(lines)

            payload = {
                "answer": "Private response",
                "session_id": "selected",
                "question_id": question["question_id"],
            }
            resume = base + "/clarification/resume"
            denied = await http.post(resume, headers=_OTHER, json=payload)
            assert denied.status_code == 409
            assert "Private format?" not in denied.text
            accepted = await http.post(resume, headers=_KEY, json=payload)
            assert accepted.status_code == 200
            assert accepted.json()["result"]["status"] == "pending_review"
            assert accepted.json()["result"]["run_id"] == pending["run_id"]
            assert core.engine.mcp_owners == [core.engine.calls[0][1]] * 2
            assert all(core.engine.mcp_owners)
            [answered] = accepted.json()["task"]["clarification_requests"]
            assert answered["status"] == "answered"
            assert "Private response" not in accepted.text
            resolved = await _next_sse(lines)
            for event, expected in [
                (needed, "clarification_needed"),
                (resolved, "clarification_answered"),
            ]:
                assert event["type"] == "session.status"
                properties = event["properties"]
                assert properties["sessionID"] == "selected"
                assert properties["status"]["type"] == expected
                assert properties["info"]["task_id"] == core.task.id
                assert properties["info"]["question_id"] == question["question_id"]
                assert properties["info"]["run_id"] == pending["run_id"]
                assert "Private" not in json.dumps(event)
        for status in ("running", "RUNNING", "active", "ACTIVE"):
            listing = await http.get(_TASKS, headers=_OTHER, params={"status": status})
            assert listing.status_code == 200
            assert "Private" not in listing.text
            assert len(listing.json()["tasks"]) == int(status.lower() == "active")
        invalid = await http.get(_TASKS, headers=_KEY, params={"status": "bogus"})
        assert invalid.status_code == 400
        await sse_events.flush_runtime_event_ledger(core)
    assert len(core.engine.calls) == 2
    assert (
        core.engine.calls[-1][2]["task_context"]["clarification_answer"]
        == "Private response"
    )


@pytest.mark.parametrize("invalid", [b"raw bytes", "x" * (128 * 1024 + 1), "{"])
def test_invalid_frames_are_closed_before_admission(
    server: tuple[_Core, TestClient],
    invalid: str | bytes,
) -> None:
    core, client = server
    with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as ws:
        if isinstance(invalid, bytes):
            ws.send_bytes(invalid)
        else:
            ws.send_text(invalid)
        _, code = _frames(ws)
    assert code == 1008 and not core.engine.calls


def test_busy_socket_cannot_hijack_another_stream(
    server: tuple[_Core, TestClient],
) -> None:
    core, client = server
    core.engine.results.append(None)
    with client.websocket_connect(_ROUTE, headers=_KEY.copy()) as owner:
        owner.send_json(_INPUT)
        assert core.engine.entered.wait(4)
        callback = core._temp_ws_callback
        with client.websocket_connect(_ROUTE, headers=_OTHER.copy()) as other:
            other.send_json(_INPUT)
            frames, code = _frames(other)
        assert code == 1008 and frames[-1]["data"]["status_code"] == 409
        assert core._temp_ws_callback is callback and not core.engine.exited.is_set()
        owner.close()
        assert core.engine.exited.wait(4)
    assert len(core.engine.calls) == 1
