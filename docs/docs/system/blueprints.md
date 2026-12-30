# Blueprints

Blueprints are structured specification documents that define tasks, dependencies, and acceptance criteria for Penguin projects. They enable spec-driven development where documentation drives task creation and execution.

## Overview

Blueprints provide:

- **Structured task definitions** with metadata, dependencies, and acceptance criteria
- **DAG-based scheduling** using NetworkX for dependency-aware task ordering
- **ITUV lifecycle support** (Implement → Test → Use → Verify)
- **Multiple formats** (Markdown, YAML, JSON)
- **Agent routing hints** for multi-agent workflows

```mermaid
flowchart LR
    subgraph Input
        MD[Markdown Blueprint]
        YAML[YAML Blueprint]
        JSON[JSON Blueprint]
    end
    
    subgraph Parser
        BP[BlueprintParser]
    end
    
    subgraph Output
        Tasks[Task Objects]
        DAG[Dependency Graph]
    end
    
    MD --> BP
    YAML --> BP
    JSON --> BP
    BP --> Tasks
    BP --> DAG
```

## Blueprint Format

### Markdown with YAML frontmatter

Use a single `## Tasks` section. Start each task with a checkbox and a unique ID.
Put a plain ID on each dependency bullet. To set a policy for one dependency,
indent its fields two spaces further than the bullet.

```markdown
---
title: Client rollout
project_key: CLIENT
ituv:
  phase_timebox_sec:
    implement: 1800
    test: 600
    use: 300
    verify: 300
---

## Tasks

- [ ] <API-1> Define the customer API {priority=high,estimate=3}
  - Acceptance: The response schema includes a customer ID.
- [ ] <DOC-1> Document the API {estimate=1}
  - Acceptance: The reference includes a sample response.
- [ ] <GEN-1> Generate the client {estimate=3}
  - Depends: <API-1>
  - Acceptance: The client build succeeds.
- [ ] <UI-1> Show the customer name {estimate=2}
  - Depends:
    - <API-1>
    - <DOC-1>
      policy: review_ready_ok
    - <GEN-1>
      policy: artifact_ready
      artifact_key: generated_client
  - Acceptance: A customer page shows the name from the API.
```

The UI task waits for all three prerequisites. The API must be complete. The
documentation may be ready for review with all phases done. The generated
client needs valid evidence for the named artifact. An artifact key alone
never proves that the artifact exists.

Plain lists such as `- Depends: <A>, <B>` use `completion_required`. The
older separate `Dependency Specs` list remains supported when each named ID
also appears in `Depends`.

```markdown
  - Depends: <A>, <B>
  - Dependency Specs:
    - task_id: <B>
      policy: review_ready_ok
```

### YAML Format

This example describes the same dependency graph using structured records.

```yaml
title: Client rollout
project_key: CLIENT
tasks:
  - id: API-1
    title: Define the customer API
  - id: DOC-1
    title: Document the API
  - id: GEN-1
    title: Generate the client
    depends_on: [API-1]
  - id: UI-1
    title: Show the customer name
    depends_on: [API-1, DOC-1, GEN-1]
    dependency_specs:
      - task_id: DOC-1
        policy: review_ready_ok
      - task_id: GEN-1
        policy: artifact_ready
        artifact_key: generated_client
```

Typed entries override only their own task IDs. Penguin preserves all other
prerequisites from `depends_on` and the legacy `dependencies` list. Conflicting
policies, duplicate fields and inline strings like `API-1:review_ready_ok`
are invalid. Each artifact dependency requires a nonempty `artifact_key`.

### JSON Format

For API integrations and tooling:

```json
{
  "id": "auth-system",
  "title": "Authentication System",
  "version": "1.0.0",
  "priority": "high",
  "items": [
    {
      "id": "user-model",
      "title": "Create User Model",
      "description": "Create the User database model",
      "priority": "high",
      "effort": 3,
      "dependencies": []
    },
    {
      "id": "jwt-service",
      "title": "JWT Token Service",
      "description": "Implement JWT tokens",
      "dependencies": ["user-model"]
    }
  ]
}
```

## Task Metadata Fields

| Field | Type | Description |
|-------|------|-------------|
| `id` | string | Unique task identifier |
| `title` | string | Human-readable task name |
| `description` | string | Detailed task description |
| `priority` | string | `critical`, `high`, `medium`, `low` |
| `effort` | int | Story points or complexity (1-13) |
| `value` | int | Business value score (1-10) |
| `risk` | int | Risk level (1-5) |
| `sequence` | string | Execution order hint |
| `depends_on`, `dependencies` | list | Plain prerequisite IDs |
| `dependency_specs` | list | Records with `task_id`, `policy` and, for artifact dependencies, `artifact_key` |
| `acceptance_criteria` | list | Conditions for completion |
| `agent_role` | string | `implementer`, `qa`, `planner`, `reviewer` |
| `required_tools` | list | Tools needed for execution |
| `skills` | list | Required agent capabilities |
| `parallelizable` | bool | Can run concurrently |
| `batch` | string | Group ID for batch execution |
| `recipe` | string | Usage recipe name |

## CLI Commands

### Sync Blueprint to Tasks

```bash
# Sync a blueprint file to create/update tasks
/blueprint sync context/specs/auth-system.md

# Sync to a specific project
/blueprint sync context/specs/auth-system.md project-123
```

### View Blueprint Status

```bash
# Show sync status and task mapping
/blueprint status project-123
```

### DAG Operations

```bash
# View task dependencies
/task deps task-123

# Export dependency graph (DOT format)
/task graph project-123

# List ready tasks (no blocking dependencies)
/task ready project-123

# Get execution frontier (next tasks to run)
/task frontier project-123
```

## Python API

### Parsing Blueprints

```python
from penguin.project.blueprint_parser import BlueprintParser

# Parse from file
parser = BlueprintParser()
blueprint = parser.parse_file("context/specs/auth-system.md")

for item in blueprint.items:
    print(item.id, item.title, item.depends_on)
```

### Syncing to a project

```python
from penguin.project import ProjectManager

pm = ProjectManager(workspace_path="./workspace")
stats = pm.sync_blueprint(blueprint)
project_id = stats["project_id"]
print(stats["created"], stats["updated"], stats["skipped"])

# Reuse the same project on subsequent imports.
stats = pm.sync_blueprint(blueprint, project_id=project_id)
ready = pm.get_ready_tasks(project_id)
```

The manager commits the graph in one transaction. If a dependency is missing
from the imported and existing tasks, or the graph contains a cycle, the
previous graph stays intact. A new project appears only after the graph is
valid. An unchanged import leaves timestamps and running claims alone.
Only pending tasks that are available for editing can change. Finish or
reopen owned or reviewed tasks before revising their definitions.

Set `update_existing=False` to preserve existing tasks and their edges, or
`create_missing=False` to update only tasks already saved to the project.
The result lists Blueprint IDs under `created`, `updated` and `skipped`.

## DAG-Based Task Selection

When a project has a Blueprint-generated DAG, task selection follows this algorithm:

```mermaid
flowchart TD
    Start[Get Next Task] --> HasDAG{Has DAG?}
    HasDAG -- No --> Relevance[Use relevance-based selection]
    HasDAG -- Yes --> Ready[Get ready tasks]
    Ready --> Filter[Filter by status != completed]
    Filter --> Empty{Any ready?}
    Empty -- No --> Done[No tasks available]
    Empty -- Yes --> TieBreak[Apply tie-breakers]
    
    subgraph TieBreakers[Tie-Breaker Order]
        direction TB
        P[1. Priority: critical > high > medium > low]
        V[2. Value: higher first]
        E[3. Effort: lower first - WSJF]
        R[4. Risk: higher first - fail fast]
        S[5. Sequence: alphanumeric order]
    end
    
    TieBreak --> TieBreakers
    TieBreakers --> Select[Select top task]
    Select --> Return[Return task]
```

### Tie-Breaker Logic

When multiple tasks are ready, selection uses weighted shortest job first (WSJF):

1. **Priority** - Critical tasks first
2. **Value/Effort ratio** - Higher value, lower effort wins
3. **Risk** - Higher risk first (fail fast)
4. **Sequence** - Explicit ordering from blueprint

## ITUV Lifecycle Integration

Blueprints integrate with the ITUV (Implement, Test, Use, Verify) workflow:

```yaml
ituv:
  enabled: true
  phase_timebox_sec:
    implement: 1800  # 30 minutes
    test: 600        # 10 minutes
    use: 300         # 5 minutes
    verify: 300      # 5 minutes
```

Each value is a positive integer in seconds. A phase stops at the earliest
of its Blueprint limit, the worker's phase timeout, or the remaining task
or project budget. This applies to native and Temporal workers. The default
operator limits for implement, test, use and verify are 600, 300, 180 and
120 seconds respectively. For example, an implementation timebox of 1800
seconds still stops at 600 seconds under the default worker configuration.
The phase limits are saved on import. Finish the current attempt before
changing them through a Blueprint sync.

Each task progresses through phases:

```
PENDING → IMPLEMENT → TEST → USE → VERIFY → DONE
                ↓
             BLOCKED (on failure)
```

See [Orchestration](./orchestration.md) for workflow execution details.

## Best Practices

### Blueprint Organization

1. **One blueprint per feature** - Keep blueprints focused
2. **Clear task IDs** - Use descriptive, kebab-case IDs
3. **Explicit dependencies** - Don't rely on implicit ordering
4. **Acceptance criteria** - Define clear, testable conditions
5. **Recipes** - Include verification commands

### Task Granularity

1. **Atomic tasks** - Each task should be independently completable
2. **2-8 hour effort** - Break larger tasks into subtasks
3. **Single responsibility** - One clear outcome per task
4. **Testable output** - Every task should have verifiable results

### Dependency Management

1. **Minimize dependencies** - Reduce coupling where possible
2. **Avoid cycles** - DAG parser will reject circular dependencies
3. **Use batches** - Group parallelizable tasks with `batch`
4. **Document blockers** - Note why dependencies exist

## Storage Location

Blueprints are stored in `context/specs/` by convention:

```
project/
├── context/
│   └── specs/
│       ├── auth-system.md
│       ├── payment-flow.md
│       └── user-dashboard.yaml
├── src/
└── tests/
```

## Template

A blueprint template is available at `context/blueprint.template.md` for creating new blueprints.

## See Also

- [Orchestration](./orchestration.md) - ITUV workflow execution
- [Run Mode](./run-mode.md) - Autonomous task execution
- [Project Management](../usage/project_management.md) - Task and project APIs

