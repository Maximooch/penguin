# API Server

The Penguin API Server provides a web-based interface for interacting with Penguin, enabling both programmatic access and a browser-based user interface.

## Architecture

```mermaid
%%{init: {'theme': 'neutral', 'flowchart': {'useMaxWidth': false, 'htmlLabels': true, 'diagramPadding': 20}}}%%
flowchart TD
    style Server fill:#f9f,stroke:#333,stroke-width:2px
    style Router fill:#bbf,stroke:#333,stroke-width:1px
    style Core fill:#bfb,stroke:#333,stroke-width:1px
    style Client fill:#fdb,stroke:#333,stroke-width:1px
    
    Server[FastAPI Server] --> Router[API Router]
    Server --> StaticFiles[Static Files]
    Router --> Endpoints[API Endpoints]
    Router --> WebSockets[WebSocket Endpoints]
    
    Endpoints --> Core[PenguinCore]
    WebSockets --> Core
    
    Core --> APIClient[API Client]
    Core --> ToolManager[Tool Manager]
    
    StaticFiles --> WebUI[Browser UI]
    WebUI --> Endpoints
    WebUI --> WebSockets
```

## Server Initialization

The API server is built using FastAPI and initializes the core components using a factory pattern with reusable core instances:

```python
def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="Penguin",
        description="Coding agent with reasoning, memory, and tool use capabilities",
        version=__version__,
        docs_url="/api/docs",
        redoc_url="/api/redoc"
    )

    # Configure CORS with environment-based origins
    origins_env = os.getenv("PENGUIN_CORS_ORIGINS", "").strip()
    origins_list = [o.strip() for o in origins_env.split(",") if o.strip()] or [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:9000",
        "http://127.0.0.1:9000",
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Initialize or reuse core instance
    core = get_or_create_core()
    router.core = core
    app.state.core = core

    # Include API routes
    app.include_router(router)
    app.include_router(github_webhook_router)

    # Mount static files for web UI
    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    return app
```

### Startup and CORS Hardening

Current server behavior is slightly stricter than older examples on this page:

- if `PENGUIN_CORS_ORIGINS` is unset, Penguin now uses a small localhost-only development allowlist instead of `"*"`
- if the server binds to a non-local interface such as `0.0.0.0` while auth is disabled, startup is blocked unless `PENGUIN_ALLOW_INSECURE_NO_AUTH=true` is set explicitly

That startup check exists to reduce accidental exposure of an unauthenticated development server.

### Core Instance Management

The server uses a global core instance pattern for efficient resource usage:

```python
_core_instance: Optional[PenguinCore] = None

def get_or_create_core() -> PenguinCore:
    """Get the global core instance or create it if it doesn't exist."""
    global _core_instance
    if _core_instance is None:
        _core_instance = _create_core()
    return _core_instance
```

## API Endpoints

```mermaid
%%{init: {'theme': 'neutral', 'flowchart': {'useMaxWidth': false, 'htmlLabels': true, 'diagramPadding': 20}}}%%
flowchart LR
    style ChatAPI fill:#f9f,stroke:#333,stroke-width:2px
    style ConvAPI fill:#bbf,stroke:#333,stroke-width:1px
    style ProjectAPI fill:#bfb,stroke:#333,stroke-width:1px
    
    ChatAPI[Chat Endpoints] --> ProcessMsg[Process Message]
    ChatAPI --> StreamChat[Stream Chat]
    
    ConvAPI[Conversation Endpoints] --> ListConv[List Conversations]
    ConvAPI --> GetConv[Get Conversation]
    ConvAPI --> CreateConv[Create Conversation]
    
    ProjectAPI[Project Endpoints] --> CreateProj[Create Project]
    ProjectAPI --> ExecTask[Execute Task]
    
    TokenAPI[Token Usage] 
    ContextAPI[Context Files]
    
    %% Endpoint descriptions
    ProcessMsg -.- msgEndpoint["/api/v1/chat/message"]
    StreamChat -.- streamEndpoint["/api/v1/chat/stream"]
    ListConv -.- listEndpoint["/api/v1/conversations"]
    GetConv -.- getEndpoint["/api/v1/conversations/{id}"]
    CreateConv -.- createEndpoint["/api/v1/conversations/create"]
    CreateProj -.- projEndpoint["/api/v1/projects/create"]
    ExecTask -.- taskEndpoint["/api/v1/tasks/execute"]
    TokenAPI -.- tokenEndpoint["/api/v1/token-usage"]
    ContextAPI -.- contextEndpoint["/api/v1/context-files"]
```

### Task / Project Web Surface Notes

The task/project web surface has recently been hardened to better reflect backend runtime truth.

Key current behaviors:

- task payloads now expose richer lifecycle state, including `phase`, dependency fields, artifact evidence, recipe references, metadata, and clarification requests
- `POST /api/v1/tasks/{task_id}/execute` now runs through `RunMode`
  - this preserves non-terminal states such as `waiting_input`
  - clarification-needed outcomes are no longer flattened into fake terminal states
- `POST /api/v1/tasks/{task_id}/clarification/resume` is available for answering the latest open clarification request and resuming execution
- `GET /api/v1/events/sse` now carries clarification-related session status visibility for OpenCode-compatible web clients
- `GET /api/v1/events/sse` also supports durable replay using
  `Last-Event-ID` or `last_event_id`; replay identity comes from
  `RuntimeEvent.id`

This part of the API is still under active audit, but the intended contract is clear: the web surface should expose the same task and clarification truth that the runtime uses internally.

### Chat Endpoints

#### POST `/api/v1/chat/message`

Process a chat message with optional conversation support, multi-modal capabilities, and agent routing.

**Request Body:**
```json
{
  "text": "Hello, how can you help me with Python development?",
  "conversation_id": "optional-conversation-id",
  "session_id": "optional-session-id",
  "agent_id": "code-expert",
  "directory": "/absolute/path/to/repo",
  "context": {"key": "value"},
  "context_files": ["path/to/file1.py", "path/to/file2.py"],
  "streaming": true,
  "max_iterations": 20,
  "image_paths": ["/path/to/image.png"],
  "include_reasoning": false
}
```

**Parameters:**
- `text` (required): The message content
- `conversation_id` (optional): Continue an existing conversation
- `session_id` (optional): Session identity for request scoping and directory binding (takes precedence for binding when both are provided)
- `agent_id` (optional): Route to a specific agent
- `directory` (optional): Working/project directory for scoped tool execution
- `context` (optional): Additional context dictionary
- `context_files` (optional): Files to load as context
- `streaming` (optional): Accepted for compatibility; REST `/chat/message` returns final payloads (use WebSocket endpoint for token streaming)
- `max_iterations` (optional): An explicit reasoning-iteration limit. When
  omitted, Penguin does not impose a local iteration ceiling.
- `image_paths` (optional): List of image paths for vision models
- `include_reasoning` (optional): Include reasoning content in response

**Response:**
```json
{
  "response": "I can help you with Python development in several ways...",
  "action_results": [
    {
      "action": "code_execution",
      "result": "Execution result...",
      "status": "completed"
    }
  ],
  "reasoning": "First, I'll analyze the requirements..."
}
```

**New Features:**
- `agent_id`: Route messages to specific agents for specialized handling
- `include_reasoning`: Capture extended reasoning for reasoning-capable models
- Enhanced streaming with reasoning support
- Improved error handling and response consistency
- Per-agent conversation tracking

**Session Directory Binding and Isolation:**
- Session-to-directory binding is immutable by default. The first valid `directory` bound to a `session_id`/`conversation_id` wins.
- Rebinding the same session to a different directory returns `409 Conflict`.
- Invalid directories return `400 Bad Request`.
- Request execution is context-scoped, so concurrent requests in different repos keep tool/file/command roots isolated.

**Tool Execution Contract:**
- Tools are invoked by the model during chat processing; the web API does not expose a direct “run arbitrary tool by name” chat contract.
- Native provider tool calls are the primary path when supported by the selected provider.
- ActionXML remains a fallback compatibility path and is skipped when native provider tool calls have already executed for the turn.
- Tool arguments and results are persisted as structured metadata where possible, with stable JSON serialization for structured arguments.
- Tool execution is scoped to the session-bound `directory`, and approval-gated tools pause until the approval flow resolves.
- REST responses include completed tool runs in `action_results`; live clients receive corresponding message/tool-part events.

#### WebSocket `/api/v1/chat/stream`

Stream chat responses in real-time with support for reasoning models and multiple agents.

**Authentication note:**
- when web auth is enabled, protected WebSocket routes now enforce authentication during the handshake before `accept()`
- header-based API key or bearer-token auth is supported only for clients that can send auth headers as part of the WebSocket handshake
- native browser `WebSocket(...)` clients cannot attach arbitrary `Authorization` or `X-API-Key` headers, so the example below only works for public routes or routes intentionally exposed via `PENGUIN_PUBLIC_ENDPOINTS`
- query-string API key auth is not supported
- for authenticated connections, use a server-side or Node-based WebSocket client that can set headers, or introduce an authenticated upgrade/ticket flow in front of the browser client

**Connection:**
```javascript
// Works for public or intentionally exposed routes only.
const ws = new WebSocket('ws://127.0.0.1:9000/api/v1/chat/stream');
```

**Send Message:**
```json
{
  "text": "Explain this code",
  "agent_id": "code-expert",
  "conversation_id": "conv_123",
  "session_id": "conv_123",
  "directory": "/absolute/path/to/repo",
  "include_reasoning": true,
  "max_iterations": 20,
  "context_files": ["main.py"],
  "image_paths": ["/path/to/screenshot.png"]
}
```

**WebSocket Events:**
- `start`: Response stream started
- `token`: Individual content tokens (coalesced for performance)
  ```json
  {"event": "token", "data": {"token": "Hello"}}
  ```
- `reasoning`: Reasoning tokens (if `include_reasoning: true`)
  ```json
  {"event": "reasoning", "data": {"token": "Analyzing code structure..."}}
  ```
- `progress`: Iteration progress updates. `max_iterations` is `null` when no
  explicit limit was configured.
  ```json
  {"event": "progress", "data": {"iteration": 2, "max_iterations": 20}}
  ```
- `complete`: Final response with all results
  ```json
  {
    "event": "complete",
    "data": {
      "response": "Complete response text...",
      "action_results": [...],
      "reasoning": "Full reasoning content..."
    }
  }
  ```
- `error`: Error information
  ```json
  {"event": "error", "data": {"message": "Error details"}}
  ```

**Features:**
- Token coalescing for improved UI performance (5-character buffer)
- Separate reasoning token stream for reasoning-capable models
- Progress tracking for multi-iteration processing
- Agent-scoped conversations
- Session-scoped directory binding for per-repo isolation
- Automatic buffer flushing on timeout (100ms)

### Multi-Agent Endpoints

Penguin now supports multi-agent orchestration with per-agent conversations, model configs, and tool defaults.

#### GET `/api/v1/agents`

List all registered agents with their configurations.

**Query Parameters:**
- `simple`: Return simplified agent list (optional, default: false)

**Response:**
```json
[
  {
    "id": "default",
    "persona": null,
    "persona_description": null,
    "model": {
      "model": "openai/gpt-5",
      "provider": "openai",
      "max_output_tokens": 8000,
      "max_context_window_tokens": 399000
    },
    "parent": null,
    "children": ["sub-agent-1"],
    "default_tools": ["file_read", "bash"],
    "active": true,
    "paused": false,
    "is_sub_agent": false
  }
]
```

#### POST `/api/v1/agents`

Supply `parent` to admit a child with a persona, model selection, tool policy
and optional initial task. For a primary agent, omit `parent` and use only
`id`, `system_prompt`, `initial_prompt` and `activate`. Unknown fields fail
validation. The [subagent guide](../tools/subagent-reliability.md) describes
retries and context sharing.

**Request Body:**
```json
{
  "id": "code-reviewer",
  "parent": "default",
  "request_id": "review-change-48",
  "model_config_id": "claude-opus",
  "persona": "code-review-expert",
  "system_prompt": "You are a code review expert...",
  "activate": true,
  "default_tools": ["read_file", "grep_search"],
  "initial_prompt": "Ready to review code"
}
```

**Response excerpt**
```json
{
  "id": "code-reviewer",
  "persona": "code-review-expert",
  "model": {
    "model": "anthropic/claude-opus-20240229",
    "provider": "anthropic"
  },
  "active": true,
  "admission": {
    "agent_id": "code-reviewer",
    "status": "ok",
    "state": "completed",
    "replayed": false
  }
}
```

#### GET `/api/v1/agents/{agent_id}`

Get detailed information about a specific agent.

#### PATCH `/api/v1/agents/{agent_id}`

Update agent state (e.g., pause/resume).

**Request Body:**
```json
{
  "paused": true
}
```

#### DELETE `/api/v1/agents/{agent_id}`

Remove an agent from the registry.

**Query Parameters:**
- `preserve_conversation`: Keep conversation history (default: true)

#### POST `/api/v1/agents/{agent_id}/delegate`

Delegate a task to a specific agent (parent→child delegation pattern).

**Request Body:**
```json
{
  "content": "Review this code for security issues",
  "parent": "default",
  "channel": "code-review",
  "metadata": {"priority": "high"}
}
```

#### GET `/api/v1/agents/{agent_id}/history`

Get conversation history for a specific agent.

**Query Parameters:**
- `include_system`: Include system messages (default: true)
- `limit`: Maximum number of messages

#### GET `/api/v1/agents/{agent_id}/sessions`

List all sessions for a specific agent.

#### GET `/api/v1/agents/{agent_id}/sessions/{session_id}/history`

Get history for a specific agent session.

### Message Routing Endpoints

#### POST `/api/v1/messages`

Send a message to a specific recipient (agent or human).

**Request Body:**
```json
{
  "recipient": "code-reviewer",
  "content": "Please review this PR",
  "message_type": "message",
  "channel": "code-review",
  "metadata": {"pr_id": "123"}
}
```

#### POST `/api/v1/messages/to-agent`

Send a message directly to an agent.

#### POST `/api/v1/messages/to-human`

Send a message to the human user (for agent-initiated communication).

#### POST `/api/v1/messages/human-reply`

Send a human reply to a specific agent.

### WebSocket Event Stream

#### WebSocket `/api/v1/events/ws`

Stream real-time events from agents and system with filtering.

**Query Parameters:**
- `agent_id`: Filter by agent ID (optional)
- `message_type`: Filter by message type (message|action|status)
- `channel`: Filter by channel (optional)
- `include_ui`: Include UI events (default: true)
- `include_bus`: Include MessageBus events (default: true)

**Event Types:**
- `bus.message`: MessageBus protocol messages
- `message`: User/assistant messages
- `stream_chunk`: Streaming response chunks
- `human_message`: Messages to human user

#### WebSocket `/api/v1/ws/messages`

Alias of `/api/v1/events/ws` for message streaming (backward compatibility).

### Telemetry Endpoints

#### GET `/api/v1/telemetry`

Get comprehensive telemetry summary including per-agent token usage.

**Response:**
```json
{
  "agents": {
    "default": {
      "messages_sent": 42,
      "tasks_completed": 5
    }
  },
  "tokens": {
    "total": {"prompt": 15000, "completion": 8000},
    "per_agent": {
      "default": {"prompt": 12000, "completion": 6000},
      "code-reviewer": {"prompt": 3000, "completion": 2000}
    }
  },
  "uptime_seconds": 3600
}
```

#### WebSocket `/api/v1/ws/telemetry`

Stream telemetry updates in real-time.

**Query Parameters:**
- `agent_id`: Filter by agent ID (optional)
- `interval`: Update interval in seconds (default: 2)

### Multi-Agent Coordinator Endpoints

The coordinator provides role-based routing and workflow orchestration across agents.

#### POST `/api/v1/coord/send-role`

Send a message to all agents with a specific role.

**Request Body:**
```json
{
  "role": "code-reviewer",
  "content": "Review the latest commit",
  "message_type": "message"
}
```

#### POST `/api/v1/coord/broadcast`

Broadcast a message to multiple roles simultaneously.

**Request Body:**
```json
{
  "roles": ["code-reviewer", "tester"],
  "content": "New PR ready for review",
  "message_type": "message"
}
```

#### POST `/api/v1/coord/rr-workflow`

Execute a round-robin workflow across agents with a specific role.

**Request Body:**
```json
{
  "role": "worker",
  "prompts": [
    "Process task 1",
    "Process task 2",
    "Process task 3"
  ]
}
```

#### POST `/api/v1/coord/role-chain`

Execute a sequential workflow across different roles.

**Request Body:**
```json
{
  "roles": ["analyzer", "implementer", "tester"],
  "content": "Implement feature X with full testing"
}
```

#### POST `/api/v1/agents/{agent_id}/register`

Register an existing agent with a coordinator role.

**Request Body:**
```json
{
  "role": "code-reviewer"
}
```

### GitHub Integration Endpoints

#### POST `/api/v1/integrations/github/webhook`

The endpoint requires `GITHUB_WEBHOOK_SECRET`, a valid SHA-256 signature over
the exact request bytes, and `X-GitHub-Delivery`. Set `GITHUB_REPOSITORY` to
one owner and repository before enabling commands. Optional installation and
numeric repository restrictions are described in the
[GitHub configuration guide](../usage/github_contributions.md#webhook-commands).

Only a new human `issue_comment` starting with `@Penguin` or an explicitly
enabled review of a new pull request head can request work. Other signed events
are acknowledged without running commands. Pending commands are checked against
current GitHub permissions before any model call and again before posting.

| HTTP status | Meaning |
| --- | --- |
| 200 | Ping or ignored event |
| 202 | Durable admission, with authorization and execution pending |
| 400 / 401 / 403 | Invalid body or ID, signature failure, or wrong repository or actor |
| 409 | The delivery or underlying comment or revision was already admitted |
| 413 | Request exceeds the 2 MiB limit |
| 503 | No active worker, admission capacity exhausted, or storage unavailable |

A failed admission leaves the event available for redelivery. An admitted command
has a durable identity across restarts. The worker does not retry an ambiguous
write by sending a second comment.

### Conversation Endpoints

#### GET `/api/v1/conversations`

List all available conversations.

#### GET `/api/v1/conversations/{conversation_id}`

Retrieve a specific conversation by ID.

#### GET `/api/v1/conversations/{conversation_id}/history`

Get the message history for a specific conversation.

**Query Parameters:**
- `include_system`: Include system messages (default: true)
- `limit`: Maximum number of messages
- `agent_id`: Filter by agent ID (optional)
- `channel`: Filter by channel (optional)
- `message_type`: Filter by message type (optional)

#### POST `/api/v1/conversations/create`

Create a new conversation.

### Project Management

#### POST `/api/v1/projects/create`

Create a new project.

**Request Body:**
```json
{
  "name": "My New Project",
  "description": "Optional project description"
}
```

#### POST `/api/v1/tasks/execute`

Execute a task in the background.

**Request Body:**
```json
{
  "name": "Task name",
  "description": "Task description",
  "continuous": false,
  "time_limit": 30
}
```

### Utility Endpoints

#### GET `/api/v1/token-usage`

Get token/context-window usage telemetry.

Without query parameters, this endpoint returns runtime/global core telemetry and
sets `usage.scope` to `"runtime"`. Runtime usage is useful for process-level
diagnostics, but clients must not treat it as proof that a specific transcript
was trimmed.

For transcript-aware UI, request a session-scoped payload:

```bash
curl "http://127.0.0.1:9000/api/v1/token-usage?session_id=sess_abc"
```

Equivalent session route:

```bash
curl "http://127.0.0.1:9000/api/v1/sessions/sess_abc/token-usage"
```

**Query Parameters:**
- `session_id` (optional): Session to inspect. When present, Penguin never
  silently falls back to runtime/global usage.
- `conversation_id` (optional): Conversation identifier to echo in the scoped
  response. Used as the lookup id when `session_id` is omitted.
- `agent_id` (optional): Filter scoped session usage by `Message.agent_id`.
  If the agent is not represented in the session, the endpoint returns `404`
  instead of returning whole-session totals.

**Session-scoped response:**

```json
{
  "usage": {
    "scope": "session",
    "session_id": "sess_abc",
    "conversation_id": "sess_abc",
    "current_total_tokens": 12345,
    "max_context_window_tokens": 200000,
    "available_tokens": 187655,
    "percentage": 6.17,
    "categories": {
      "SYSTEM": 12000,
      "DIALOG": 345,
      "SYSTEM_OUTPUT": 0
    },
    "truncations": {
      "total_truncations": 0,
      "messages_removed": 0,
      "tokens_freed": 0,
      "by_category": {},
      "recent_events": []
    }
  }
}
```

Missing scoped lookups return `404` with `usage.scope`/`detail.scope` set to
`"missing"`. Consumers such as Link should render transcript-specific context
horizon lines only when `usage.scope == "session"`.

#### GET `/api/v1/sessions/{session_id}/token-usage`

Session-scoped alias for `/api/v1/token-usage?session_id=...`. It accepts the
same optional `conversation_id` and `agent_id` query parameters and has the same
404 behavior for missing sessions or missing agent scopes.

#### GET `/api/v1/context-files`

List all available context files.

#### POST `/api/v1/context-files/load`

Load a context file into the current conversation.

**Request Body:**
```json
{
  "file_path": "path/to/context/file.md"
}
```

### Checkpoint Management

Penguin now supports conversation checkpointing for branching and rollback functionality.

#### POST `/api/v1/checkpoints/create`

Create a manual checkpoint of the current conversation state.

**Request Body:**
```json
{
  "name": "Before refactoring",
  "description": "Checkpoint before starting code refactoring"
}
```

**Response:**
```json
{
  "checkpoint_id": "ckpt_abc123",
  "status": "created",
  "name": "Before refactoring",
  "description": "Checkpoint before starting code refactoring"
}
```

#### GET `/api/v1/checkpoints`

List available checkpoints with optional filtering.

**Query Parameters:**
- `session_id`: Filter by session ID (optional)
- `limit`: Maximum number of checkpoints (default: 50)

**Response:**
```json
{
  "checkpoints": [
    {
      "id": "ckpt_abc123",
      "name": "Before refactoring",
      "description": "Checkpoint before starting code refactoring",
      "created_at": "2024-01-01T10:00:00Z",
      "type": "manual",
      "session_id": "session_xyz"
    }
  ]
}
```

#### POST `/api/v1/checkpoints/{checkpoint_id}/rollback`

Rollback conversation to a specific checkpoint.

**Response:**
```json
{
  "status": "success",
  "checkpoint_id": "ckpt_abc123",
  "message": "Successfully rolled back to checkpoint ckpt_abc123"
}
```

#### POST `/api/v1/checkpoints/{checkpoint_id}/branch`

Create a new conversation branch from a checkpoint.

**Request Body:**
```json
{
  "name": "Alternative approach",
  "description": "Exploring different solution path"
}
```

**Response:**
```json
{
  "branch_id": "conv_branch_xyz",
  "source_checkpoint_id": "ckpt_abc123",
  "status": "created",
  "name": "Alternative approach",
  "description": "Exploring different solution path"
}
```

#### GET `/api/v1/checkpoints/stats`

Get statistics about the checkpointing system.

**Response:**
```json
{
  "enabled": true,
  "total_checkpoints": 25,
  "auto_checkpoints": 20,
  "manual_checkpoints": 4,
  "branch_checkpoints": 1,
  "config": {
    "frequency": 1,
    "retention_hours": 24,
    "max_age_days": 30
  }
}
```

#### POST `/api/v1/checkpoints/cleanup`

Clean up old checkpoints according to retention policy.

**Response:**
```json
{
  "status": "completed",
  "cleaned_count": 5,
  "message": "Cleaned up 5 old checkpoints"
}
```

### Model Management

Penguin supports runtime model switching and model discovery.

#### GET `/api/v1/models`

List all available models from configuration.

**Response:**
```json
{
  "models": [
    {
      "id": "claude-3-sonnet",
      "name": "anthropic/claude-3-sonnet-20240229",
      "provider": "anthropic",
      "vision_enabled": true,
      "max_output_tokens": 4000,
      "current": true
    },
    {
      "id": "gpt-4",
      "name": "openai/gpt-4",
      "provider": "openai",
      "vision_enabled": false,
      "max_output_tokens": 8000,
      "current": false
    }
  ]
}
```

#### POST `/api/v1/models/load`

Switch to a different model at runtime.

**Request Body:**
```json
{
  "model_id": "gpt-4"
}
```

**Response:**
```json
{
  "status": "success",
  "model_id": "gpt-4",
  "current_model": "openai/gpt-4",
  "message": "Successfully loaded model: gpt-4"
}
```

#### GET `/api/v1/models/current`

Get information about the currently loaded model.

**Response:**
```json
{
  "model": "anthropic/claude-3-sonnet-20240229",
  "provider": "anthropic",
  "client_preference": "native",
  "max_output_tokens": 4000,
  "temperature": 0.7,
  "streaming_enabled": true,
  "vision_enabled": true
}
```

#### GET `/api/v1/models/discover`

Discover available models from OpenRouter catalogue (requires `OPENROUTER_API_KEY`).

**Response:**
```json
{
  "models": [
    {
      "id": "anthropic/claude-3-opus-20240229",
      "name": "Claude 3 Opus",
      "provider": "anthropic",
      "context_length": 200000,
      "max_output_tokens": 4096,
      "pricing": {
        "prompt": "0.000015",
        "completion": "0.000075"
      }
    },
    {
      "id": "openai/gpt-4-turbo",
      "name": "GPT-4 Turbo",
      "provider": "openai",
      "context_length": 128000,
      "max_output_tokens": 4096,
      "pricing": {
        "prompt": "0.00001",
        "completion": "0.00003"
      }
    }
  ]
}
```

**Configuration:**
Set environment variables for attribution:
```bash
OPENROUTER_API_KEY=your-key
OPENROUTER_SITE_URL=https://your-app.com  # Optional
OPENROUTER_SITE_TITLE=YourAppName  # Optional
```

### Enhanced Task Execution

#### POST `/api/v1/tasks/execute-sync`

Execute a task synchronously using the Engine layer with enhanced error handling.

**Request Body:**
```json
{
  "name": "Create API endpoint",
  "description": "Create a REST API endpoint for user management",
  "continuous": false,
  "time_limit": 300
}
```

**Response:**
```json
{
  "status": "completed",
  "response": "I've created a REST API endpoint for user management...",
  "iterations": 3,
  "execution_time": 45.2,
  "action_results": [
    {
      "action": "file_creation",
      "result": "Created api/users.py",
      "status": "completed"
    }
  ],
  "task_metadata": {
    "name": "Create API endpoint",
    "continuous": false
  }
}
```

#### WebSocket `/api/v1/tasks/stream`

Stream task execution events in real-time for long-running tasks.

**WebSocket Events:**
- `start`: Task execution started
- `progress`: Progress updates during execution
- `action`: Individual action execution results
- `complete`: Task completed successfully
- `error`: Error occurred during execution

### Runtime Configuration Management

Penguin provides runtime configuration management for dynamically adjusting project and workspace roots without restarting the server.

#### GET `/api/v1/system/config`

Get the current runtime configuration.

**Response:**
```json
{
  "status": "success",
  "config": {
    "project_root": "/Users/username/my-project",
    "workspace_root": "/Users/username/penguin_workspace",
    "execution_mode": "project",
    "active_root": "/Users/username/my-project"
  }
}
```

**Configuration Fields:**
- `project_root`: The current project directory (typically a git repository)
- `workspace_root`: The Penguin workspace directory (for notes, conversations, memory)
- `execution_mode`: Current execution mode (`project` or `workspace`)
- `active_root`: The currently active root based on execution mode

#### POST `/api/v1/system/config/project-root`

Dynamically change the project root directory at runtime.

**Request Body:**
```json
{
  "path": "/Users/username/new-project"
}
```

**Response:**
```json
{
  "status": "success",
  "message": "Project root set to /Users/username/new-project",
  "path": "/Users/username/new-project",
  "active_root": "/Users/username/new-project"
}
```

**Features:**
- Validates that the path exists and is a directory
- Updates all subscribed components (ToolManager, FileMap, etc.)
- Changes take effect immediately without server restart
- Preserves workspace root and other settings

**Error Responses:**
- `400`: Path does not exist or is not a directory
- `500`: Internal error during configuration update

#### POST `/api/v1/system/config/workspace-root`

Dynamically change the workspace root directory at runtime.

**Request Body:**
```json
{
  "path": "/Users/username/custom-workspace"
}
```

**Response:**
```json
{
  "status": "success",
  "message": "Workspace root set to /Users/username/custom-workspace",
  "path": "/Users/username/custom-workspace",
  "active_root": "/Users/username/custom-workspace"
}
```

**Use Cases:**
- Switch between different workspace directories
- Point to shared team workspaces
- Temporarily work in an isolated environment

#### POST `/api/v1/system/config/execution-mode`

Switch between project and workspace execution modes.

**Request Body:**
```json
{
  "path": "workspace"
}
```

**Valid Modes:**
- `project`: File operations target the project root
- `workspace`: File operations target the workspace root

**Response:**
```json
{
  "status": "success",
  "message": "Execution mode set to workspace: /Users/username/penguin_workspace",
  "execution_mode": "workspace",
  "active_root": "/Users/username/penguin_workspace"
}
```

**Behavior:**
- `project` mode: Tools operate in your code repository
- `workspace` mode: Tools operate in the Penguin workspace (isolated from project)
- Active root updates automatically based on mode
- File operations respect the selected mode immediately

**Error Responses:**
- `400`: Invalid mode (must be 'project' or 'workspace')

#### Architecture: Observer Pattern

The runtime configuration system uses an observer pattern for clean component synchronization:

```mermaid
%%{init: {'theme': 'neutral', 'flowchart': {'useMaxWidth': false, 'htmlLabels': true}}}%%
flowchart TD
    API[API Endpoint] -->|set_project_root| RC[RuntimeConfig]
    RC -->|notify observers| TM[ToolManager]
    RC -->|notify observers| FM[FileMap]
    RC -->|notify observers| Other[Other Components]
    
    TM -->|update| FileRoot[Active File Root]
    TM -->|refresh| FileMapData[File Map Cache]
    TM -->|update| NotebookExec[Notebook Executor]
    
    style RC fill:#f9f,stroke:#333,stroke-width:2px
    style API fill:#bbf,stroke:#333,stroke-width:1px
    style TM fill:#bfb,stroke:#333,stroke-width:1px
```

**Benefits:**
- **Immediate Updates**: Changes propagate to all components instantly
- **No Restart Required**: Server continues running without interruption
- **Type-Safe**: Validation ensures configuration integrity
- **Observable**: Components can react to configuration changes autonomously

#### Example: Switching Projects

```python
import requests

base_url = "http://127.0.0.1:9000"

# Get current configuration
response = requests.get(f"{base_url}/api/v1/system/config")
print(response.json())

# Switch to a different project
response = requests.post(
    f"{base_url}/api/v1/system/config/project-root",
    json={"path": "/Users/username/other-project"}
)
print(response.json())

# Switch execution mode to project
response = requests.post(
    f"{base_url}/api/v1/system/config/execution-mode",
    json={"path": "project"}
)
print(response.json())
```

#### Environment Variables (Initial Configuration)

While runtime endpoints allow dynamic changes, you can set initial values via environment variables:

```bash
# Set initial project root
PENGUIN_PROJECT_ROOT=/path/to/project

# Set initial workspace root
PENGUIN_WORKSPACE=/path/to/workspace

# Set initial execution mode
PENGUIN_WRITE_ROOT=project  # or 'workspace'
```

These environment variables are read at server startup and can be overridden at runtime via the API.

### System Diagnostics

#### GET `/api/v1/system/info`

Get comprehensive system information including component status.

**Response:**
```json
{
  "penguin_version": "0.4.0",
  "engine_available": true,
  "checkpoints_enabled": true,
  "current_model": {
    "model": "anthropic/claude-3-sonnet-20240229",
    "provider": "anthropic",
    "streaming_enabled": true,
    "vision_enabled": true
  },
  "conversation_manager": {
    "active": true,
    "current_session_id": "session_xyz",
    "total_messages": 42
  },
  "tool_manager": {
    "active": true,
    "total_tools": 15
  },
  "memory_provider": {
    "initialized": true,
    "provider_type": "LanceProvider"
  }
}
```

#### GET `/api/v1/system/status`

Get current system status and runtime information.

**Response:**
```json
{
  "status": "active",
  "runmode_status": "RunMode idle.",
  "continuous_mode": false,
  "streaming_active": false,
  "token_usage": {
    "total": {"input": 1500, "output": 800},
    "session": {"input": 300, "output": 150}
  },
  "timestamp": "2024-01-01T12:00:00Z",
  "initialization": {
    "core_initialized": true,
    "fast_startup_enabled": true
  }
}
```

### Enhanced Capabilities Discovery

#### GET `/api/v1/capabilities`

Get comprehensive model and system capabilities.

**Response:**
```json
{
  "capabilities": {
    "vision_enabled": true,
    "streaming_enabled": true,
    "checkpoint_management": true,
    "model_switching": true,
    "file_upload": true,
    "websocket_support": true,
    "task_execution": true,
    "run_mode": true,
    "multi_modal": true,
    "context_files": true
  },
  "current_model": {
    "model": "anthropic/claude-3-sonnet-20240229",
    "provider": "anthropic",
    "vision_enabled": true
  },
  "api_version": "v1",
  "penguin_version": "0.4.0"
}
```

### Security & Permissions

The web server now has active auth controls instead of relying entirely on network trust.

**Current behavior:**
- protected HTTP routes can require API-key or JWT authentication
- protected WebSocket routes require explicit auth checks before connection acceptance
- query-parameter API keys are not accepted
- additional unauthenticated routes can be exposed intentionally with `PENGUIN_PUBLIC_ENDPOINTS`

**Default public routes include:**
- `/`
- `/api/docs`
- `/api/redoc`
- `/api/openapi.json`
- `/api/v1/health`
- `/static/...`

**GitHub webhook note:**
When global auth is enabled, GitHub webhook delivery usually requires either:
- exposing `/api/v1/integrations/github/webhook` through `PENGUIN_PUBLIC_ENDPOINTS`, or
- placing Penguin behind a relay/gateway that handles the trust boundary

GitHub will not send Penguin API keys on webhook delivery.

Penguin provides security endpoints for managing permissions, approvals, and audit logs.

:::note Migration Status
The security and approval endpoints are currently implemented in `penguin/api/routes.py` and are being migrated to `penguin/web/routes.py`. See `context/architecture/api-routes-audit.md` for the full migration plan. Both router files are functional, but `web/routes.py` is the primary active file.
:::

#### GET `/api/v1/security/audit`

Get recent permission audit log entries.

**Query Parameters:**
- `limit`: Maximum entries to return (1-1000, default: 100)
- `result`: Filter by result (`allow`, `ask`, `deny`)
- `category`: Filter by category (`filesystem`, `process`, `network`, `git`, `memory`)
- `agent_id`: Filter by agent ID

**Response:**
```json
{
  "entries": [
    {
      "id": "audit_abc123",
      "timestamp": "2024-01-01T12:00:00Z",
      "operation": "filesystem.write",
      "resource": "/path/to/file.py",
      "result": "allow",
      "reason": "Within workspace boundary",
      "policy": "workspace-boundary",
      "agent_id": "default",
      "tool_name": "write_file"
    }
  ],
  "total": 42,
  "filters": {
    "limit": 100,
    "result": null,
    "category": null,
    "agent_id": null
  }
}
```

#### GET `/api/v1/security/audit/stats`

Get audit statistics summary.

**Response:**
```json
{
  "total": 1250,
  "by_result": {
    "allow": 1180,
    "ask": 45,
    "deny": 25
  },
  "by_category": {
    "filesystem": 890,
    "process": 200,
    "network": 100,
    "git": 60
  }
}
```

#### GET `/api/v1/approvals`

List pending approval requests.

**Response:**
```json
{
  "pending": [
    {
      "id": "apr_xyz789",
      "tool_name": "bash",
      "operation": "process.execute",
      "resource": "rm -rf ./build",
      "reason": "Destructive command requires approval",
      "session_id": "sess_abc",
      "created_at": "2024-01-01T12:00:00Z",
      "expires_at": "2024-01-01T12:05:00Z"
    }
  ]
}
```

#### POST `/api/v1/approvals/{request_id}/approve`

Approve a pending permission request.

**Request Body:**
```json
{
  "scope": "session",
  "session_id": "session_20261119_101500_ab12cd34"
}
```

`session_id` is the session the reply comes from. See
[Session ownership](#session-ownership-of-replies).

Use `once` for a single call. Choose `session` to remember the same tool,
operation and literal target for the current session and agent policy. Only
`pattern` accepts a glob and requires a non-empty `pattern` field. Without
a session the manager grants only the current call.

A successful reply includes the actual scope in the returned request. This
example shows the relevant fields.

```json
{
  "success": true,
  "message": "Request approved with scope 'session'",
  "request": {
    "id": "apr_xyz789",
    "status": "approved",
    "resolution_scope": "session"
  }
}
```

#### POST `/api/v1/approvals/{request_id}/deny`

Deny a pending permission request. An optional `message` is visible to
resolution listeners.

```json
{
  "session_id": "session_20261119_101500_ab12cd34",
  "message": "Keep this file unchanged."
}
```

A successful reply includes `success: true`, `message: "Request denied"`
and the resolved request with `status: "denied"`.

#### POST `/api/v1/permission/{request_id}/reply`

The OpenCode-compatible route also accepts `/permission/{request_id}/reply`.
The `reply` values `once`, `always` and `reject` map to a single grant, a
literal session grant and a denial respectively. A successful reply returns
JSON `true`.

```json
{
  "reply": "always",
  "sessionID": "session_20261119_101500_ab12cd34"
}
```

#### Session ownership of replies

Use the credential that raised the prompt. Authentication scopes pending
requests, approval details, approval events, remembered grants and local
full-access settings. Browser sessions inherit their original API key or
startup token. **Sign in once after upgrading** to replace cookies that lack
a verified credential binding. Removing the source credential from the active
configuration invalidates its cookie. A rotated bearer token has a new scope.
Clients sharing a credential also share an approval identity. Disabling web
authentication places ordinary local callers in one shared scope.

Set `PENGUIN_SESSION_SECRET` in the server process for deployments with
multiple workers or persistent browser cookies. Otherwise Penguin uses
`PENGUIN_JWT_SECRET` when configured. Without either secret, cookies expire
on process restart. Sign in again with the same API key to reach that
credential's saved records. A generated startup token changes at restart.

The fallback identity key lives in `private/credential-owner.key` beside
the user configuration. Protect the profile with user-only access. This file
contains random bytes and cannot sign a login. Keep the identity key with
private backups of the corresponding records. Losing or rotating the key,
changing the configured signing secret or switching credentials changes
which records are visible. Damaged or redirected key storage blocks access.
Pending approvals and in-memory grants still expire with the process.
Set web authentication, signing and service credentials in the server
environment. Penguin ignores these settings in automatically loaded `.env`
files.

Send the session ID as `session_id`, `sessionID` or the
`X-Penguin-Session-Id` header. All supplied non-empty values must agree.
The same rules apply on all three reply endpoints.

| HTTP status | Meaning |
| --- | --- |
| `400` | Invalid decision, missing pattern or missing required session |
| `403` | Conflicting session claims or a session different from the prompt |
| `404` | Unknown request or a request owned by another credential |
| `409` | A retained request has already been resolved or expired |

Set `PENGUIN_PERMISSION_REPLY_REQUIRE_SESSION=true` to reject missing IDs on
session-bound prompts. The compatibility default still accepts an omitted ID
from the same owner. Switching the default waits for confirmation that Link
sends a session ID on every reply. The dedicated Link execution credential
cannot resolve interactive approvals. Delegated Link executions are isolated
from one another and from local clients, even when general web auth is off.

#### POST `/api/v1/approvals/pre-approve`

Pre-approve an operation pattern for a session.

**Request Body:**
```json
{
  "operation": "filesystem.delete",
  "pattern": "./build/*",
  "session_id": "sess_abc"
}
```

**Response:**
```json
{
  "status": "pre-approved",
  "operation": "filesystem.delete",
  "pattern": "./build/*"
}
```

#### Approval events

Subscribe to `GET /api/v1/events/sse` using the credential for the HTTP or
WebSocket chat. The `permission.asked` event carries an `id`, `sessionID`,
`permission`, `patterns` and `metadata`. The terminal `permission.replied`
event carries `requestID`, `sessionID` and `reply`. A denial or timeout
produces `reject`. Reconnect clients can use `GET /api/v1/permission` to
refresh pending prompts after a replay gap. Events whose owner can no longer
be verified are omitted.

### File Upload and Multi-Modal Support

#### POST `/api/v1/upload`

**Security notes:**
- this endpoint is currently restricted to image uploads
- empty uploads are rejected
- server-side size enforcement is controlled by `PENGUIN_MAX_UPLOAD_BYTES`
- partially written files are removed if validation fails

Upload files (primarily images) for use in conversations.

**Request Body:** (multipart/form-data)
- `file`: The file to upload

**Response:**
```json
{
  "path": "/workspace/uploads/abc123.png",
  "filename": "image.png",
  "content_type": "image/png"
}
```

## Web Interface

Penguin includes a simple web-based chat interface for interacting with the assistant directly in the browser.

```mermaid
%%{init: {'theme': 'neutral', 'sequenceDiagram': {'useMaxWidth': false, 'mirrorActors': false}}}%%
sequenceDiagram
    participant User
    participant Browser
    participant Server
    participant Core
    
    User->>Browser: Opens Penguin Web UI
    Browser->>Server: GET /
    Server->>Browser: Return index.html
    
    Browser->>Server: GET /api/v1/conversations
    Server->>Core: list_conversations()
    Core->>Server: Conversation list
    Server->>Browser: Conversation data
    
    Note over Browser: Display conversation list
    
    User->>Browser: Enters message
    Browser->>Server: POST /api/v1/chat/message
    Server->>Core: process_message()
    Core->>Server: Response data
    Server->>Browser: JSON response
    Browser->>User: Display formatted response
```

### Web UI Features

The browser interface provides a simple chat experience with:

- Conversation history management
- Markdown rendering for formatted responses
- Code syntax highlighting
- Real-time updates
- Conversation switching and creation

## PenguinAPI - Programmatic Access

The `PenguinAPI` class provides a Python interface for embedding Penguin in other applications:

```python
from penguin.web import PenguinAPI

# Create API instance (reuses or creates core)
api = PenguinAPI()

# Send a message with streaming
response = await api.chat(
    message="Help me debug this function",
    agent_id="code-expert",
    streaming=True,
    include_reasoning=True,
    on_chunk=lambda chunk, msg_type: print(f"[{msg_type}] {chunk}")
)

print(response["assistant_response"])
print(response["reasoning"])

# Stream responses
async for msg_type, chunk in api.stream_chat(
    message="Explain this code",
    agent_id="code-expert"
):
    print(f"[{msg_type}] {chunk}", end="")

# Manage conversations
conversation_id = await api.create_conversation(name="Debug Session")
conversations = await api.list_conversations()
history = await api.get_conversation_history(conversation_id)

# Execute tasks via the Engine-backed runtime
result = await api.run_task(
    task_description="Implement user authentication",
    max_iterations=10,
    project_id="my-project"
)
```

### Key Features

- **Async/Await Support**: Full async support for non-blocking operations
- **Streaming Callbacks**: Real-time token streaming with `on_chunk` callback
- **Agent Routing**: Direct messages to specific agents via `agent_id`
- **Reasoning Support**: Capture extended reasoning with `include_reasoning`
- **Conversation Management**: Create, list, and manage conversation history
- **Task Execution**: High-level task execution via the Engine-backed runtime
- **Health Monitoring**: Check system health and component status

## Integration with Core Components

The API server integrates with Penguin's core components through a reusable `PenguinCore` instance. The web app currently builds the Config-derived `APIClient` and `ToolManager`, then constructs `PenguinCore`. Keep this layer focused on wiring; HTTP payload shaping and provider/auth behavior belong in `penguin.web.services.*`.

```python
def _create_core() -> PenguinCore:
    """Create a new PenguinCore instance for the web runtime."""
    config_obj = Config.load_config()
    model_config = config_obj.model_config
    api_client = APIClient(model_config=model_config)
    tool_manager = ToolManager(config_obj.to_dict(), log_error)

    core = PenguinCore(
        config=config_obj,
        api_client=api_client,
        tool_manager=tool_manager,
        model_config=model_config,
    )
    return core
```

This integration ensures:

1. **ModelConfig/APIClient**: Configure provider behavior with streaming and reasoning support.
2. **ToolManager**: Executes tools with lazy loading and fast startup.
3. **PenguinCore**: Exposes compatibility methods used by routes and services.
4. **ConversationManager**: Manages per-agent sessions with checkpointing.
5. **Engine**: Owns reasoning, tool execution, MessageBus routing, and task loops.
6. **Web services**: Keep HTTP payload shaping and provider/auth service behavior out of routes and out of `core.py`.
7. **Runtime events**: Normalize public live-event payloads through
   `penguin.system.runtime_events`; durable SSE replay is handled by
   `penguin.system.runtime_event_ledger` and `penguin.web.sse_events`.

## Concurrency Isolation Audit (Recommended)

For substantial web/runtime changes, run a focused isolation audit before calling a deployment production-safe:

1. Verify request-dependent state (`session_id`, `conversation_id`, `agent_id`, `directory`) is context-scoped and not stored in shared mutable globals.
2. Verify concurrent requests against different repos do not cross-write files or leak tool cwd roots.
3. Verify event payloads (`message.*`, `tool.*`, stream events) preserve the correct scoped session/conversation IDs.
4. Verify fallback paths (non-Engine or legacy paths) either keep equivalent isolation guarantees or are explicitly documented.
5. Re-run targeted multi-session tests with parallel chat/tool workloads before release.

## Running the Server

### Command Line

Start the server using the CLI:

```bash
# Using the penguin-web command
penguin-web

# Or using Python module
uv run python -m penguin.web.server
```

### Programmatic Startup

Start the server from Python code:

```python
from penguin.web import start_server

# Start with custom settings
start_server(
    host="0.0.0.0",
    port=9000,
    debug=False  # Enable auto-reload in development
)
```

### Environment Variables

Configure the `penguin-web` entrypoint via environment variables:

```bash
# Server settings
HOST=0.0.0.0
PORT=9000
DEBUG=false

# CORS configuration
PENGUIN_CORS_ORIGINS=http://localhost:3000,https://myapp.com

# GitHub webhook integration
GITHUB_WEBHOOK_SECRET=your-secret
GITHUB_APP_ID=123456
GITHUB_APP_PRIVATE_KEY_PATH=/path/to/key.pem

# Model configuration
OPENROUTER_API_KEY=your-key  # For model discovery
```

### Access Points

By default, the server runs on port 9000 and provides:

- **Web UI**: http://127.0.0.1:9000/
- **API Documentation (Swagger)**: http://127.0.0.1:9000/api/docs
- **API Documentation (ReDoc)**: http://127.0.0.1:9000/api/redoc
- **GitHub Webhook**: http://127.0.0.1:9000/api/v1/integrations/github/webhook
- **WebSocket Events**: ws://127.0.0.1:9000/api/v1/events/ws
- **WebSocket Chat**: ws://127.0.0.1:9000/api/v1/chat/stream

## API Documentation

FastAPI automatically generates OpenAPI documentation for all endpoints, available at:
- Swagger UI: http://127.0.0.1:9000/api/docs
- ReDoc: http://127.0.0.1:9000/api/redoc
