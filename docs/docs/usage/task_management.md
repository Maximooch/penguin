# Task Management

This guide focuses specifically on task management within Penguin's project system. Tasks are the fundamental units of work that can be executed by AI agents, tracked for progress, and organized into complex workflows.

## Task Lifecycle

### Task States
Tasks now use a more explicit lifecycle than the older pending/in-progress shorthand.

Current task statuses include:

- **Active** - schedulable / ready for work
- **Running** - actively executing
- **Pending Review** - execution reached a review gate, not final completion
- **Completed** - approved terminal state
- **Failed** - execution or validation failed
- **Cancelled** - manually cancelled
- **Archived** - retained but not active work

Tasks also carry a separate **phase** (`TaskPhase`) for ITUV-style execution progress such as `implement`, `test`, `use`, `verify`, and `done`.

### State Transitions
Think of task status and task phase as related but distinct:

- status answers **where the task is in its lifecycle**
- phase answers **where the task is in execution/verification flow**

Claiming an eligible task sets `running` and `implement` together. Use
`manager.validate_phase_transition(task, next_phase, claim_id=owner)` to check
a proposed move and `manager.update_task_phase(task.id, next_phase, claim_id=owner)`
to apply it. A named worker must still own the claim. An unsuccessful conditional
write returns `False`. Reload before making another decision. Repeating the same
phase preserves its start time.

An eligible `active` task starts in `pending`. A `blocked` phase or open
question prevents execution. Reopening a reviewed task restores `pending`.
Only a successful evidence submission sets `done` and `pending_review`.
Approve that submission with `penguin project task complete TASK_ID`,
`POST /api/v1/tasks/{task_id}/complete` or
`manager.approve_task(task.id, reviewer="alice")`. Approving an already
completed task preserves the original reviewer and notes.

### ITUV approvals and artifacts

With MCP runtime tools enabled, `penguin_ituv_signal`,
`penguin_ituv_record_artifact` and `penguin_ituv_mark_ready_for_review` preview
the change by default. Pass the JSON boolean `"dry_run": false` to apply it.
The server checks project membership when you supply `project_id`. A worker
claim belongs to the originating server and execution identity. A `user_id`
argument cannot take over another worker's task. The MCP tools stop at review.

Python callers can preview an artifact with
`manager.record_artifact(task.id, artifact, dry_run=True)`. Pass an
`ArtifactEvidence` with a stable key, kind, matching producer and a
workspace-relative path for a file. To avoid overwriting a newer snapshot,
pass `expected_updated_at=task.updated_at` on submission. An updated declaration
replaces the previous value for that key. Recording `valid=False` retracts it.
A failed, cancelled or archived producer cannot unlock an artifact dependency.
These declarations are independent of the five review evidence categories.

For concrete, currently supported CLI commands, prefer:
- `docs/docs/usage/cli_commands.md`
- `docs/docs/usage/project_management.md`

This page mixes current concepts with illustrative patterns. Many examples below are workflow guidance, not a promise that every shown CLI flag already exists as a literal command.

## Run history

A Run is one execution attempt. A task may need several attempts before a
reviewer approves it. A successful Run has status `succeeded`. A Run waiting for
input or review retains `waiting_input` or `pending_review`.

The local workspace API provides four ways to inspect attempts.

| Request | Response |
| --- | --- |
| `GET /api/v1/runs?project_id=...&task_id=...&status=...&limit=50` | Newest attempts matching every supplied filter |
| `GET /api/v1/runs/{run_id}` | Current status, timestamps, attempt and parent IDs, environment ID, cancellation intent and links |
| `GET /api/v1/runs/{run_id}/events?after=0&limit=100` | Committed lifecycle events in ascending sequence order, plus a `next_after` cursor |
| `GET /api/v1/runs/{run_id}/evidence` | Evidence categories, outcomes and counts without file paths or command text |

Use the returned `next_after` value for the next page. Sequence numbers can have
gaps because other Runs share the journal. Both lists accept limits from 1 to
500. Existing databases upgrade in place. Existing attempts remain visible,
with events recorded from the upgrade onward. The journal and status updates
commit together. Each entry records a state change and a reason code when
available. Heartbeats only advance timestamps.

Python callers can use the same projections directly.

```python
from penguin.project import ProjectManager

manager = ProjectManager("./workspace")
for run in manager.runs.list(task_id="task_123"):
    print(run.run_id, run.status, run.attempt_number)
    for event in manager.runs.events(run.run_id, after=0):
        print(event.sequence, event.type)
```

Use opaque identifiers for idempotency keys. The public projection omits raw
results, prompts, job metadata, errors, cancellation text and process ownership.
Link and A2A service credentials cannot enumerate local workspace Runs.

Claiming a task creates its Run in the same database transaction. Native
workflows, scheduled project tasks and one-shot RunMode executions update their
heartbeat while they execute. A one-shot invocation returns its `run_id` and
leaves task approval to the project workflow. If a Run asks a question,
the scheduler waits for an explicit [answer](#answering-a-question).

Send `POST /api/v1/runs/{run_id}/cancel` to request cooperative cancellation of a
local project task or one-shot RunMode attempt. The worker observes the durable
request at its next checkpoint and drains the operation. A request can race
completion. Inspect the final status to see which outcome was recorded. Repeated
requests return the existing state. The API returns 409 for an unsupported owner
or a paused clarification. An execution budget in minutes limits the Run's
active time. No elapsed limit applies by default.

## Answering a question

When a Run is `waiting_input`, use the original workspace and session to
answer its open question. Omit the reply to enter it at a prompt.

```shell
penguin project task answer TASK_ID --question-id QUESTION_ID
penguin project task answer TASK_ID "Use dry run" --session-id SESSION_ID --directory PROJECT_DIR
```

The HTTP equivalent is `POST /api/v1/tasks/{task_id}/clarification/resume`
with a JSON body such as `{"answer":"Use dry run","question_id":"..."}`.
Supply the question ID from `metadata.clarification_requests` to reject stale
replies. Without an ID the command targets the current open question. The
original execution scope and permissions must match. A reply can start model
work immediately. Only the first valid reply resumes the suspended Run, and
approval still requires a separate review.

The recovery sweep marks the task phase `blocked` after 24 hours by default.
Set a positive integer `clarification_timeout_seconds` in task metadata, on a
blueprint task, or under the blueprint's `ituv` section, in that order of
precedence. The deadline is fixed when the question is asked. Startup and
periodic sweeps only escalate overdue questions. They never answer them or
start work. Answering restores the original phase and excludes waiting time
from its execution budget.

## Review evidence

Each new review submission commits five outcomes for one Run. The project
manager rejects missing or contradictory evidence before recording
`pending_review`. Human approval remains a separate step. Opening an older
workspace leaves stored task states and approvals intact.

| Evidence | Requirement |
| --- | --- |
| Run | The current task claim, an explicitly referenced successful one-shot Run, or the execution record submitted for manual review |
| Change | Relative file paths and a summary, or an explanation of why file changes do not apply |
| Test | A command, zero exit code, summary and timestamp, or an explicit `not_tested` reason |
| Usage | A manual demonstration for user-facing changes, successful execution of a declared recipe, or a reason the check does not apply |
| Acceptance | A check for each criterion, in order, or an explanation that the task has no criteria |

Declare implementation work using `task_type="code"`, `"implementation"`,
`"bugfix"`, `"refactor"`, `"feature"`, `"api"` or `"ui"`. The last three
require usage evidence. Blueprint tasks and observed file edits also require
change and test evidence. Tasks with criteria or usage checks require test
evidence even when they have no file deliverable. The native workflow records
its pytest result and the usage recipe's exit evidence against the exact claim.
The validator labels criteria covered by tests. The reviewer still decides
whether the tests establish the intended behavior.

Manual reports retain the distinction between reported and validated results.
For a manual task with no implementation, tests, usage requirements or criteria,
the review record explains which checks do not apply and shows `not_tested`.
For an externally verified change, supply the outcomes explicitly.

```python
task = manager.create_task(
    "Filter Runs", "Add a project filter", task_type="api",
    acceptance_criteria=["Other projects are excluded"],
)
manager.mark_task_execution_ready_for_review(
    task.id,
    executor_id="local-reviewer",
    response="Checked the project filter with two projects.",
    context={"task_evidence": {
        "change": {"paths": ["app/runs.py"], "summary": "Filter by project ID"},
        "not_tested": {"reason": "The local test fixture is unavailable."},
        "usage": {"summary": "Requested /runs with each of two project IDs."},
        "acceptance": {"checks": [{
            "criterion": "Other projects are excluded",
            "status": "pass",
            "summary": "Each response included only its project's IDs.",
        }]},
    }},
)
```

Use `context["run_id"]` to reference a one-shot Run. For a claimed task, the
owner must pass its `claim_id`. Read full local details with
`manager.runs.evidence(run_id)`. Keep secrets out of evidence. Excerpts and
paths are stored in the workspace database.

## Recovery after a process exits

The web server checks project storage at startup and once per minute. It marks
an interrupted Run stale after five minutes without a heartbeat when its local
process has demonstrably exited. A pending cancellation has a one-minute grace
period. Unknown, remote, inaccessible and reused process IDs do not establish
owner death. Recovery records a skipped decision in the Run journal.

Recovery only repairs the exact interrupted `running` task claim. The `active`
queue remains available to its scheduler. A successful orphaned claim needs
valid evidence for all five categories to reach review. An interrupted or
unverified claim moves to `failed` for inspection. A cancelled claim moves to
`cancelled`. Open questions, newer claims and active sibling attempts prevent
automatic repair. Recovery never dispatches a model or retries a tool.

## Local automations

The local daemon can run [scheduled reports](daemon.md#scheduled-reports)
using these same limits. An interval heartbeat only calls a model when a
project has new or changed ready work. It leaves claims and approval to the
project workflow.

An operator can invoke a task through a configured `RunMode` that uses the same
project manager. The caller supplies the delivery key and a conservative upper
bound on the cost in millionths of a dollar. The task keeps the caller's
permission scope, uses the normal task claim and stops for manual review.

```python
from penguin.runtime.automation_policy import AutomationPolicy

control = manager.automations
control.configure("checks", AutomationPolicy(
    total_cost_micros=5_000_000,
    max_run_cost_micros=250_000,
    max_concurrent=1,
    pause_after_failures=3,
    timeout_seconds=600,
))
run = await control.run_task(
    "checks", run_mode, task.id,
    idempotency_key="build-174", maximum_micros=200_000,
)
state = control.state("checks")
```

A duplicate key for the same automation returns the existing Run, including a
skipped delivery. Use a fresh key for a new attempt. A changed task or allowance
on a duplicate key is an error. No scheduler or OS service starts automatically.
Trusted local callbacks can use `control.trigger`, reserve each operation with
`await budget.call(maximum_micros, callback)` and return an `AutomationOutcome`.

Admission includes in-flight reservations in the cumulative budget. Unknown
costs, including interrupted attempts, use the entire reservation. Provider
charges can exceed the supplied bound. This check cannot stop a provider from
billing a request already sent. A reported overrun records the charge and pauses
future deliveries. Repeated failures also pause the automation. Review
`state.pause_reason` before using `control.set_paused("checks", paused=False)`.
Resuming resets the failure count. Reconfiguring preserves prior spend and keys.

## Creating Effective Tasks

### Task Design Principles

1. **Atomic and Focused**: Each task should accomplish one clear objective
2. **Self-Contained**: Tasks should have all necessary context and information
3. **Measurable**: Include clear success criteria and acceptance conditions
4. **Appropriately Scoped**: Not too large (overwhelming) or too small (overhead)
5. **Resource Aware**: Set realistic budgets for time, tokens, and tool usage

### Task Components

#### Title and Description
```bash
# Good: Clear, actionable title
penguin task create "Implement user authentication API endpoints"

# Better: With detailed description
penguin task create "Implement user authentication API endpoints" \
  --description "Create login, logout, and token refresh endpoints using FastAPI and JWT tokens. Include input validation, error handling, and rate limiting."
```

#### Resource Constraints
```bash
# Set token budget to prevent runaway costs
penguin task create "Generate comprehensive documentation" \
  --budget-tokens 15000 \
  --budget-minutes 120

# Limit available tools for security
penguin task create "Analyze log files" \
  --allowed-tools "file_operations,web_search"
```

#### Dependencies and Relationships
```bash
# Task that depends on database setup
penguin task create "Create user models" \
  --depends-on "Setup database schema" \
  --project "Web Application"

# Subtask relationship
penguin task create "Write unit tests for auth" \
  --parent-task 42
```

## Task Organization Patterns

### Hierarchical Structure
```
Project: E-commerce Platform
├── Phase 1: Foundation
│   ├── Setup development environment
│   ├── Initialize project structure  
│   └── Configure CI/CD pipeline
├── Phase 2: Backend Development
│   ├── Database design
│   │   ├── User schema
│   │   ├── Product schema
│   │   └── Order schema
│   ├── API implementation
│   │   ├── Authentication endpoints
│   │   ├── User management
│   │   └── Product catalog
│   └── Testing
│       ├── Unit tests
│       └── Integration tests
└── Phase 3: Frontend Development
    ├── React setup
    ├── Component development
    └── State management
```

### Dependency Patterns

#### Sequential Dependencies
```bash
# Classic waterfall: A → B → C
penguin task create "Design database schema"
penguin task create "Implement data models" --depends-on "Design database schema"
penguin task create "Create API endpoints" --depends-on "Implement data models"
```

#### Parallel Development
```bash
# Frontend and backend can develop in parallel
penguin task create "Backend API development"
penguin task create "Frontend component development"  # No dependency

# Both needed for integration
penguin task create "Frontend-backend integration" \
  --depends-on "Backend API development" "Frontend component development"
```

#### Feature Branching
```bash
# Base feature
penguin task create "Basic user authentication"

# Parallel feature enhancements
penguin task create "Social login integration" --depends-on "Basic user authentication"
penguin task create "Two-factor authentication" --depends-on "Basic user authentication"
penguin task create "Password reset functionality" --depends-on "Basic user authentication"
```

## Advanced Task Features

### Resource Constraints and Budgets

#### Token Budget Management
```python
from penguin.project import ResourceConstraints

# Set realistic token budgets based on task complexity
constraints = ResourceConstraints(
    max_output_tokens=5000,      # Simple code changes
    max_output_tokens=15000,     # Documentation generation
    max_output_tokens=25000,     # Complex refactoring
    max_output_tokens=50000      # Large feature implementation
)
```

#### Time Constraints
```bash
# Set time limits to prevent infinite loops
penguin task create "Quick bug fix" \
  --budget-minutes 30 \
  --priority high

# Longer tasks for complex work
penguin task create "Refactor authentication system" \
  --budget-minutes 240 \
  --max-iterations 15
```

#### Tool Restrictions
```bash
# Read-only tasks
penguin task create "Code review and analysis" \
  --allowed-tools "file_operations:read,web_search"

# Development tasks
penguin task create "Implement new feature" \
  --allowed-tools "file_operations,code_execution,web_search"

# Documentation tasks
penguin task create "Update API documentation" \
  --allowed-tools "file_operations,web_search,markdown_processing"
```

### Priority Management

#### Priority Levels
```bash
# Critical issues that block other work
penguin task create "Fix production outage" --priority critical

# Important features for upcoming release
penguin task create "Implement payment processing" --priority high

# Regular development work
penguin task create "Add user preferences page" --priority medium

# Nice-to-have improvements
penguin task create "Optimize database queries" --priority low
```

#### Priority-Based Scheduling
```python
from penguin.project import TaskManager, TaskPriority

tm = TaskManager()

# Get tasks sorted by priority for execution
tasks = tm.list_tasks(
    status=TaskStatus.PENDING,
    sort_by="priority,created_at",
    order="desc"
)

# Execute high-priority tasks first
for task in tasks:
    if task.priority == TaskPriority.CRITICAL:
        tm.start_task(task.id)
```

### Agent Assignment

#### Manual Assignment
```bash
# Assign to specific model for specialized tasks
penguin task create "Generate creative marketing copy" \
  --assigned-to "claude-3-opus-20240229"

penguin task create "Optimize SQL queries" \
  --assigned-to "gpt-4"

penguin task create "Debug JavaScript issues" \
  --assigned-to "claude-3-sonnet-20240229"
```

#### Automatic Assignment
```python
from penguin.project import AgentMatcher

# Automatically assign based on task type and agent capabilities
matcher = AgentMatcher()

def assign_task_to_best_agent(task):
    best_agent = matcher.find_best_agent(
        task_type=task.get_task_type(),
        required_tools=task.resource_constraints.allowed_tools,
        complexity=task.get_complexity_score()
    )
    return best_agent
```

## Task Execution Monitoring

### Real-time Progress Tracking

#### CLI Monitoring
```bash
# Watch task progress in real-time
penguin task watch 123

# Show execution log
penguin task logs 123 --follow

# Display resource usage
penguin task usage 123 --live
```

#### Programmatic Monitoring
```python
import asyncio
from penguin.project import TaskManager, EventBus

tm = TaskManager()

async def monitor_task(task_id):
    """Monitor task execution with real-time updates"""
    
    # Subscribe to task events
    @EventBus.handler(f"task.{task_id}.progress")
    async def on_progress(event):
        print(f"Task {task_id}: {event.data['progress']}% complete")
    
    @EventBus.handler(f"task.{task_id}.status_changed")
    async def on_status_change(event):
        print(f"Task {task_id} status: {event.data['old_status']} → {event.data['new_status']}")
    
    # Wait for completion
    while True:
        task = tm.get_task(task_id)
        if task.status in [TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED]:
            break
        await asyncio.sleep(1)

# Monitor multiple tasks
async def monitor_project(project_id):
    tasks = tm.list_tasks(project_id=project_id, status=TaskStatus.IN_PROGRESS)
    await asyncio.gather(*[monitor_task(task.id) for task in tasks])
```

### Execution Records and Analytics

#### Viewing Execution History
```bash
# Show detailed execution records
penguin task show 123 --history

# Analyze task performance
penguin task analyze 123 --metrics

# Compare execution across similar tasks
penguin task compare --filter "label:backend" --metric duration
```

#### Performance Analytics
```python
from penguin.project import ExecutionAnalyzer

analyzer = ExecutionAnalyzer()

# Analyze task performance patterns
stats = analyzer.analyze_task_performance(
    project_id=project.id,
    date_range="last_30_days"
)

print(f"Average completion time: {stats.avg_duration_minutes}m")
print(f"Token efficiency: {stats.tokens_per_minute}")
print(f"Success rate: {stats.success_rate}%")

# Identify bottlenecks
bottlenecks = analyzer.find_bottlenecks(project_id=project.id)
for bottleneck in bottlenecks:
    print(f"Bottleneck: {bottleneck.task_title} - {bottleneck.issue}")
```

## Task Templates and Automation

### Common Task Templates

#### Code Development Template
```yaml
# code-development-template.yml
name: "Code Development Task"
description: "Standard template for implementing new features"

fields:
  - name: feature_name
    type: string
    required: true
  - name: complexity
    type: choice
    options: [simple, medium, complex]
    default: medium

resource_constraints:
  max_output_tokens: "{{ 5000 if complexity == 'simple' else 15000 if complexity == 'medium' else 25000 }}"
  max_duration_minutes: "{{ 60 if complexity == 'simple' else 180 if complexity == 'medium' else 360 }}"
  allowed_tools: ["file_operations", "code_execution", "web_search"]

subtasks:
  - title: "Design {{ feature_name }} architecture"
    description: "Plan the implementation approach and identify components"
  - title: "Implement {{ feature_name }} core functionality"
    description: "Write the main implementation code"
  - title: "Add tests for {{ feature_name }}"
    description: "Create unit and integration tests"
  - title: "Update documentation for {{ feature_name }}"
    description: "Update relevant documentation and examples"
```

#### Bug Fix Template
```yaml
# bug-fix-template.yml
name: "Bug Fix Task"
description: "Template for investigating and fixing bugs"

fields:
  - name: bug_description
    type: text
    required: true
  - name: severity
    type: choice
    options: [low, medium, high, critical]
    default: medium

resource_constraints:
  max_output_tokens: "{{ 3000 if severity in ['low', 'medium'] else 8000 }}"
  max_duration_minutes: "{{ 30 if severity == 'low' else 60 if severity == 'medium' else 180 }}"
  allowed_tools: ["file_operations", "code_execution", "web_search", "debugging_tools"]

workflow:
  - title: "Reproduce {{ bug_description }}"
    description: "Verify the bug and understand its scope"
  - title: "Investigate root cause"
    description: "Analyze code and logs to identify the underlying issue"
  - title: "Implement fix"
    description: "Make necessary code changes to resolve the issue"
  - title: "Test fix"
    description: "Verify the fix works and doesn't introduce new issues"
```

### Automated Task Creation

#### From Project Specifications
```python
from penguin.project import SpecificationParser

# Parse natural language project specification
spec = """
Create a REST API for a blog platform with the following features:
- User authentication and authorization
- CRUD operations for blog posts
- Comment system with moderation
- Tag-based categorization
- Search functionality
- Rate limiting and security features
"""

parser = SpecificationParser()
project_plan = parser.parse_specification(spec)

# Automatically create tasks from plan
tm = TaskManager()
project = tm.create_project("Blog API", description=spec)

for phase in project_plan.phases:
    phase_task = tm.create_task(
        project_id=project.id,
        title=phase.title,
        description=phase.description
    )
    
    for task_spec in phase.tasks:
        tm.create_task(
            project_id=project.id,
            parent_task_id=phase_task.id,
            title=task_spec.title,
            description=task_spec.description,
            resource_constraints=task_spec.constraints
        )
```

#### From Code Analysis
```python
from penguin.project import CodeAnalyzer

# Analyze existing codebase to suggest tasks
analyzer = CodeAnalyzer()
suggestions = analyzer.analyze_codebase("./src")

for suggestion in suggestions.tasks:
    if suggestion.priority >= 0.7:  # High confidence suggestions
        tm.create_task(
            project_id=project.id,
            title=suggestion.title,
            description=suggestion.description,
            priority=suggestion.get_priority_level(),
            resource_constraints=suggestion.estimated_constraints
        )
```

## Task Collaboration and Handoffs

### Multi-Agent Collaboration

#### Sequential Agent Handoffs
```python
from penguin.project import AgentWorkflow

# Define workflow with different agents for different phases
workflow = AgentWorkflow([
    {
        "agent": "claude-3-opus-20240229",  # Planning phase
        "phase": "design",
        "description": "Design system architecture and create implementation plan"
    },
    {
        "agent": "gpt-4",  # Implementation phase
        "phase": "implementation", 
        "description": "Implement the designed solution"
    },
    {
        "agent": "claude-3-sonnet-20240229",  # Review phase
        "phase": "review",
        "description": "Review implementation and suggest improvements"
    }
])

# Execute workflow
result = await workflow.execute(task_id=123)
```

#### Parallel Collaboration
```python
# Split task into parallel subtasks
main_task = tm.get_task(123)
subtasks = tm.split_task(
    task_id=123,
    split_strategy="parallel",
    num_subtasks=3
)

# Assign different agents to each subtask
agents = ["gpt-4", "claude-3-opus-20240229", "claude-3-sonnet-20240229"]
for subtask, agent in zip(subtasks, agents):
    tm.assign_agent(subtask.id, agent)
    tm.start_task(subtask.id)

# Wait for all subtasks to complete, then merge results
await tm.wait_for_subtasks(main_task.id)
merged_result = tm.merge_subtask_results(main_task.id)
```

### Human-AI Collaboration

#### Review and Approval Workflows
```bash
# Create task requiring human approval
penguin task create "Deploy to production" \
  --requires-approval \
  --approver "team-lead"

# Task will pause before execution for approval
penguin task approve 123 --notes "Deployment approved after review"

# Or reject with feedback
penguin task reject 123 --reason "Need additional testing"
```

#### Collaborative Editing
```python
from penguin.project import CollaborativeTask

# Create task that allows human intervention
collab_task = CollaborativeTask(
    title="Refactor legacy authentication system",
    description="Modernize auth system while maintaining compatibility",
    collaboration_mode="assisted"  # AI suggests, human reviews/edits
)

# Human can pause and provide feedback at any point
@collab_task.on_pause
def human_review(task_state):
    """Called when AI requests human input"""
    print(f"AI suggests: {task_state.current_suggestion}")
    feedback = input("Your feedback (or 'continue'): ")
    
    if feedback != 'continue':
        task_state.add_human_feedback(feedback)
    
    return "continue"
```

## Troubleshooting Task Issues

### Common Task Problems

#### Resource Exhaustion
```bash
# Check resource usage
penguin task usage 123

# Increase budget if needed
penguin task update 123 --budget-tokens 20000 --budget-minutes 180

# Resume with new constraints
penguin task resume 123
```

#### Dependency Deadlocks
```bash
# Check for circular dependencies
penguin task validate-dependencies --project "My Project"

# Visualize dependency graph
penguin task graph --project "My Project" --output deps.png

# Break circular dependency
penguin task remove-dependency 123 456
```

#### Tool Permission Issues
```bash
# Check what tools task is trying to use
penguin task logs 123 --filter tool_usage

# Update allowed tools
penguin task update 123 --allowed-tools "file_operations,web_search,code_execution"

# Restart task with new permissions
penguin task restart 123
```

### Task Recovery Strategies

#### Checkpoint and Resume
```python
# Automatic checkpointing during long tasks
tm.enable_auto_checkpoint(task_id=123, interval_minutes=15)

# Manual checkpoint at safe points
tm.create_checkpoint(task_id=123, description="Completed database setup")

# Resume from checkpoint if task fails
if tm.get_task(123).status == TaskStatus.FAILED:
    latest_checkpoint = tm.get_latest_checkpoint(task_id=123)
    tm.resume_from_checkpoint(task_id=123, checkpoint_id=latest_checkpoint.id)
```

#### Task Splitting
```python
# Split overly complex task into smaller pieces
if task.estimated_complexity > 0.8:
    subtasks = tm.split_task(
        task_id=task.id,
        split_strategy="complexity_based",
        max_subtask_complexity=0.5
    )
    
    # Execute subtasks individually
    for subtask in subtasks:
        tm.start_task(subtask.id)
```

#### Error Recovery
```python
from penguin.project import ErrorRecovery

# Automatic error recovery strategies
recovery = ErrorRecovery()

@recovery.handler("TokenLimitExceeded")
def handle_token_limit(task, error):
    # Increase token budget and retry
    tm.update_task_constraints(
        task.id,
        max_output_tokens=task.resource_constraints.max_output_tokens * 1.5
    )
    return "retry"

@recovery.handler("ToolPermissionDenied")
def handle_permission_error(task, error):
    # Request human intervention
    return "request_human_approval"
```

## Best Practices Summary

### Task Design
1. **Clear Objectives**: Every task should have a clear, measurable goal
2. **Appropriate Scope**: Neither too large nor too small
3. **Resource Planning**: Set realistic budgets based on complexity
4. **Tool Selection**: Only allow necessary tools for security
5. **Dependency Management**: Model real-world constraints accurately

### Execution Management  
1. **Progress Monitoring**: Track execution in real-time
2. **Resource Monitoring**: Watch token and time usage
3. **Error Handling**: Implement recovery strategies
4. **Checkpointing**: Save progress for long-running tasks
5. **Quality Gates**: Include review and approval steps

### Collaboration
1. **Agent Selection**: Match agents to task requirements
2. **Handoff Protocols**: Clear interfaces between agents
3. **Human Oversight**: Include human review for critical tasks
4. **Documentation**: Maintain clear execution records
5. **Feedback Loops**: Learn from completed tasks

For more advanced task management patterns, see the [Project Management Guide](project_management.md) and [API Reference](../api_reference/project_api.md).

