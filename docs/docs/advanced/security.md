---
sidebar_position: 6
---

# Security & Permissions

Penguin includes a comprehensive permission and policy engine that controls what operations the AI agent can perform. This system provides granular control over file system access, process execution, network operations, and more.

## Overview

The security system operates on three core principles:

1. **Defense in Depth**: Multiple layers of checks (mode → policy → path validation)
2. **Least Privilege**: Agents start with minimal permissions and can be granted more
3. **Transparent Auditing**: All permission decisions are logged for debugging and compliance

```mermaid
%%{init: {'theme': 'neutral', 'flowchart': {'useMaxWidth': false}}}%%
flowchart TD
    Tool[Tool Request] --> Enforcer[Permission Enforcer]
    Enforcer --> Mode{Security Mode}
    Mode -->|read_only| ReadCheck[Read-only Operations]
    Mode -->|workspace| WorkspaceCheck[Workspace Boundary]
    Mode -->|full| FullCheck[Minimal Restrictions]
    
    ReadCheck --> Policy[Policy Engine]
    WorkspaceCheck --> Policy
    FullCheck --> Policy
    
    Policy --> Result{Result}
    Result -->|ALLOW| Execute[Execute Tool]
    Result -->|ASK| Approval[Approval Flow]
    Result -->|DENY| Block[Block Operation]
    
    Approval -->|Approved| Execute
    Approval -->|Denied| Block
    
    Execute --> Audit[Audit Log]
    Block --> Audit
```

## Security Modes

Penguin supports three security modes that provide different levels of access:

### `read_only` Mode
The most restrictive mode. The agent can only read files and cannot modify the file system.

**Allowed operations:**
- `filesystem.read` - Read file contents
- `filesystem.list` - List directory contents
- `memory.*` - All memory operations

**Blocked operations:**
- All write, delete, and execute operations
- Git operations (except read-only ones)
- Network requests

### `workspace` Mode (Default)

Local tools can read ordinary files outside the workspace unless a request
scope or agent policy limits the accessible roots. Writes generally stay
inside the workspace and project. Outside writes and deletions can require
approval. The workspace policy blocks writes to protected system paths.

### `full` Mode

Use this mode only in a trusted environment. It relaxes workspace boundaries,
including the default system-write boundary. Explicit path denials, built-in
sensitive file protections, agent rules and request-specific restrictions still
apply to structured file tools.

## Configuration

### Basic Configuration

Add security settings to your `config.yml`:

```yaml
security:
  # Security mode: read_only, workspace, or full
  mode: workspace
  
  # Additional allowed paths (beyond workspace/project)
  allowed_paths:
    - /path/to/shared/resources
    - ~/Documents/reference
  
  # Explicitly denied paths (overrides allowed)
  denied_paths:
    - ~/.ssh
    - ~/.aws
    - /etc
    - /usr
  
  # Operations that always require user approval
  require_approval:
    - filesystem.delete
    - git.push
    - git.force
```

### Environment Variables

Permission checks start enabled. To opt out for a trusted process, set
`PENGUIN_YOLO=true` in the launching environment. YAML `security.enabled: false`
and automatically loaded `.env` files cannot disable checks. Project files
may request read-only mode, add denied paths and require extra approvals.
Configure additional allowed paths or broader modes in your user settings.

Use your user configuration to enable diagnostics and select a log path.
Project settings can turn diagnostics off. Automatically loaded `.env`
files cannot redirect the credential stores, authentication cache, runtime
event ledger, web logs, or executable and cache paths used by the TUI.
Set those overrides in the launching environment.

```bash
# Starts a local runtime with permission checks disabled. Use with caution.
PENGUIN_YOLO=true uv run penguin-web
```

> Note: `security.mode` itself is set from the YAML `security:` block or
> changed at runtime via the API / `RuntimeConfig` — there is no
> `PENGUIN_SECURITY_MODE` environment variable.

### Runtime Configuration

The Web API and `RuntimeConfig` can change the mode or restore checks after
a YOLO startup. Attempts to disable checks through either endpoint return
HTTP 400. A rejected update leaves the previous mode in effect.

```bash
# Via API
curl -X PATCH http://127.0.0.1:9000/api/v1/security/config \
  -H "Content-Type: application/json" \
  -d '{"mode": "read_only"}'

# Restore permission checks
curl -X POST "http://127.0.0.1:9000/api/v1/security/yolo?enable=false"

# Read current security config
curl http://127.0.0.1:9000/api/v1/security/config
```

The `/config` slash command persists configuration keys (e.g.
`/config set security.mode read_only`), but there is no `/config runtime`
subcommand — security changes take effect immediately via the API endpoints
above, or after a restart for YAML changes.

## Operation Taxonomy

The permission system uses a standardized operation taxonomy:

| Category | Operations | Description |
|----------|-----------|-------------|
| `filesystem` | `read`, `write`, `delete`, `list`, `create_dir` | File system operations |
| `process` | `execute`, `background`, `kill` | Process management |
| `network` | `request`, `download`, `upload` | Network operations |
| `git` | `read`, `write`, `commit`, `push`, `force` | Git operations |
| `memory` | `read`, `write`, `delete`, `search` | Memory system operations |

### Tool to Operation Mapping

Each tool is mapped to one or more operations:

```python
TOOL_OPERATION_MAP = {
    "read_file": [Operation.FILESYSTEM_READ],
    "write_file": [Operation.FILESYSTEM_WRITE],
    "bash": [Operation.PROCESS_EXECUTE],
    "git_push": [Operation.GIT_PUSH],
    # ... etc
}
```

## Approval Flow

When an operation returns `ASK`, the user must approve it before execution.
An interactive call waits at most five minutes. A rejection, cancellation or
timeout ends the request without running the tool. Approval resumes only the
original call. A changed filesystem target or a newly imposed hard denial
blocks dispatch.

### Web Interface

Interactive clients receive `permission.asked` and `permission.replied` on
`GET /api/v1/events/sse`. The server scopes prompts and remembered grants
to the authenticated caller. See [session ownership of replies](../api_reference/api_server.md#session-ownership-of-replies)
for browser sign-in after an upgrade, credential rotation and strict session checks.

### API Approval

Approve or deny requests programmatically:

```bash
# Approve a request
curl -X POST http://127.0.0.1:9000/api/v1/approvals/apr_abc123/approve \
  -H "Content-Type: application/json" \
  -d '{"scope": "once", "session_id": "sess_xyz"}'

# Deny a request
curl -X POST http://127.0.0.1:9000/api/v1/approvals/apr_abc123/deny \
  -H "X-Penguin-Session-Id: sess_xyz"

# Pre-approve an operation pattern
curl -X POST http://127.0.0.1:9000/api/v1/approvals/pre-approve \
  -H "Content-Type: application/json" \
  -d '{
    "operation": "filesystem.delete",
    "pattern": "./build/*",
    "session_id": "sess_xyz"
  }'
```

### Approval Scopes

When approving a request, you can specify the scope:

- `once` - Approve this single request only
- `session` - Remember this tool, operation and literal resource in the current
  session. The TUI's **always** reply uses this scope. A different agent, mode
  or request policy requires a new decision. Process operations still require
  a separate decision for each call.
- `pattern` - Approve operations matching a resource pattern

## Multi-Agent Permissions

Penguin registers the default agent at startup. With permission checks enabled,
an unknown agent or a tool without an operation classification is denied, even
when the request supplies no policy. Each runtime has its own agent registry.
Registering a custom tool schema alone does not authorize its handler. Include
the tool's operations in `penguin.security.tool_permissions.TOOL_OPERATION_MAP`.

For example, a custom tool that only reads an in-memory status value can
declare its operation during trusted application startup.

```python
from penguin.security.permission_engine import Operation
from penguin.security.tool_permissions import TOOL_OPERATION_MAP
from penguin.tools.spec_registry import ToolSpec

status = ToolSpec(
    name="read_queue_status",
    description="Return the current queue length.",
    input_schema={"type": "object", "properties": {}},
    handler=lambda args, context: {"queued": len(queue)},
    mutates_state=False,
    requires_approval=False,
)
TOOL_OPERATION_MAP[status.name] = [Operation.MEMORY_READ]
tool_manager.register_tool_spec(status)
```

The operation map is process-wide. Use a unique name and list every operation
the handler performs. File, process and network handlers need their respective
operations and target checks.

An agent's `default_tools` list limits both the model-visible tools and tool
execution. An omitted list inherits the parent's tools. An empty list disables
all tools. Persona, parent, explicit spawn and startup allowlists all apply,
including to tool aliases. Operation and path restrictions apply independently.
An agent's required approvals still apply when a request allows the operation.

### Agent Permission Configuration

Define permissions in your agent personas:

```yaml
# In config.yml
agents:
  code-reviewer:
    persona: "Code Review Expert"
    default_tools: [read_file, list_files, memory_search]
    permissions:
      mode: read_only
      operations:
        - filesystem.read
        - filesystem.list
        - memory.read
      allowed_paths:
        - ./src
        - ./tests
  
  deployment-agent:
    persona: "Deployment Specialist"
    permissions:
      mode: workspace
      operations:
        - filesystem.read
        - filesystem.write
        - process.execute
        - git.push
      require_approval:
        - git.force
```

### Permission Inheritance

Sub-agents inherit permissions from their parent, with refinement:

```
Parent (workspace mode, all operations)
    └── Child (can only have equal or more restrictive permissions)
        - Can reduce to read_only mode
        - Can remove operations from allowed list
        - Cannot add operations parent doesn't have
        - Cannot access paths parent can't access
```

### Programmatic Agent Permissions

```python
from penguin.multi import MultiAgentCoordinator

coordinator = MultiAgentCoordinator()

# Spawn agent with restricted permissions
await coordinator.spawn_agent(
    agent_id="restricted-helper",
    persona="helper",
    permissions={
        "mode": "read_only",
        "allowed_paths": ["./docs"],
        "operations": ["filesystem.read", "memory.read"]
    },
    parent_agent_id="main-agent"  # Inherits and refines parent permissions
)
```

## Audit Logging

All permission checks are logged for debugging and compliance.

### Audit Configuration

```yaml
security:
  audit:
    enabled: true
    log_file: ".penguin/permission_audit.log"
    
    # Per-category verbosity
    categories:
      filesystem: all          # Log everything
      process: ask_and_deny    # Log ASK and DENY only
      network: deny_only       # Log only denials
      git: ask_and_deny
      memory: off              # No logging
    
    # Memory buffer for API queries
    max_memory_entries: 1000
    
    # Include full context (may contain sensitive data)
    include_context: false
```

### Verbosity Levels

- `off` - No logging for this category
- `deny_only` - Only log DENY results
- `ask_and_deny` - Log ASK and DENY results
- `all` - Log all permission checks (ALLOW, ASK, DENY)

### CLI Commands

```bash
# View current permission settings
penguin permissions list

# View recent audit log entries
penguin permissions audit -n 50

# Filter by result
penguin permissions audit --result deny

# View audit statistics
penguin permissions summary
```

### API Endpoints

```bash
# Get recent audit entries
curl "http://127.0.0.1:9000/api/v1/security/audit?limit=100&result=deny"

# Get audit statistics
curl http://127.0.0.1:9000/api/v1/security/audit/stats
```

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
    "git": 160
  }
}
```

## Custom Policies

You can implement custom policies by extending the `PolicyEngine` base class:

```python
from penguin.security import PolicyEngine, Operation, PermissionResult

class CustomSecurityPolicy(PolicyEngine):
    """Custom policy that restricts operations during business hours."""
    
    def __init__(self):
        super().__init__(name="business-hours-policy", priority=50)
    
    def check_operation(
        self,
        operation: Operation,
        resource: str,
        context: dict
    ) -> tuple[PermissionResult, str]:
        import datetime
        
        hour = datetime.datetime.now().hour
        
        # Restrict destructive operations outside business hours
        if operation in [Operation.GIT_PUSH, Operation.FILESYSTEM_DELETE]:
            if hour < 9 or hour > 17:
                return (
                    PermissionResult.DENY,
                    "Destructive operations not allowed outside business hours (9 AM - 5 PM)"
                )
        
        # Defer to other policies
        return (PermissionResult.ALLOW, "Within business hours")
```

Register your custom policy:

```python
from penguin.security import PermissionEnforcer

enforcer = PermissionEnforcer(mode="workspace")
enforcer.add_policy(CustomSecurityPolicy())
```

## Path Security

The permission system includes robust path validation:

### Path Traversal Detection

Prevents `../` attacks and symbolic link escapes:

```python
from penguin.security import validate_path_security

# This will raise PathTraversalError
validate_path_security(
    path="../../../etc/passwd",
    boundaries=["/home/user/workspace"]
)

# This will raise SymlinkEscapeError if symlink points outside boundaries
validate_path_security(
    path="./link-to-secrets",
    boundaries=["/home/user/workspace"],
    check_symlinks=True
)
```

### Sensitive Path Protection

With permission enforcement enabled, structured file tools check protected
paths before granting full access, applying allowlists or asking for approval.
This includes both files in a diff, each patch target, and descendants found
by file listings, maps, search and project analysis.

Built-in exclusions cover `.ssh`, `.aws`, `.gnupg`, `.env`, `.env.*`,
`*.key`, `*.pem`, and names containing `secret`, `credential` or `password`.
The exact template name `.env.example` is available by default to support
checked-in examples. Keep real values out of templates. An explicit
`denied_paths` entry such as `.env.*` also blocks that template.

Matching ignores case and checks the requested path and its resolved target,
including directory aliases. Multiple hard links to a regular file prevent
the tool from establishing which other names identify the same file. Use a
separate ordinary copy for files you intend to share.

These checks apply to structured tool paths. Commands, scripts and external
servers need their own isolation because their file accesses are outside
Penguin's path inspection. Launching with `PENGUIN_YOLO=true` disables ordinary
permission checks. Do not use that setting for untrusted inputs.

## Best Practices

### Development Environment

```yaml
security:
  mode: workspace
  enabled: true
  audit:
    enabled: true
    categories:
      filesystem: all  # Full visibility during development
```

### Production Environment

```yaml
security:
  mode: read_only  # or workspace with strict boundaries
  enabled: true
  denied_paths:
    - ~/.ssh
    - ~/.aws
    - /etc
    - /var
  require_approval:
    - filesystem.delete
    - process.execute
    - git.push
  audit:
    enabled: true
    log_file: /var/log/penguin/permissions.log
    categories:
      filesystem: ask_and_deny
      process: all
      network: all
```

### CI/CD Pipelines

```yaml
security:
  mode: workspace
  enabled: true
  allowed_paths:
    - ./  # Current directory only
  require_approval: []  # No interactive approval in CI
  audit:
    enabled: true
    categories:
      filesystem: deny_only
      process: deny_only
```

## Troubleshooting

### Common Issues

**Operation unexpectedly denied:**
1. Check audit log: `penguin permissions audit --result deny`
2. Verify security mode: `penguin permissions list`
3. Check path boundaries in config

**Approval flow not working:**
1. Ensure WebSocket connection is active
2. Check for `permission.asked` events on the authenticated SSE stream
3. Verify session ID matches

**Agent permissions not applying:**
1. Check agent is registered: `GET /api/v1/agents`
2. Verify permissions block in config
3. Check parent agent permissions (inheritance rules)

### Debug Logging

Enable verbose permission logging:

```yaml
security:
  audit:
    enabled: true
    categories:
      filesystem: all
      process: all
      network: all
      git: all
      memory: all
    include_context: true  # Warning: may log sensitive data
```

Then check logs:
```bash
tail -f .penguin/permission_audit.log | jq .
```

## Web Server Hardening Notes

### Provider Credential Precedence

Penguin now prefers **operator-managed environment variables** for provider credentials.
Legacy plaintext JSON credential files remain a compatibility fallback only.

Precedence order:
1. Environment variables (recommended for CI, containers, servers, and headless usage)
2. Legacy local JSON credential store (deprecated fallback)
3. Future local-only secret backends such as OS keyring integrations may be added later

Important notes:
- Environment variables are the recommended default because they work consistently across platforms and deployment targets.
- The legacy JSON provider credential store is still readable for compatibility, but Penguin emits warnings when it is used.
- Plaintext credential persistence should not be treated as the primary security posture for production deployments.

### GitHub Webhook Replay Defense

Penguin's GitHub webhook endpoint now rejects duplicate `X-GitHub-Delivery` IDs using a process-local in-memory TTL cache.

When HTTP auth is enabled, the webhook route must also be intentionally exposed (for example via `PENGUIN_PUBLIC_ENDPOINTS=/api/v1/integrations/github/webhook`) or otherwise fronted by an authenticated relay, because GitHub will not send Penguin API keys.

This is effective for a **single-process / single-instance deployment**.
It is **not sufficient for multi-instance deployments** because delivery IDs are not shared across processes or hosts.

For horizontally scaled deployments, move replay tracking to shared state such as Redis or another low-latency shared cache.

