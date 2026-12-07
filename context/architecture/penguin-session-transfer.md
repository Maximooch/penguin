# Penguin: resuming a session on a new machine

Written 2026-11-25 for work in the Penguin repository. Penguin was read at
`42007c0`; file references are to that commit. The two findings marked
"checked" were confirmed in the source by hand; the rest come from one
read-through and should be confirmed as the work is done.

## Why

Phase 4 of the scaling plan runs each Penguin session in a disposable
sandbox. When a sandbox is replaced, Penguin has lost the conversation, and
today it does not say so.

## What is true today

- **An unknown conversation id silently starts empty** (checked).
  `ConversationSystem.load` creates `Session(id=session_id)` and returns
  true when no file exists (`penguin/system/conversation.py:682-688`).
  History for an unknown id is `[]` with HTTP 200. To Link and to the user
  this looks like an agent that forgot everything, with no error anywhere.
- **Link's copy cannot rebuild Penguin's context.** Link reads the display
  transcript (`/api/v1/session/{id}/message`), keeps user and assistant
  turns with text, reasoning and tool parts, and merges records. It does not
  have the system prompt, context messages (loaded files, notes), native
  tool-call records, categories, token counts, images, todo, goal, agent
  mode or directory.
- **A session is one JSON file**: `conversations/{session_id}.json` under
  `PENGUIN_WORKSPACE` (default `~/penguin_workspace`), with messages,
  tool-call and tool-result records, and metadata.
- **There is no export or import over HTTP.** The ACP `load_session` and
  `resume_session` read local disk only.
- **Request receipts live on the same disk** (`chat-requests.sqlite3`).
  After a replacement an accepted request reads as absent, and Link's
  receipt recovery throws.

## How other harnesses do it

Every harness that resumes faithfully reloads its own native format, kept
somewhere that outlives the machine. None rebuilds from a UI projection,
and none replays tool side effects.

- **Claude Agent SDK**: a `SessionStore` adapter mirrors opaque transcript
  entries to your backend; `load` returns null for an unknown session. It
  states that sessions persist the conversation, not the filesystem.
- **ACP**: `session/load` replays history from the agent's own store; an
  unknown session is an error (`-32002`), not an empty session.
- **OpenCode**: lists experimental session export and import endpoints.
- **Codex app-server**: `thread/resume` and `thread/fork` from its own
  JSONL; `thread/inject_items` appends raw items to model-visible history.
- **Cline**: checkpoints files in a shadow git repository, separately from
  the conversation, with separate restores for each.

## What Penguin should do

In order. The first is small and worth shipping alone.

1. **Fail loudly on an unknown session.** Add `require_existing_session` to
   the message request, on for Link-authenticated callers. With no session
   file and no backup, answer 404 `{"code": "session_not_found"}` instead of
   creating an empty session, and give the history route the same 404.
2. **Export**: `GET /api/v1/link/session/{id}/export` returning
   `{schema_version, format: "penguin.session", penguin_version, revision:
   {message_count, last_message_id, sha256}, session, directory, agent_mode,
   model}`, including child sessions of sub-agents.
3. **Import**: `PUT /api/v1/link/session/{id}/import`, with the caller
   choosing the id so the id Link stored keeps working. Takes the native
   export. A fallback built from Link's transcript may be accepted, but is
   lossy and the response should say so.
4. **Idempotent, never merged.** Same payload hash: no-op. Session exists
   with different content: 409 with the local revision, unless the caller
   asks to replace and the local session is not longer than the import.
5. **Tool calls are history, not instructions.** Import calls and results;
   never run one again. A call with no result gets a synthetic "interrupted;
   machine replaced; outcome unknown". Add one context note saying the
   session was restored on a new machine, which ref the files are at, and
   that background processes are gone.
6. **Long sessions.** A native import can carry the full history, since the
   context manager trims at request time. Cap the payload with an explicit
   413 and accept gzip.
7. **Say what you support.** Advertise `session_transfer` in
   `/api/v1/link/capabilities`, with a `runtime_instance_id` (a boot id) so
   Link can tell "the sandbox was replaced" from a routing mistake.
8. **Security.** Link-service callers only; restrict ids to
   `[A-Za-z0-9_-]+`; validate `directory` against allowed roots; ignore
   imported permission fields.
9. **Receipts.** Either let an import seed completed requests, or have Link
   treat "absent after an instance change" as outcome unknown and never
   resend by itself.

## What Link should do when this exists

- Store the native export as an opaque blob after every turn, and at
  intervals during one, with its revision.
- Store the runtime instance id, the directory and git ref, the model and
  agent mode, and whether the last turn left tool calls unfinished.
- On `session_not_found`, import and then resend the message.

Until then, a sandbox backup must include Penguin's workspace directory.

## Other things found in Penguin

Most important first. Each matters more in a disposable sandbox than on a
long-lived server.

1. **The 5,000-message boundary** (checked). At
   `PENGUIN_MAX_MESSAGES_PER_SESSION` (default 5000,
   `penguin/constants.py:38-40`) Penguin switches mid-run to a continuation
   session with a new id (`penguin/system/conversation.py:255-266`). Link
   still holds the old id. A long agent session will hit this.
2. **Receipts die with the sandbox**, and running tasks are in process
   memory, so an in-flight run becomes absent with no terminal event.
3. **Autosave is a 60-second timer.** A crash can lose the last minute of
   messages.
4. **The native Anthropic adapter ends a stream after 30 s total or 10 s
   between chunks.** The Link-managed provider path was not checked.
5. **The session id reaches a file path unvalidated** on the chat path.
   Looks like path traversal for an authenticated caller.
6. **Everything defaults under the home directory**: workspace,
   credentials, auth, model cache. A sandbox must set `PENGUIN_WORKSPACE`
   and inject credentials.
7. **Default tool timeouts of 120 to 300 s** will stop long builds and
   tests. They can be set by environment.
8. **Process-only state**: the session-to-directory map and a 20-session
   cache.
9. **Checkpoints do not cover code**, so a rollback after replacement
   restores messages but not files.

Not a problem: the engine loop has no iteration cap by default, and Link
sends `max_iterations` only when it is configured.
