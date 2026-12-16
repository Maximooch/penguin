"""Opt-in OpenAI Responses WebSocket transport with mid-turn steering.

Call :func:`exchange` instead of the HTTP Responses transport for an opted-in
session.  While it is running, another task may call :func:`steer` with the same
application session ID.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Deque


Callback = Callable[[str, str], Awaitable[None]]


class OpenAISocketError(RuntimeError):
    """A terminal WebSocket or steering error.

    ``event`` retains the complete server event when one caused the error.
    ``steering_input`` is populated for ``response.steer.failed`` so rejected
    user input is never hidden from the caller. ``uncertain_steering`` lists
    submissions whose ownership could not be established after a disconnect.
    """

    def __init__(
        self,
        message: str,
        *,
        event: Any = None,
        steering_input: Any = None,
        uncertain_steering: tuple[Any, ...] = (),
    ) -> None:
        super().__init__(message)
        self.event = event
        self.steering_input = steering_input
        self.uncertain_steering = uncertain_steering


@dataclass
class _Submission:
    input: Any
    previous_response_id: str
    steer_id: str | None = None
    accepted: bool = False


@dataclass
class _Session:
    session_id: str
    client: Any
    manager: Any
    connection: Any
    queue: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)
    submissions: list[_Submission] = field(default_factory=list)
    active_response_id: str | None = None
    response_ready: asyncio.Event = field(default_factory=asyncio.Event)
    exchange_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sender: asyncio.Task[None] | None = None
    steerable: bool = False
    accepting: bool = True
    waiting_for_required_input: bool = False
    pending_parent_id: str | None = None
    closed: bool = False


_sessions: dict[str, _Session] = {}
_pending: dict[str, Deque[Any]] = defaultdict(deque)


def _event_value(event: Any, name: str, default: Any = None) -> Any:
    if isinstance(event, dict):
        return event.get(name, default)
    return getattr(event, name, default)


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump(mode="json")
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    raise TypeError(f"Expected a response object or dict, got {type(value).__name__}")


def _event_description(event: Any) -> str:
    to_json = getattr(event, "to_json", None)
    if callable(to_json):
        return to_json()
    return repr(event)


def _sanitize_request(body: dict[str, Any]) -> dict[str, Any]:
    request = dict(body)
    for field_name in ("type", "stream", "background", "background_options"):
        request.pop(field_name, None)
    return request


def _queued_or_in_flight(session: _Session) -> bool:
    return not session.queue.empty() or bool(session.submissions)


def _uncertain_inputs(session: _Session) -> tuple[Any, ...]:
    return tuple(submission.input for submission in session.submissions)


def steer_active(key: str, text: str) -> bool:
    """Leave delivery to Penguin's mailbox unless this exact lane is active."""
    session = _sessions.get(key)
    if not (
        session
        and session.steerable
        and session.accepting
        and session.active_response_id
        and isinstance(text, str)
        and text.strip()
    ):
        return False
    session.queue.put_nowait(text)
    return True


async def steer(session_id: str, input: Any) -> None:
    """Queue user input to steer the active response for ``session_id``.

    Calls made just before :func:`exchange` registers, or just after an exchange
    finishes, are retained for the next exchange. Input may be a string or the
    non-empty user-message array accepted by ``response.steer``.
    """

    if not session_id:
        raise ValueError("session_id must be non-empty")
    if input is None or input == "" or input == []:
        raise ValueError("steering input must be non-empty")

    session = _sessions.get(session_id)
    if session is None or not session.accepting or session.closed:
        _pending[session_id].append(input)
        return
    session.queue.put_nowait(input)


# More explicit name for UI/event-bus wiring.
queue_steering = steer


async def _steering_sender(session: _Session) -> None:
    while True:
        item = await session.queue.get()
        submission: _Submission | None = None
        try:
            while session.active_response_id is None:
                session.response_ready.clear()
                if session.active_response_id is None:
                    await session.response_ready.wait()
            submission = _Submission(item, session.active_response_id)
            # Register before sending: a fake/local server can acknowledge during
            # the await, and real sockets may deliver the acknowledgement promptly.
            session.submissions.append(submission)
            await session.connection.response.steer(
                previous_response_id=submission.previous_response_id,
                input=item,
            )
        except BaseException:
            if submission is None:
                session.queue.put_nowait(item)
            raise
        finally:
            session.queue.task_done()


def _match_submission(session: _Session, event: Any) -> _Submission | None:
    steer_event = _event_value(event, "steer", {}) or {}
    steer_id = _event_value(steer_event, "id")
    previous_response_id = _event_value(steer_event, "previous_response_id")
    steering_input = _event_value(steer_event, "input", object())

    if steer_id:
        for submission in session.submissions:
            if submission.steer_id == steer_id:
                return submission
    for submission in session.submissions:
        if submission.previous_response_id != previous_response_id:
            continue
        if steering_input is not None and steering_input != submission.input:
            # Accepted events omit input; failed events include it.
            if _event_value(steer_event, "input", None) is not None:
                continue
        if submission.steer_id is None:
            return submission
    return None


def _commit_previous_response(session: _Session, previous_id: str) -> None:
    session.submissions[:] = [
        submission
        for submission in session.submissions
        if submission.previous_response_id != previous_id
    ]


async def _next_event(session: _Session, iterator: Any) -> Any:
    """Read an event without hiding a failed steering sender task."""

    event_task = asyncio.create_task(anext(iterator))
    assert session.sender is not None
    try:
        done, _ = await asyncio.wait(
            {event_task, session.sender}, return_when=asyncio.FIRST_COMPLETED
        )
    except asyncio.CancelledError:
        event_task.cancel()
        await asyncio.gather(event_task, return_exceptions=True)
        raise
    if session.sender in done:
        event_task.cancel()
        try:
            await event_task
        except (asyncio.CancelledError, StopAsyncIteration):
            pass
        error = session.sender.exception()
        if error is None:
            raise OpenAISocketError("Steering sender stopped unexpectedly")
        raise OpenAISocketError(
            f"Failed to send steering input: {error}",
            uncertain_steering=_uncertain_inputs(session),
        ) from error
    return event_task.result()


async def _open_session(client: Any, session_id: str) -> _Session:
    responses = getattr(client, "responses", None)
    connect = getattr(responses, "connect", None)
    if not callable(connect):
        raise RuntimeError(
            "Native Responses WebSocket transport requires an OpenAI SDK with "
            "client.responses.connect()"
        )

    manager = connect()
    connection = await manager.__aenter__()
    session = _Session(
        session_id=session_id,
        client=client,
        manager=manager,
        connection=connection,
    )
    for item in _pending.pop(session_id, ()):
        session.queue.put_nowait(item)
    session.sender = asyncio.create_task(
        _steering_sender(session),
        name=f"openai-steering:{session_id}",
    )
    _sessions[session_id] = session
    return session


async def _close_session(session: _Session, *, retain_unsent: bool) -> None:
    if session.closed:
        return
    session.accepting = False
    session.closed = True
    if _sessions.get(session.session_id) is session:
        del _sessions[session.session_id]

    if retain_unsent:
        pending = _pending[session.session_id] if not session.queue.empty() else deque()
        while not session.queue.empty():
            try:
                pending.append(session.queue.get_nowait())
                session.queue.task_done()
            except asyncio.QueueEmpty:
                break

    if session.sender is not None:
        session.sender.cancel()
        try:
            await session.sender
        except (asyncio.CancelledError, Exception):
            # _next_event surfaces failed sends; still release the socket.
            pass

    await session.manager.__aexit__(None, None, None)


async def close_session(session_id: str) -> None:
    """Close a retained socket session, such as an abandoned tool-wait state."""

    session = _sessions.get(session_id)
    if session is not None:
        await _close_session(session, retain_unsent=True)


async def exchange(
    client: Any,
    body: dict[str, Any],
    callback: Callback | None,
    session_id: str,
    *,
    record_parent: Callable[[dict[str, Any]], Any] | None = None,
    replay: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Exchange one Responses request over OpenAI's native WebSocket transport.

    Returns the complete terminal response as a JSON dictionary, retaining all
    message, reasoning, usage, and tool-call output items. Text deltas are also
    passed to ``callback(delta, "assistant")`` when supplied.

    Steering continuations are consumed through their authoritative successor
    response; ``response.steer.accepted`` alone is not treated as completion. If
    accepted steering is waiting on client-owned tool output or approval, the
    tool-bearing completed response is returned and the socket is retained. Call
    ``exchange`` again with the same ``session_id`` and a normal tool-result
    ``response.create`` body; queued steering remains server-owned and is not
    resent.
    """

    if not session_id:
        raise ValueError("session_id must be non-empty")
    if not isinstance(body, dict):
        raise TypeError("body must be a dict")

    session = _sessions.get(session_id)
    if session is None:
        session = await _open_session(client, session_id)
    elif session.client is not client:
        raise RuntimeError(
            f"OpenAI socket session {session_id!r} is already bound to another client"
        )

    if session.exchange_lock.locked():
        raise RuntimeError(
            f"OpenAI socket session {session_id!r} already has an exchange"
        )

    keep_open = False
    last_completed: Any = None

    async with session.exchange_lock:
        session.accepting = True
        session.waiting_for_required_input = False
        try:
            request = _sanitize_request(body)
            session.steerable = (
                not request.get("context_management")
                and not request.get("conversation")
                and str(body.get("model", "")).split("/")[-1].startswith("gpt-6")
            )
            if session.pending_parent_id:
                request["previous_response_id"] = session.pending_parent_id
                items = request["input"]
                parent = next(
                    (
                        i
                        for i in reversed(range(len(items)))
                        if items[i].get("type") == "function_call"
                    ),
                    None,
                )
                if parent is None:
                    raise OpenAISocketError("Missing pending tool call")
                request["input"] = items[parent + 1 :]
            await session.connection.response.create(**request)
            iterator = session.connection.__aiter__()

            while True:
                try:
                    event = await _next_event(session, iterator)
                except StopAsyncIteration:
                    break
                event_type = _event_value(event, "type")

                if event_type == "response.created":
                    response = _event_value(event, "response")
                    response_id = _event_value(response, "id")
                    if not response_id:
                        raise OpenAISocketError(
                            "response.created did not include a response ID",
                            event=event,
                        )
                    previous_id = session.active_response_id
                    parent_id = previous_id or session.pending_parent_id
                    if parent_id and parent_id != response_id:
                        # Only the successor confirms delivery. For pending tool
                        # results the server inserts steering BEFORE the delta.
                        updates = []
                        for sub in session.submissions:
                            if sub.previous_response_id == parent_id and sub.accepted:
                                if isinstance(sub.input, str):
                                    updates.append(
                                        {"role": "user", "content": sub.input}
                                    )
                                else:
                                    updates.extend(sub.input)
                        if last_completed is not None:
                            prior = _json_dict(last_completed)
                            if record_parent:
                                record_parent(prior)
                            if replay is not None:
                                replay.extend(prior.get("output") or [])
                            last_completed = None
                        if replay is not None:
                            index = len(replay) - (
                                len(request["input"])
                                if session.pending_parent_id
                                else 0
                            )
                            replay[index:index] = updates
                        _commit_previous_response(session, parent_id)
                        session.pending_parent_id = None
                    session.active_response_id = response_id
                    session.response_ready.set()
                    continue

                if event_type == "response.output_text.delta":
                    delta = _event_value(event, "delta", "")
                    if callback is not None and delta:
                        await callback(delta, "assistant")
                    continue

                if event_type == "response.steer.accepted":
                    submission = _match_submission(session, event)
                    if submission is not None:
                        steer_event = _event_value(event, "steer", {}) or {}
                        submission.steer_id = _event_value(steer_event, "id")
                        submission.accepted = True
                    continue

                if event_type == "response.steer.failed":
                    submission = _match_submission(session, event)
                    steer_event = _event_value(event, "steer", {}) or {}
                    failed_input = _event_value(
                        steer_event,
                        "input",
                        submission.input if submission is not None else None,
                    )
                    if submission is not None:
                        session.submissions.remove(submission)
                    raise OpenAISocketError(
                        _event_description(event),
                        event=event,
                        steering_input=failed_input,
                        uncertain_steering=_uncertain_inputs(session),
                    )

                if event_type in {"response.failed", "error"}:
                    raise OpenAISocketError(
                        _event_description(event),
                        event=event,
                        uncertain_steering=_uncertain_inputs(session),
                    )

                if event_type == "response.steer.pending":
                    if last_completed is None:
                        raise OpenAISocketError(
                            "response.steer.pending arrived without a completed response",
                            event=event,
                            uncertain_steering=_uncertain_inputs(session),
                        )
                    # The server owns accepted steering. Keep this exact connection
                    # for the caller's tool/approval continuation and do not replay.
                    session.waiting_for_required_input = True
                    session.pending_parent_id = _event_value(
                        _event_value(event, "steer", {}) or {},
                        "previous_response_id",
                        session.active_response_id,
                    )
                    session.active_response_id = None
                    session.response_ready.clear()
                    keep_open = True
                    return _json_dict(last_completed)

                if event_type == "response.incomplete":
                    response = _event_value(event, "response")
                    details = _event_value(response, "incomplete_details")
                    if _event_value(details, "reason") == "reasoning_deadline_exceeded":
                        return _json_dict(response)
                    if _event_value(details, "reason") == "steered":
                        last_completed = response
                        continue
                    raise OpenAISocketError(
                        _event_description(event),
                        event=event,
                        uncertain_steering=_uncertain_inputs(session),
                    )

                if event_type != "response.completed":
                    continue

                response = _event_value(event, "response")
                last_completed = response

                # Give steering queued concurrently with the terminal event one
                # scheduling turn to enter the sender before finalizing the session.
                await asyncio.sleep(0)
                if _queued_or_in_flight(session):
                    # Wait for accepted -> successor, accepted -> pending, or failed.
                    continue

                # Stop accepting before any cleanup await. A racing steer is then
                # retained in _pending for the next exchange rather than disappearing.
                session.accepting = False
                return _json_dict(response)

            raise OpenAISocketError(
                "Connection closed before the response finished",
                uncertain_steering=_uncertain_inputs(session),
            )
        finally:
            if not keep_open:
                await _close_session(session, retain_unsent=True)


__all__ = [
    "OpenAISocketError",
    "close_session",
    "exchange",
    "queue_steering",
    "steer",
    "steer_active",
]
