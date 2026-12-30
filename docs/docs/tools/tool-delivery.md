# Retrying native tool calls

Penguin checks the provider call ID within the active session before dispatch.
A repeated ID with the same name and normalized arguments refers to the same
invocation. Identical entries within one batch run once. Reusing an ID for a
different action or different arguments stops the entire batch before any
new dispatch. A new ID represents a new invocation, even if both commands
succeed with empty output.

## Recovery

| Run status | What happened | Next step |
| --- | --- | --- |
| `tool_delivery_completed` | An earlier invocation finished. A repeated batch was withheld. | Read the original result. Check the actual state if the transcript was interrupted. |
| `tool_delivery_unknown` | A batch was admitted but a complete outcome is unavailable. | Inspect the process, file, task or remote operation before deciding whether to retry. |
| `tool_delivery_conflict` | A call ID was reused for a different operation. | Inspect the earlier call and correct the client before issuing fresh IDs. |
| `tool_delivery_unavailable` | Storage could not verify admission. | Restore access to the session storage before continuing. |

A finished call can prompt one corrective model turn. An unknown outcome,
conflict or storage failure stops the turn. A repeated result does not create
a new tool message or attach the old reply to a later user turn.

Ordered batches publish and record a completed child before starting the
next child. If interrupted, a running child has an unknown outcome. Children
that never started are cancelled. The provider transcript contains only the
parent reply, with the counts of executed and cancelled children.

## Storage and limits

Managed conversations use a SQLite admission record in
`.tool-delivery.sqlite3` beside their session files. The table contains a
digest of the session and call IDs, a digest of the tool name and arguments,
and a completion bit. It contains no tool payloads. Keep it with the local
session store. Deleting it discards protection for calls whose session history
was never saved. Session transfers use the call and result records retained in
the export. Unflushed local receipts do not travel with an export.

Call IDs generated locally for providers that omit them cannot identify a
later provider retry. A restart on a different machine, a new call ID, or
an external side effect can require separate reconciliation. Check actual
outcomes before repeating a mutation. The admission record cannot roll back
an external operation. Eager prefetch is restricted to eligible read-only
operations and the final name and arguments must match the prefetched call.
