# Durable Link chat requests

Penguin can persist acceptance and results for chat requests from the trusted Link service.
Ordinary chat requests do not create durable acceptance receipts.

## Contract

`GET /api/v1/link/capabilities` advertises `durable_chat_requests.version: 1`.
The capability includes the lookup endpoint, `/api/v1/link/chat-request`.
Both endpoints require the dedicated Link service credential.

An opted-in `POST /api/v1/chat/message` includes:

- `durable_request: true`
- An explicit `session_id` and `client_message_id`
- A valid Link execution descriptor and the dedicated Link service credential

Named Link requests require an existing session by default. For an intentional
first turn, set `require_existing_session: false`. Ordinary chat may opt into
the check with `true`. Session IDs use 1 to 230 ASCII letters, digits, dashes
or underscores, excluding Windows device names and `session_index`.
When both the primary and backup are absent, chat and history return HTTP 404
with `{"code":"session_not_found"}`. Corrupt copies return HTTP 409 with
`{"code":"session_corrupt"}`. Rejection before admission leaves the request
unclaimed. Existing receipts and cancellation markers take precedence.

The identity is the pair `(session_id, client_message_id)`.
Penguin compares a hash of the validated request fields, including execution authority.
A retry with different fields returns HTTP 409 and `CHAT_REQUEST_IDEMPOTENCY_CONFLICT`.
Callers must preserve the original request fields across retries.

Penguin commits acceptance before it starts the existing chat pipeline.
Only the first claim executes that pipeline.
Concurrent retries cannot execute a second copy.
An HTTP disconnect does not cancel the independent execution task.

## Lookup and recovery

The lookup endpoint accepts `session_id` and `client_message_id` query parameters.
It returns one of these receipts:

| State | Meaning | Safe caller action |
| --- | --- | --- |
| `absent` | This database has no acceptance record. | Only resubmit with the original identity and fields when the original runtime instance is confirmed. |
| `accepted` | Penguin committed acceptance but has no persisted result. | Observe or reconcile the original execution. Do not start a replacement. |
| `completed` | Penguin persisted the HTTP result. | Read the `response` object and interpret its runtime status. |

A completed receipt does not independently prove successful agent work.
Its response can describe an error or another runtime status.
A duplicate POST returns the persisted response when one exists.
Otherwise, it returns `status: recovering` and `request_state: accepted`.

### Runtime replacement

Save the opaque `runtime_instance_id` from Link capabilities before each
initial POST. Include it in the POST body and as a lookup query parameter
when reconciling that turn. A missing receipt on a different instance yields
HTTP 409 with `{"code":"runtime_instance_changed","outcome_unknown":true}`.
The POST guard refuses to create a new claim in this case. An existing receipt
still replays across process restarts. This guard is excluded from the
request hash. Its absence keeps the original v1 behavior for older clients.

The identifier changes on each worker process start. Route follow-up calls
to the same process when possible. If no original instance can be confirmed,
surface the unknown outcome and reconcile external effects before starting
new work. Never automatically resubmit an uncertain request after restoring
conversation history through [native session transfer](session-transfer.md).

### Owner crashes

Penguin records the serving process with each new acceptance and refreshes
its heartbeat every five seconds. After 30 seconds without a heartbeat, a
lookup, cancellation or duplicate POST checks whether that process exited.
Only a confirmed exit on the same host can settle an unfinished claim.
An unresponsive process, an owner on another host or a legacy row with
no owner information stays `accepted`. A heartbeat or result arriving during
the check takes precedence.

A confirmed crash produces a terminal receipt like this one.

```json
{
  "state": "completed",
  "response": {
    "session_id": "session_1",
    "status": "interrupted",
    "recoverable": false,
    "outcome_unknown": true,
    "response": "",
    "action_results": []
  }
}
```

Link should show that the process ended and the outcome is unknown.
Do not resubmit the work. Tools may have affected external systems before the
crash. A2A maps this result to `TASK_STATE_FAILED`. The original request ID
remains claimed indefinitely, including after another restart.

Agent ID/mode and mutually exclusive execution-descriptor checks run before
acceptance. Rejected admission does not create a receipt.
An HTTP error raised after acceptance is persisted as `response: {"detail": ...}`
with an additional `http_error` object containing `status_code` and `headers`.
Duplicate POSTs replay that HTTP status, detail, and headers without reexecution.
Existing successful receipts retain their original shape; the database is
upgraded automatically to store error metadata.

An acknowledged explicit session abort is persisted with `status: stopped`,
`aborted: true`, and `abort_reason: user_interrupted` before the chat POST returns
that outcome. An abort endpoint acknowledgment or UI idle event alone is not a
durable result: lookup can remain accepted until execution cleanup finishes.
Cancellation does not roll back tools or prove that external side effects stopped.
Shutdown cancellation without explicit abort intent remains uncertain, even if
an inner runtime layer converts cancellation into a returned response.

Durable execution tasks record cancellation requests directly, including on Python 3.10.
An inner response, HTTP error, or `uncancel()` call cannot erase that evidence.
A later user abort cannot relabel an earlier shutdown cancellation.
An explicit abort remains a stopped result after cleanup, including when cleanup returns an HTTP error.
This tracking applies to durable execution tasks, not the event loop's global task factory.

SQLite initialization, acceptance, lookup, and result writes run in worker threads.
Each operation opens and closes its own connection in the worker thread.
A database lock does not block the web event loop.
The independent execution task owns initialization and acceptance, so an HTTP disconnect does not abandon a new claim.

Task cancellation cannot stop a SQLite operation that already runs in a thread.
Shutdown during acceptance can leave an accepted receipt without agent execution.
Cancellation during a result write does not change the result that Penguin already classified.
The write can still commit after cancellation, or leave the receipt accepted if it fails.
Lookup reports the persisted state in both cases.

## Request-scoped cancellation

`POST /api/v1/link/chat-request/cancel` takes the same `session_id` and
`client_message_id` query parameters as lookup. It requires the dedicated Link
service credential. Capabilities advertise this endpoint as
`durable_chat_requests.cancel`.

The endpoint commits cancellation intent before returning the current receipt.
It does not cancel other requests in that session. Repeat it safely after a lost
HTTP response or a Link restart.

- No acceptance yet: a durable tombstone prevents delayed execution. Lookup
  returns a completed stopped response.
- Accepted and running: the execution owner polls the shared SQLite database
  and requests cancellation. The receipt stays accepted until cleanup and
  result persistence finish.
- Already completed: the original result is returned unchanged.
- Accepted but owner lost: the receipt stays accepted until the crash is
  confirmed. Cancellation alone never authorizes replay.

The poll interval is 250 ms, not an execution deadline. Database contention and
runtime cleanup can delay completion. As with session abort, stopping the owner
does not roll back external effects or prove that detached processes stopped.
Cancellation tombstones have no expiry and remain in the receipt database.

## Storage and limits

Receipts live in `chat-requests.sqlite3` under the runtime workspace.
All processes that serve the same requests must use the same database.
The database stores request hashes and results. Active claims also record
the serving host, process ID, opaque runtime ID and heartbeat. Penguin
removes these ownership records when a result becomes final.
Receipts have no automatic expiry.

This contract prevents duplicate execution after a Link crash or a lost acknowledgement.
It does not resume arbitrary tools after a Penguin process crash.
A failed result write leaves the receipt accepted while its owner may be alive.
No timeout or lease converts that uncertainty into permission to execute again.

CAUTION: Do not remove the receipt database while clients can retry old requests.
Removal loses the evidence that prevents duplicate execution.

## Verification

The offline tests cover concurrent claims, conflicting reuse, disconnects, restart lookup, failed result writes, immutable results, and authenticated HTTP behavior.
Contention tests cover event-loop progress and cancellation during acceptance and result writes.
CI runs the receipt route tests with the minimum supported Pydantic 2 version
on Python 3.10 and current Pydantic 2 on Python 3.12.

```sh
uv run pytest tests/web/test_chat_requests.py tests/web/test_chat_request_contention.py tests/web/test_chat_request_owners.py tests/web/test_chat_request_lifecycle.py tests/web/test_link_execution_authority.py -q
```
