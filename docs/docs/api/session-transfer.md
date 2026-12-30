# Moving a Penguin session to a replacement runtime

Link can save a native conversation and restore it on a replacement machine.
The transfer includes system and context messages, inline images, token counts,
native tool calls and results, provider request lifecycles, the display transcript,
todos, goals, model selection, and related sub-agent and continuation sessions.

Files, referenced image paths, shell processes, worktrees, credentials, permission
grants, revert snapshots, and [durable request receipts](durable-chat-requests.md)
stay on the original machine. Prepare the target checkout separately.

## Access and storage

Both endpoints require the dedicated `LINK_API_KEY` credential, even when
ordinary web authentication is disabled. Send it in the `X-API-Key` header.
Keep this key on the Link backend. An ordinary API key, a browser cookie and
a run-scoped inference token cannot authorize a transfer.

The service credential has access to native conversations in its Penguin
runtime. Link must authorize the requesting actor, workspace and session before
routing a request. Use isolated workspaces and credentials across tenants.
Session IDs and imported metadata provide no proof of ownership.

Store the returned bytes as a sensitive, opaque object with access controls
matching the original workspace. Conversation text, loaded context, inline images,
tool arguments and outputs can contain secrets. Penguin sends `Cache-Control:
no-store`. Never log the body. The checksum detects changes to the portable
snapshot. Verify the source of the export separately.

## Saving a snapshot

Read `GET /api/v1/link/capabilities` and persist the opaque
`runtime_instance_id` with the turn. Check `session_transfer.version`,
`max_bytes`, `max_sessions` and `content_encodings` on the target host.

Call `GET /api/v1/link/session/{id}/export` after a turn, and periodically
during long turns. Version 1 returns a JSON object with the following fields.

| Field | Value |
| --- | --- |
| `schema_version`, `format`, `penguin_version` | `1`, `penguin.session`, and the originating Penguin version |
| `revision` | Root `message_count`, `last_message_id` or null, and a lowercase `sha256` covering the whole bundle |
| `session` | The native root session, including its messages, records and portable metadata |
| `children` | A flat list of related native sessions sorted by ID, including continuation archives |
| `directory`, `agent_mode`, `model` | The bound directory, `build` or `plan`, and a model object with `providerID`, `modelID`, and `variant` |

The digest covers the validated, sanitized envelope with `revision` and
`penguin_version` omitted. Penguin serializes it as UTF-8 JSON with sorted
keys, unescaped Unicode, compact separators, and finite values. Preserve the
entire original export for a retry.

## Restoring a snapshot

Send the original JSON body to `PUT /api/v1/link/session/{id}/import`.
Use the session ID Link has stored. A different target ID rebinds the root
and updates native child links and transcript session IDs. IDs allow 1 to
230 ASCII letters, digits, underscores and dashes. Windows device names and
`session_index` are reserved.

- Set `Content-Type: application/json`. Optional `Content-Encoding: gzip`
  accepts one complete gzip member. Both the transmitted body and the decoded
  JSON must fit `PENGUIN_MAX_UPLOAD_BYTES`, which defaults to 25 MiB. A bundle
  carries at most 256 sessions including the root.
- Supply a URL-encoded absolute `directory` query parameter to rebind the
  entire tree when the checkout moved. Otherwise the stored directories must
  exist on this host. Penguin accepts local directories beneath its configured
  project or workspace root and rejects traversal, network paths and symlinks
  or junctions beneath those roots.
- An identical upload returns `status: unchanged`, even after a process restart.
  The check covers subsequent edits to restored history. To explicitly replace
  divergent content, pass `replace=true`. Each existing session must have no
  more original messages than its replacement. Omitted local children and
  collisions with unrelated IDs prevent replacement.
- A successful write returns `status: imported`, `session_id`, `child_count`,
  `revision` and `lossy: false`. The revision describes the restored snapshot.
  Only native v1 snapshots are accepted. A display transcript alone cannot
  reconstruct the original context.

Penguin records one context message describing the machine change, the current
local Git commit if available, and the loss of background processes. It keeps
historical results beside their native calls and marks unfinished calls as
interrupted with unknown outcomes. A call captured only as a record receives a
result record. No imported tool or pending approval runs. Active goals are
paused and lose their old run owner. New child sessions are stored alongside
the restored root as history. Live sub-agents must be started separately.

The server checks the entire tree before writing, serializes writes against
local chat and goal activity, and rolls back reported file errors. Files are
replaced atomically one at a time. An abrupt machine failure can interrupt a
multi-file update. Retrying the same upload can reuse already committed,
unchanged children. Stop writers on other machines before replacing history.

## Handling failures

| HTTP status | Code | Action |
| --- | --- | --- |
| 404 | `session_not_found` | Restore the last known snapshot, then retry only an unaccepted turn. |
| 409 | `session_busy` | Wait for local work to settle. |
| 409 | `session_conflict` | Compare the local `revision` when available. Investigate ambiguous, corrupt or incomplete trees before retrying. |
| 413 | `session_too_large` | Check both byte limits and the session count. Compression cannot bypass the decoded limit. |
| 415 | `unsupported_content_encoding` | Send plain JSON or gzip. |
| 422 | `invalid_session_directory`, `invalid_session_transfer` or `invalid_session_revision` | Verify the destination and the original bytes. |
| 503 | `session_store_unavailable` | Check local storage, then retry the identical upload. |

Named Link chat requests require an existing session. For intentional first
turns, send `require_existing_session: false`. Include the original
`runtime_instance_id` with durable POSTs and receipt lookups. If the instance
changed and no receipt survives, Penguin returns HTTP 409 with
`runtime_instance_changed` and `outcome_unknown: true`. Restoring a conversation
does not resolve uncertain external effects. Link must reconcile them before
starting new work. See [durable chat recovery](durable-chat-requests.md).
