# Using Penguin's API

This guide provides examples and code snippets for interacting with Penguin's API endpoints in various programming languages and environments.

## Overview

Penguin provides a comprehensive REST API and WebSocket interface for integrating with applications, scripts, and other services. The API allows you to:

- Send messages and receive responses
- Stream responses in real-time
- Manage conversations
- Persist and control session-scoped goals
- Execute tasks
- Access context files
- Monitor token usage

## Quick Start

The examples below assume a local server on the default `127.0.0.1:9000`.
If web auth is enabled, include an `X-API-Key` header using a key from
`PENGUIN_API_KEYS` or the startup token printed by `penguin-web`.

### Basic Chat Request

```python
import requests

# Send a simple message
response = requests.post(
    "http://127.0.0.1:9000/api/v1/chat/message",
    headers={"X-API-Key": "your-key"},
    json={
        "text": "Write a Python function to calculate the Fibonacci sequence."
    }
)

# Print the response
print(response.json()["response"])
```

### JavaScript Example

```javascript
// Send a message using fetch
async function sendMessage(text) {
  const response = await fetch('http://127.0.0.1:9000/api/v1/chat/message', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-API-Key': 'your-key'
    },
    body: JSON.stringify({
      text: text
    })
  });
  
  const data = await response.json();
  return data.response;
}

// Usage
sendMessage("Explain quantum computing in simple terms")
  .then(response => console.log(response))
  .catch(error => console.error('Error:', error));
```

## Chat API

### Regular Chat

To send a message and receive a response:

```bash
curl -X POST http://127.0.0.1:9000/api/v1/chat/message \
  -H "Content-Type: application/json" \
  -d '{"text": "Generate a hello world program in Rust"}'
```

#### With Conversation Context

To continue an existing conversation:

```bash
curl -X POST http://127.0.0.1:9000/api/v1/chat/message \
  -H "Content-Type: application/json" \
  -d '{
    "text": "Explain the key components of the code you just generated",
    "conversation_id": "conversation_20240330_123456"
  }'
```

#### With Session-Scoped Directory

Use `session_id`/`conversation_id` plus `directory` to bind a session to a specific repo root.

```bash
curl -X POST http://127.0.0.1:9000/api/v1/chat/message \
  -H "Content-Type: application/json" \
  -d '{
    "text": "Run checks in this repo",
    "session_id": "repo-session-1",
    "directory": "/absolute/path/to/repo"
  }'
```

Notes:
- The first valid directory bound to a session becomes the session root.
- Rebinding that same session to a different directory returns `409`.
- Invalid directories return `400`.

#### Tool Use Through Chat

Tools are invoked by the model during chat execution, not by calling tool names
directly from the web API. To let Penguin inspect or modify a repo, provide a
stable `session_id` and `directory`; the runtime binds that session to the repo
root and executes native provider tool calls there.

Tool-related behavior to expect:
- successful tool runs appear in the REST `action_results` payload
- live clients receive message/tool-part events for tool start and completion
- approval-gated tools pause until approved or denied
- native provider tool calls are preferred; ActionXML is retained only as a
  fallback compatibility path
- Penguin avoids executing both native tool calls and duplicate ActionXML from
  the same assistant turn

### Streaming Responses

In a same-origin browser, first sign in through `/authorize`. Request one
short-lived WebSocket ticket for the exact path you plan to open. This
example runs in a browser module over HTTPS or on the loopback server.
Replace the transcript ID with one returned by the conversation API.

```javascript
const path = '/api/v1/chat/stream';
const reply = await fetch('/api/v1/auth/ws-ticket', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    credentials: 'same-origin',
    mode: 'same-origin',
    redirect: 'error',
    cache: 'no-store',
    body: JSON.stringify({path})
});
if (!reply.ok) throw new Error('Could not authorize the socket');
const {ticket, protocol} = await reply.json();
const url = new URL(path, location.origin);
url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
const socket = new WebSocket(url, [protocol, 'penguin.ticket.' + ticket]);

// Connection opened
socket.addEventListener('open', (event) => {
    if (socket.protocol !== 'penguin.ws.v1') {
        socket.close();
        return;
    }
    socket.send(JSON.stringify({
        text: "Write a step-by-step guide to installing TensorFlow.",
        conversation_id: "existing-conversation-id"
    }));
});

// Listen for messages
socket.addEventListener('message', (event) => {
    const data = JSON.parse(event.data);
    
    if (data.event === 'start') {
        console.log('Response started');
    } else if (data.event === 'token') {
        console.log(data.data.token);
    } else if (data.event === 'complete') {
        console.log('\nResponse completed');
        console.log('Action results:', data.data.action_results);
    }
});
```

Each ticket allows one upgrade and lasts at most 30 seconds. Obtain a new
ticket after disconnecting. Avoid logging or saving it. Existing API
clients may still authenticate directly with request headers. See the
[deployment requirements](web_interface.md#websocket-tickets) for multiple
workers, cookie compatibility and servers with authentication disabled.

## Conversation Management

### List Conversations

```python
import requests

# Get all conversations
response = requests.get("http://127.0.0.1:9000/api/v1/conversations")
conversations = response.json()["conversations"]

for conv in conversations:
    print(f"ID: {conv['session_id']}, Messages: {conv['message_count']}")
```

### Create New Conversation

```python
import requests

# Create a new conversation
response = requests.post("http://127.0.0.1:9000/api/v1/conversations/create")
conversation_id = response.json()["conversation_id"]

print(f"Created conversation: {conversation_id}")
```

### Retrieve Conversation

```python
import requests

# Get a specific conversation
conversation_id = "conversation_20240330_123456"
response = requests.get(f"http://127.0.0.1:9000/api/v1/conversations/{conversation_id}")
data = response.json()

# Get messages
for message in data["messages"]:
    print(f"{message['role']}: {message['content']}")
```

## Session Goals

A session goal is durable lifecycle state attached to an existing saved
session. Creating a goal stores it. `POST .../goal/run` starts RunMode
execution immediately. The TUI's
`/goal <objective>` command calls both operations for convenience.

There is one goal per session. `/247` is a TUI alias for `/goal`; it does not
create a second goal type and does not enable automatic continuation.

Run one server per workspace. A [local daemon](daemon.md#timed-session-goals)
can automatically continue a time-limited goal after explicit local
authorization. Keep the same workspace and daemon home across restarts.

### Read Goal State

```bash
curl http://127.0.0.1:9000/api/v1/session/SESSION_ID/goal \
  -H "X-API-Key: your-key"
```

An existing session with no goal returns `200`:

```json
{"goal": null, "status": "ok"}
```

### Create or Replace a Goal

```bash
curl -X POST http://127.0.0.1:9000/api/v1/session/SESSION_ID/goal \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-key" \
  -d '{
    "objective": "Ship the session-goal API with regression tests",
    "token_budget": 50000,
    "replace": false
  }'
```

The objective must be non-empty. `token_budget`, when present, is a positive
cumulative stop threshold across runs. Replacing an unfinished goal requires
`"replace": true`; completed goals may be replaced without the flag. A goal
with an active run cannot be replaced until that run is stopped and released.

### Wall-clock budgets

Supply a positive integer `time_budget_seconds` when creating a goal or as
the sole field of a later goal update. A duration string is also supported
through the following endpoint on the daemon.

```bash
curl -X POST http://127.0.0.1:18789/api/v1/session/SESSION_ID/goal/time \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-key" \
  -d '{"duration":"5h"}'
```

An allowance runs from the time you set it until `time_budget_deadline` in
UTC. It covers all attempts and downtime. Durations must fit within
2,147,483,647 seconds. An explicit setting authorizes an idle daemon to work
on an active goal. An ordinary web server enforces the same deadline on the
next `/goal/run`. The per-attempt `timeout_seconds` remains independent.
The earlier deadline wins.

After expiry, `/goal/run` reports `time_budget_reached` and saves the outcome
and evidence in `goal.last_result`. The lifecycle state becomes `paused`.
Set a new allowance and resume to authorize more work. An explicit
`finish_task` result of `done` before expiry completes the goal.

### Pause and Resume

`POST .../goal/pause` and `POST .../goal/resume` accept an empty body. The
same routes are available without the `/api/v1` prefix. A timed resume
authorizes the daemon to continue within the original allowance.

Pause through the goal mutation endpoint:

```bash
curl -X POST http://127.0.0.1:9000/api/v1/session/SESSION_ID/goal \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-key" \
  -d '{"status": "paused"}'
```

Resume by setting `active`, then explicitly starting a run:

```bash
curl -X POST http://127.0.0.1:9000/api/v1/session/SESSION_ID/goal \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-key" \
  -d '{"status": "active"}'

curl -X POST http://127.0.0.1:9000/api/v1/session/SESSION_ID/goal/run \
  -H "Content-Type: application/json" \
  -H "X-API-Key: your-key" \
  -d '{"max_iterations": 8, "timeout_seconds": 600}'
```

`max_iterations` and `timeout_seconds` are optional positive integers with no
Penguin hard maximum. If omitted, they remain unset and do not stop execution.
Likewise, the runtime passes a token ceiling only when the goal has an explicit
cumulative `token_budget`. Because usage is reported after a provider response,
the last billed turn may cross that configured threshold; a valid structured
finish on that turn still wins. An exhausted explicit cumulative budget returns
`budget_limited`.

Goal creation and execution are separate HTTP requests. If a client loses its
connection after creation but before `/goal/run` is acknowledged, read the
persisted goal first: retry the same create request identifiers when available,
or call `/goal/run` for the already-active, unrun goal. Do not replace the goal
just to recover from an uncertain response.

Pausing does not silently rewrite a completed result from an already-running
request. Goal ID, run ID, revision, and active status fence late completion so
paused, cleared, or replaced state wins.

### Clear a Goal

```bash
curl -X DELETE http://127.0.0.1:9000/api/v1/session/SESSION_ID/goal \
  -H "X-API-Key: your-key"
```

Successful reads and mutations use an operation acknowledgement at the top
level; the lifecycle value remains inside `goal`:

```json
{
  "status": "ok",
  "goal": {
    "id": "goal_...",
    "objective": "Ship the session-goal API with regression tests",
    "status": "active",
    "revision": 3,
    "token_budget": 50000,
    "tokens_used": 12000,
    "time_used_seconds": 91.4,
    "active_run_id": null
  }
}
```

Successful `/goal/run` responses instead expose the resulting lifecycle status
at the top level and include the bounded RunMode result:

```json
{
  "status": "active",
  "goal": { "id": "goal_...", "status": "active" },
  "result": {
    "status": "pending_review",
    "finish_status": "partial",
    "finish_summary": "Implemented the first verified slice"
  }
}
```

Goal lifecycle values are `active`, `paused`, `blocked`, `usage_limited`,
`budget_limited`, and `complete`. A successful validated
`finish_task(status="done")` marks a goal complete; the deprecated
`task_completed` result marker is also honored when it carries an anchored
machine-readable done status. Partial progress remains
active; clarification or an explicit blocked finish leaves it blocked.

Goal API errors use these status codes:

- `404`: session missing, or a pause/resume/run/clear operation has no goal.
- `409`: unfinished replacement lacks `replace=true`, a run/session is busy, or
  the requested lifecycle transition conflicts with current state.
- `422`: malformed JSON fields, unknown status, empty objective, non-positive or
  over-limit budget/iteration value, or other schema validation failure.
- `500`: the server could not durably save/finalize goal state or initialize the
  scoped runtime; the run is fenced for recovery rather than reported as success.

## Project and Task Management

### Create Project

```python
import requests

# Create a new project
response = requests.post(
    "http://127.0.0.1:9000/api/v1/projects",
    json={
        "name": "Website Development",
        "description": "Create a responsive website with React and FastAPI backend"
    }
)

project_data = response.json()
print(f"Created project: {project_data}")
```

### Preview a specification

Send inline Markdown to `POST /api/v1/specs/parse` with an authenticated
local credential or the dedicated Link service key. The latter belongs on a
trusted backend. The endpoint requires authentication even when mounted in
an application that skips authentication elsewhere.

```python
import os

import requests

response = requests.post(
    "http://127.0.0.1:9000/api/v1/specs/parse",
    headers={"X-API-Key": os.environ["PENGUIN_API_KEY"]},
    json={
        "content": (
            "# Spec: Release\n## Requirements\n- [ ] Build an archive\n"
            "## Acceptance Criteria\n- [ ] Reproduce the archive twice"
        ),
        "project_context": {"name": "Packaging"},
    },
    timeout=15,
)
response.raise_for_status()
preview = response.json()
print(preview["structure"]["title"], preview["tasks"][0]["title"])
```

Use a single heading and one flat list under `## Requirements` or
`## Tasks`. The optional `project_context.name` supplies a missing title.
An optional `project_context.github_url` is an HTTPS label without credentials
or query parameters. Penguin never fetches it. The preview uses no model or
tools, creates no records and grants no execution or review permission.

The version 1 response contains `structure`, `acceptance_criteria`,
`domain_model` and `tasks`. Task entries preserve source order, one-based
line numbers and checkbox values. A checked box records what the author
wrote. It cannot mark a task complete. Domain groups use third-level headings
and lists. Dependency entries support `Depends on:` and `Blocks:` labels
without resolving external issue IDs. Treat all returned Markdown as
untrusted text and sanitize it before rendering HTML.

Limits are 1 MiB of uncompressed JSON, 512 KiB of UTF-8 Markdown and 500
proposed tasks. Oversized bodies receive `413`, malformed JSON receives
`400` and invalid fields or unsupported outlines receive `422`.

### Execute a task

Use one API key from the server's `PENGUIN_API_KEYS` list as the client's
`PENGUIN_API_KEY`. Set `SESSION_ID` to an existing transcript you can use.

```python
import os

import requests

tasks = "http://127.0.0.1:9000/api/v1/tasks"
headers = {"X-API-Key": os.environ["PENGUIN_API_KEY"]}
session_id = os.environ["SESSION_ID"]
launch = {
    "name": "Generate API documentation",
    "description": "Draft documentation for the public API",
    "session_id": session_id,
    "continuous": False,
    "time_limit": 30,
}
response = requests.post(f"{tasks}/execute", headers=headers, json=launch, timeout=15)
response.raise_for_status()
print(response.json()["status"])  # accepted
```

`POST /api/v1/tasks/execute` accepts a background request. The worker
checks the session and task again before it starts. An `accepted` reply
doesn't establish whether execution started or finished. Use
`POST /api/v1/tasks/execute-sync` for the result of a direct prompt, or
`POST /api/v1/tasks/{task_id}/execute` to run a specific stored task.
The latter accepts `session_id` and `directory` in the JSON body.

On the two prompt endpoints, `time_limit` is a positive whole number of
minutes. Use either `session_id` or its alias `conversation_id`. Both must
match if supplied. A named transcript must exist. Its agent, mode, and
workspace remain in effect. An optional `directory` must be authorized and
match the transcript. A missing transcript returns `404`.

With `continuous: true`, an exact, unambiguous stored task title starts
that task first, then schedules ready tasks in the same project. Differences
between the supplied and stored descriptions cause a conflict. A free-form
prompt without a matching task runs once and cannot claim other work.

### Stream a task or answer a question

Authenticate the WebSocket handshake for `/api/v1/tasks/stream` and send one
JSON launch using the fields above. To select a stored task by ID, use its
title and add `"context": {"task_id": "...", "project_id": "..."}`.
The project ID is optional. This selector requires `continuous: false`.
The endpoint rejects other context fields. It never takes permissions,
agent identity or approval settings from the client.

The socket sends progress frames with `event` and `data` fields. Read the
last frame's `data.status`. A `result` frame can report `waiting_input`,
`pending_review`, or a stopped run. Only `completed` produces a `complete`
frame. Rejected requests close with code `1008`. Disconnecting during a
turn cancels the invocation. A second launch on the same open socket also
cancels the invocation and closes the socket.

For a stored task waiting for clarification, fetch the task with the same
credential, then answer its open question in the original session.

```python
task_url = f"{tasks}/{os.environ['TASK_ID']}"
current = requests.get(task_url, headers=headers, timeout=15)
current.raise_for_status()
question = next(
    q for q in current.json()["clarification_requests"] if q["status"] == "open"
)
answer = input(question["question"] + " ")
reply = requests.post(
    f"{task_url}/clarification/resume",
    headers=headers,
    json={"answer": answer, "question_id": question["question_id"], "session_id": session_id},
    timeout=300,
)
reply.raise_for_status()
print(reply.json()["result"]["status"])
```

Subscribe to `GET /api/v1/events/sse?session_id=SESSION_ID` for
`session.status` events. The `clarification_needed` and
`clarification_answered` statuses include identifying fields so clients can
refresh a task. Shared status events omit the question and answer text.
A different credential cannot answer an authenticated caller's question.

## Utility Endpoints

### Token Usage

```python
import requests

# Get runtime/global token usage stats
response = requests.get("http://127.0.0.1:9000/api/v1/token-usage")
usage = response.json()["usage"]
print(f"Usage scope: {usage['scope']}")

# Get transcript-safe, session-scoped context-window telemetry
response = requests.get(
    "http://127.0.0.1:9000/api/v1/token-usage",
    params={"session_id": "example-session"},
)
usage = response.json()["usage"]

if usage["scope"] == "session":
    print(f"Session context usage: {usage['current_total_tokens']} tokens")
```

### Context Files

```python
import requests

# List available context files
response = requests.get("http://127.0.0.1:9000/api/v1/context-files")
files = response.json()["files"]

for file in files:
    print(f"File: {file['path']}, Size: {file['size']}")

# Load a context file
response = requests.post(
    "http://127.0.0.1:9000/api/v1/context-files/load",
    json={
        "file_path": "docs/api_reference.md"
    }
)

print(f"Context file loaded: {response.json()}")
```

## Error Handling

The API uses standard HTTP status codes:

- 200: Success
- 400: Bad Request (invalid parameters)
- 404: Not Found (resource doesn't exist)
- 409: Conflict (resource lifecycle or active-run conflict)
- 422: Unprocessable Entity (request schema or value validation failed)
- 500: Server Error

Example error handling:

```python
import requests

try:
    response = requests.post(
        "http://127.0.0.1:9000/api/v1/chat/message",
        json={"invalid_param": "value"}
    )
    response.raise_for_status()
    
    data = response.json()
    print(data["response"])
    
except requests.exceptions.HTTPError as e:
    if response.status_code == 400:
        print(f"Bad request: {response.json().get('detail')}")
    elif response.status_code == 500:
        print(f"Server error: {response.json().get('detail')}")
    else:
        print(f"HTTP error: {e}")
        
except Exception as e:
    print(f"Error: {e}")
```

## Integrating with Other Languages

### cURL

```bash
# Send a message
curl -X POST http://127.0.0.1:9000/api/v1/chat/message \
  -H "Content-Type: application/json" \
  -d '{"text": "What are the key features of Penguin?"}'
```

### Java

```java
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;

public class PenguinApiExample {
    public static void main(String[] args) {
        try {
            HttpClient client = HttpClient.newHttpClient();
            
            String requestBody = "{\"text\": \"Explain SOLID principles\"}";
            
            HttpRequest request = HttpRequest.newBuilder()
                .uri(URI.create("http://127.0.0.1:9000/api/v1/chat/message"))
                .header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(requestBody))
                .build();
                
            HttpResponse<String> response = client.send(request, 
                HttpResponse.BodyHandlers.ofString());
                
            System.out.println(response.body());
        } catch (Exception e) {
            e.printStackTrace();
        }
    }
}
```

### Go

```go
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io/ioutil"
	"net/http"
)

func main() {
	// Create request body
	requestBody, _ := json.Marshal(map[string]string{
		"text": "Explain container orchestration",
	})

	// Send POST request
	resp, err := http.Post(
		"http://127.0.0.1:9000/api/v1/chat/message",
		"application/json",
		bytes.NewBuffer(requestBody),
	)
	
	if err != nil {
		fmt.Println("Error:", err)
		return
	}
	defer resp.Body.Close()

	// Read response
	body, _ := ioutil.ReadAll(resp.Body)
	
	// Parse JSON response
	var result map[string]interface{}
	json.Unmarshal(body, &result)
	
	fmt.Println(result["response"])
}
```

## Rate Limiting

By default Penguin returns HTTP `429` after 60 failed credential checks
from a peer in a UTC minute. A server can also set
[per-user and per-route budgets](web_interface.md#request-limits).
An unavailable counter store returns `503` for metered requests. Check
`Retry-After` for the delay in seconds and stagger retries. After a timeout,
check whether a write was accepted before resubmitting it.

An event stream costs one request. A WebSocket ticket request and the
socket upgrade are separate requests. The upgrade covers the first chat
turn. Each subsequent chat turn costs one request. If the limit is reached
on an open chat socket, the server sends an `error` event with
`data.retry_after` in seconds, then closes with `1013`. A rejected upgrade
can appear as HTTP `403` before the socket opens. Back off before obtaining
a fresh ticket. A `1008` close calls for checking credentials.

## Security Considerations

When deploying Penguin in a production environment:

- Use HTTPS for all API communication
- Implement proper authentication and authorization
- Restrict CORS settings to known domains
- Review and limit model capabilities as needed

<!-- TODO: Test these before making them public -->
<!-- ## Additional APIs

### Checkpoint Management

```python
import requests

# Create a checkpoint
response = requests.post(
    "http://127.0.0.1:9000/api/v1/checkpoints/create",
    json={
        "name": "Before refactor",
        "description": "Save state prior to major refactor"
    }
)
checkpoint_id = response.json()["checkpoint_id"]

# List checkpoints
checkpoints = requests.get("http://127.0.0.1:9000/api/v1/checkpoints").json()["checkpoints"]

# Rollback
requests.post(f"http://127.0.0.1:9000/api/v1/checkpoints/{checkpoint_id}/rollback")
```

### Model Management

```python
import requests

# List available models
models = requests.get("http://127.0.0.1:9000/api/v1/models").json()["models"]

# Switch model
requests.post(
    "http://127.0.0.1:9000/api/v1/models/load",
    json={"model_id": "openai/gpt-5.5"}
)

# Get current model
current = requests.get("http://127.0.0.1:9000/api/v1/models/current").json()
```

### Memory API

```python
import requests

# Store memory
memory = requests.post(
    "http://127.0.0.1:9000/api/v1/memory/store",
    json={
        "content": "Remember that Friday is deploy day",
        "categories": ["dev_notes"]
    }
).json()

# Search memory
results = requests.post(
    "http://127.0.0.1:9000/api/v1/memory/search",
    json={"query": "deploy day", "max_results": 3}
).json()["results"]
```

### System & Capabilities

```bash
# Capabilities
curl http://127.0.0.1:9000/api/v1/capabilities

# System status
curl http://127.0.0.1:9000/api/v1/system/status
``` -->

## Next Steps

- Review the [API Reference Documentation](/docs/api_reference/api_server) for detailed endpoint specifications
- Explore the [Web Interface](/docs/api_reference/webui) for a browser-based experience
- Review the [web runtime guide](/docs/usage/web_interface) before exposing Penguin beyond localhost
