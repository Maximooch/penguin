---
sidebar_position: 10
---

# Example API requests

These examples use Bash, curl and a local Penguin server. Configure a key
in `PENGUIN_API_KEYS` in the **server process**. Supply one configured key
as `PENGUIN_CLIENT_KEY` in the **client shell** using your secret manager.
The helper sends the header on standard input so the key stays out of curl's
command-line arguments. Keep shell tracing off.

```bash
base=http://127.0.0.1:9000
curl --fail-with-body --silent --show-error "$base/api/v1/health"

penguin_request() {
  test -n "$PENGUIN_CLIENT_KEY" || return 1
  printf 'X-API-Key: %s\n' "$PENGUIN_CLIENT_KEY" |
    curl --fail-with-body --silent --show-error --header @- "$@"
}

penguin_request "$base/api/v1/capabilities"
```

Wait for `ready: true` before sending work. The [API server guide](api_server.md)
covers browser login, WebSockets, deployment modes and session ownership.

## Send a chat message

This request runs the configured model and can incur charges.

```bash
penguin_request "$base/api/v1/chat/message" \
  --header 'Content-Type: application/json' \
  --data '{"text":"Describe your capabilities in one sentence.","streaming":false}'
```

Use the saved session ID for follow-up requests. When resuming, set
`require_existing_session` to `true` to stop on an unknown ID.

## Inspect a saved conversation

Set `session_id` to an ID returned by the conversation list. Supply the ID
exactly as received and use the same credential for related requests.

```bash
penguin_request "$base/api/v1/conversations"
penguin_request "$base/api/v1/conversations/$session_id/history"
penguin_request "$base/api/v1/sessions/$session_id/token-usage"
```

Use `usage.scope == "session"` for a transcript-specific context meter.
The unscoped token endpoint reports runtime telemetry.

## Subscribe to events

```bash
penguin_request --no-buffer --get "$base/api/v1/events/sse" \
  --data-urlencode "session_id=$session_id"
```

Stop with Ctrl+C. For replay, add `--header "Last-Event-ID: $cursor"` using
the last event ID the client applied. After `server.replay_gap`, refresh the
saved state before consuming more events.

## Create and inspect a project

Run this against a disposable workspace. The POST creates a project record.

```bash
penguin_request "$base/api/v1/projects" \
  --header 'Content-Type: application/json' \
  --data '{"name":"Example review","description":"Check the release notes"}'
penguin_request "$base/api/v1/projects"
```

See [task management](../usage/task_management.md) for planning and executing
work, and [the generated index](http_routes.md) for endpoint parameters.
