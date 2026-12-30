# MCP Tool Catalog

## Status

- Created: 2026-05-04
- Scope: currently implemented Penguin MCP server tools

## Exposure Classes

| Class | Meaning |
| --- | --- |
| default-on | exposed when Penguin MCP server starts normally |
| runtime-gated | exposed only with `--allow-runtime-tools` |
| mutating | can change project/task/runtime state |
| dry-run default | mutation requires explicit `dry_run=false` |

## Safe Workspace Tools

Default-on, read-oriented.

| Tool | Mutates | Notes |
| --- | --- | --- |
| `read_file` | no | Read workspace file content |
| `list_files` | no | List files/directories |
| `find_file` | no | Find files by name/glob |
| `grep_search` | no | Search workspace text |
| `analyze_project` | no | AST/project analysis |

## Project Management Tools

Default-on.

| Tool | Mutates | Notes |
| --- | --- | --- |
| `penguin_pm_list_projects` | no | List projects with optional status filter |
| `penguin_pm_create_project` | yes | Create project |
| `penguin_pm_get_project` | no | Get project by ID; can include tasks |
| `penguin_pm_list_tasks` | no | Filter by project, status, parent, phase and readiness |
| `penguin_pm_create_task` | yes | Create a task with constraints and Blueprint fields |
| `penguin_pm_get_task` | no | Get task by ID |
| `penguin_pm_update_task` | yes | Preview by default and apply by matching task version |

`readiness` accepts `ready` for schedulable tasks with satisfied dependencies,
`blocked` for active tasks awaiting an answer, unblock or dependency, and
`not_ready` for occupied or otherwise ineligible tasks. Dependency checks still
include prerequisites outside the selected subset.

To preview a change, supply `task_id` and `changes`. To apply the same change,
send `dry_run: false` and the exact `expected_updated_at` from the preview.
Include `project_id` to require project membership. Re-read the task after a
version conflict.

- Batch `metadata`, `dependency_specs` and `recipe` for an idle pending task.
  Metadata merges into `metadata.annotations`, keeping runtime controls intact.
  Dependency specs replace the complete upstream list. An `artifact_ready`
  edge requires `artifact_key`. Recipes must exist in the linked Blueprint.
  An explicit null clears a recipe when acceptance checks permit it.
- Submit `artifact_evidence` separately as one object. The project manager
  assigns its producer and verifies any requested validity against the file.
- Submit `phase` (`blocked` or `pending`) or `status` (`active`, `cancelled`
  or `archived`) separately. State transitions remain subject to lifecycle
  rules. Running tasks, open clarifications and pending reviews reject edits.

## Blueprint Tools

Default-on.

| Tool | Mutates | Dry-Run Default | Notes |
| --- | --- | --- | --- |
| `penguin_blueprint_lint` | no | n/a | Parse/lint Blueprint file or inline content |
| `penguin_blueprint_graph` | no | n/a | Return nodes/edges and optional DOT |
| `penguin_blueprint_status` | no | n/a | Report Blueprint-derived project/task DAG state |
| `penguin_blueprint_sync` | yes | yes | Sync Blueprint into PM tasks; refuses lint errors |

## RunMode Tools

Runtime-gated with `--allow-runtime-tools`.

| Tool | Mutates | Notes |
| --- | --- | --- |
| `penguin_runmode_capabilities` | no | Reports runtime support and caveats |
| `penguin_runmode_list_jobs` | no | Merges ProjectStorage-backed durable jobs with live in-process jobs |
| `penguin_runmode_get_job` | no | Inspect merged durable + live job record |
| `penguin_runmode_start_task` | yes | Starts background RunMode task job |
| `penguin_runmode_start_project` | yes | Starts background project-scoped execution |
| `penguin_runmode_cancel_job` | yes | Cooperative cancellation; not hard thread kill |
| `penguin_runmode_resume_clarification` | yes | Resume waiting clarification flow |

## Dynamic audit tools

These [read-only audit tools](../system/dynamic-workflows.md) use the stdio
transport, `--allow-runtime-tools` and the user's `orchestration.dynamic_workflows.enabled`
setting. Each server uses the primary source session selected at startup.

| Tool | Effect |
| --- | --- |
| `penguin_workflow_plan_dynamic` | Request a draft audit plan and persist it for review |
| `penguin_workflow_start_dynamic` | Ask the operator to confirm the workflow ID and plan digest before dispatch |
| `penguin_workflow_get` | Read the status, steps, charges and report |
| `penguin_workflow_list` | List recent audit runs for the selected source |
| `penguin_workflow_signal` | Pause or cancel, or ask for confirmation to resume or inject feedback |
| `penguin_workflow_artifacts` | Return structured evidence references and content digests |

## ITUV Tools

Runtime-gated with `--allow-runtime-tools`.

| Tool | Mutates | Dry-Run Default | Notes |
| --- | --- | --- | --- |
| `penguin_ituv_capabilities` | no | n/a | Statuses, phases, transitions, dependency policies |
| `penguin_ituv_status` | no | n/a | Project/task ITUV status, readiness, artifact evidence |
| `penguin_ituv_frontier` | no | n/a | Dependency-aware ready task frontier |
| `penguin_ituv_signal` | yes | yes | `set_status`, `set_phase`, `block`, `unblock` with guards |
| `penguin_ituv_mark_ready_for_review` | yes | yes | ProjectManager-owned bridge to `phase=done` + `status=pending_review` |
| `penguin_ituv_record_artifact` | yes | yes | Validate and attach artifact evidence through ProjectManager |

## External MCP Host Tools

When Penguin consumes external MCP servers, names use:

```text
mcp__<server>__<tool>
```

Examples:

- `mcp__chrome_devtools__navigate`
- `mcp__chrome_devtools__evaluate`
- `mcp__everything__echo`

These route through Penguin's ToolManager. The `metadata.mcp_approval` object
identifies the server, original tool name, transport, risk label, approval mode
and whether the server requires an additional prompt. Set
[`default_tools_approval_mode`](../system/mcp.md#host-tool-policy-and-output-caps)
per server. The default is `auto`.

## Streamable HTTP catalog

The [local HTTP transport](../system/mcp.md#local-streamable-http-server)
exposes only `read_file`, `list_files`, `find_file`, `grep_search` and
`analyze_project` within the selected tool root. Search is file-only.
The remaining Penguin server tools in this reference require stdio.

## Session / Context / Evidence Tools

Default-on, read-only surfaces for handoff and audit.

| Tool | Purpose | Mutates | Gated |
|---|---|---:|---:|
| `penguin_session_list` | List Penguin sessions. | No | No |
| `penguin_session_summary` | Return compact recent session message previews. | No | No |
| `penguin_artifacts_list` | List task artifact evidence. | No | No |
| `penguin_checkpoints_list` | List conversation checkpoints and stats. | No | No |

### Operator-approved restore

`penguin_checkpoint_restore` requires
[`--allow-checkpoint-restore SESSION_ID`](../system/mcp.md#restoring-a-checkpoint)
on a trusted stdio host. It accepts `session_id`, `checkpoint_id`, and an
optional `dry_run` boolean that defaults to `true`. Applying changes requires
a separate interactive confirmation. Successful writes return
`backup_checkpoint_id` for undo.

## MCP Resources And Prompts

Resources are read-only MCP resources, not tools:

| URI | Purpose |
|---|---|
| `penguin://projects` | List projects. |
| `penguin://project/{project_id}` | Return one project and tasks. |
| `penguin://task/{task_id}` | Return one task lifecycle payload. |
| `penguin://session/{session_id}/summary` | Return compact session handoff context. |
| `penguin://docs-cache/{source}/{page}` | Read cached docs pages under `context/docs_cache`. |

Prompts:

- `penguin_task_brief`
- `penguin_blueprint_outline`
- `penguin_runmode_handoff`


## Remote MCP Client Transport Support

For Penguin-as-host/client, configured external MCP servers may use:

- `stdio`
- `streamable_http`
- `sse`

Remote servers require `url`. Resolve secrets from the environment with
`bearer_token_env_var` or `env_http_headers`, or configure
[desktop OAuth](../system/mcp.md#desktop-oauth) for a supported HTTPS server.

## JSON tool examples

Each entry pairs the `arguments` object sent with MCP `tools/call` with the
complete `result` text returned by that tool, decoded as JSON where applicable.
For example, the first request uses the following protocol envelope.

```json
{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"read_file","arguments":{"path":"guide.py"}}}
```

Use the values from your actual replies for IDs, timestamps and digests.
This example host uses a temporary checkout with one Python file, an existing
Audit project and a new Guide project. Paths, IDs, timestamps, versions and
digests are normalized for display. The server runs over stdio with runtime
tools, dynamic audits and one checkpoint restore session explicitly enabled.
Each group can be expanded for its complete examples.

<details>
<summary>Workspace files</summary>

The working directory is `/demo/repository`. These five tools are also available on the loopback HTTP transport.

### `read_file`

```json
{"arguments":{"path":"guide.py"},"result":"print(\"Hello\")\n"}
```

### `list_files`

```json
{
  "arguments": {"path":"."},
  "result": "Files in: /demo/repository\n\ncontext/\nguide.py (15 bytes)"
}
```

### `find_file`

```json
{
  "arguments": {"filename":"*.py","search_path":"."},
  "result": "Found 1 matches for '*.py' in: /demo/repository\n\n  guide.py (15 bytes)"
}
```

### `grep_search`

```json
{
  "arguments": {"pattern":"Hello","scope":"files"},
  "result": [
    {
      "type": "text",
      "source": "files",
      "match": "print(\"Hello\")",
      "text": "File: /demo/repository/guide.py\nLine: 1\nContent: print(\"Hello\")\nMatch: print(\"Hello\")",
      "path": "/demo/repository/guide.py",
      "line": 1
    }
  ]
}
```

### `analyze_project`

```json
{
  "arguments": {"directory":".","format":"json"},
  "result": {
    "directory": "/demo/repository",
    "discovery": "walk",
    "gitignore_applied": false,
    "respect_gitignore": true,
    "inventory": {
      "files": 1,
      "files_read": 1,
      "lines": 1,
      "by_language": {"Python":{"files":1,"files_read":1,"lines":1}}
    },
    "python": {
      "files_analyzed": 1,
      "lines": 1,
      "functions": 0,
      "classes": 0,
      "most_common_imports": [],
      "largest_files": [{"path":"guide.py","lines":1,"functions":0,"classes":0}]
    },
    "skipped": {
      "directory_count": 0,
      "directory_reasons": {},
      "directories": [],
      "file_reasons": {},
      "unsupported_extensions": {}
    },
    "diagnostic_count": 0,
    "diagnostics": []
  }
}
```

</details>

<details>
<summary>Projects and tasks</summary>

The project and task creation examples write to the example database. The task edit returns a preview. Copy its `expected_updated_at` into the same request with `dry_run` set to `false` to apply the change.

### `penguin_pm_list_projects`

```json
{
  "arguments": {"status":"active"},
  "result": {
    "projects": [
      {
        "id": "0000000000000001",
        "name": "Audit",
        "description": "Review",
        "status": "active",
        "workspace_path": "/demo/repository",
        "context_path": "/demo/repository/context",
        "tags": [],
        "priority": 0,
        "budget_tokens": null,
        "budget_minutes": null,
        "start_date": null,
        "due_date": null,
        "created_at": "2026-01-01T12:00:00",
        "updated_at": "2026-01-01T12:00:00",
        "metadata": {}
      }
    ]
  }
}
```

### `penguin_pm_create_project`

```json
{
  "arguments": {"name":"Guide","description":"Local setup"},
  "result": {
    "project": {
      "id": "0000000000000002",
      "name": "Guide",
      "description": "Local setup",
      "status": "active",
      "workspace_path": "/demo/workspace/projects/0000000000000002",
      "context_path": "/demo/workspace/projects/0000000000000002/context",
      "tags": [],
      "priority": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "start_date": null,
      "due_date": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    }
  }
}
```

### `penguin_pm_get_project`

```json
{
  "arguments": {"project_id":"0000000000000002"},
  "result": {
    "project": {
      "id": "0000000000000002",
      "name": "Guide",
      "description": "Local setup",
      "status": "active",
      "workspace_path": "/demo/workspace/projects/0000000000000002",
      "context_path": "/demo/workspace/projects/0000000000000002/context",
      "tags": [],
      "priority": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "start_date": null,
      "due_date": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {},
      "tasks": []
    }
  }
}
```

### `penguin_pm_create_task`

```json
{
  "arguments": {"project_id":"0000000000000002","title":"Write the introduction"},
  "result": {
    "task": {
      "id": "0000000000000003",
      "project_id": "0000000000000002",
      "title": "Write the introduction",
      "description": "Write the introduction",
      "status": "active",
      "phase": "pending",
      "priority": 1,
      "parent_task_id": null,
      "dependencies": [],
      "dependency_specs": [],
      "artifact_evidence": [],
      "recipe": null,
      "clarification_requests": [],
      "tags": [],
      "due_date": null,
      "progress": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "allowed_tools": null,
      "acceptance_criteria": [],
      "definition_of_done": null,
      "blueprint_id": null,
      "blueprint_source": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    }
  }
}
```

### `penguin_pm_get_task`

```json
{
  "arguments": {"task_id":"0000000000000003"},
  "result": {
    "task": {
      "id": "0000000000000003",
      "project_id": "0000000000000002",
      "title": "Write the introduction",
      "description": "Write the introduction",
      "status": "active",
      "phase": "pending",
      "priority": 1,
      "parent_task_id": null,
      "dependencies": [],
      "dependency_specs": [],
      "artifact_evidence": [],
      "recipe": null,
      "clarification_requests": [],
      "tags": [],
      "due_date": null,
      "progress": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "allowed_tools": null,
      "acceptance_criteria": [],
      "definition_of_done": null,
      "blueprint_id": null,
      "blueprint_source": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    }
  }
}
```

### `penguin_pm_list_tasks`

```json
{
  "arguments": {"project_id":"0000000000000002","readiness":"ready"},
  "result": {
    "tasks": [
      {
        "id": "0000000000000003",
        "project_id": "0000000000000002",
        "title": "Write the introduction",
        "description": "Write the introduction",
        "status": "active",
        "phase": "pending",
        "priority": 1,
        "parent_task_id": null,
        "dependencies": [],
        "dependency_specs": [],
        "artifact_evidence": [],
        "recipe": null,
        "clarification_requests": [],
        "tags": [],
        "due_date": null,
        "progress": 0,
        "budget_tokens": null,
        "budget_minutes": null,
        "allowed_tools": null,
        "acceptance_criteria": [],
        "definition_of_done": null,
        "blueprint_id": null,
        "blueprint_source": null,
        "created_at": "2026-01-01T12:00:00",
        "updated_at": "2026-01-01T12:00:00",
        "metadata": {}
      }
    ]
  }
}
```

### `penguin_pm_update_task`

```json
{
  "arguments": {"task_id":"0000000000000003","changes":{"metadata":{"audience":"developers"}}},
  "result": {
    "status": "dry_run",
    "expected_updated_at": "2026-01-01T12:00:00",
    "task": {
      "id": "0000000000000003",
      "project_id": "0000000000000002",
      "title": "Write the introduction",
      "description": "Write the introduction",
      "status": "active",
      "phase": "pending",
      "priority": 1,
      "parent_task_id": null,
      "dependencies": [],
      "dependency_specs": [],
      "artifact_evidence": [],
      "recipe": null,
      "clarification_requests": [],
      "tags": [],
      "due_date": null,
      "progress": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "allowed_tools": null,
      "acceptance_criteria": [],
      "definition_of_done": null,
      "blueprint_id": null,
      "blueprint_source": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {"annotations":{"audience":"developers"}}
    }
  }
}
```

</details>

<details>
<summary>Blueprints</summary>

The inline Blueprint deliberately omits an estimate. Lint reports a warning and the sync preview leaves the project unchanged.

### `penguin_blueprint_lint`

```json
{
  "arguments": {
    "content": "title: Guide\nproject_key: GUIDE\nitems:\n  - id: INTRO\n    title: Write the introduction\n    description: Explain local setup\n    acceptance_criteria: [The command runs]\n",
    "format": "yaml"
  },
  "result": {
    "source": "inline-blueprint",
    "blueprint": {
      "title": "Guide",
      "project_key": "GUIDE",
      "version": "0.1.0",
      "status": "draft",
      "item_count": 1,
      "labels": [],
      "owners": [],
      "ituv_enabled": true,
      "default_agent_role": "implementer",
      "default_required_tools": [],
      "default_skills": [],
      "recipes": [],
      "validation": []
    },
    "diagnostics": {
      "has_errors": false,
      "has_warnings": true,
      "diagnostics": [
        {
          "code": "BP-LINT-103",
          "severity": "warning",
          "message": "Task INTRO is missing an estimate",
          "source": "inline-blueprint",
          "line": null,
          "task_id": "INTRO",
          "suggestion": "Add estimate metadata to improve scheduling quality."
        }
      ],
      "error_count": 0,
      "warning_count": 1
    }
  }
}
```

### `penguin_blueprint_graph`

```json
{
  "arguments": {
    "content": "title: Guide\nproject_key: GUIDE\nitems:\n  - id: INTRO\n    title: Write the introduction\n    description: Explain local setup\n    acceptance_criteria: [The command runs]\n",
    "format": "yaml"
  },
  "result": {
    "source": "inline-blueprint",
    "blueprint": {
      "title": "Guide",
      "project_key": "GUIDE",
      "version": "0.1.0",
      "status": "draft",
      "item_count": 1,
      "labels": [],
      "owners": [],
      "ituv_enabled": true,
      "default_agent_role": "implementer",
      "default_required_tools": [],
      "default_skills": [],
      "recipes": [],
      "validation": []
    },
    "graph": {
      "nodes": [
        {
          "id": "INTRO",
          "title": "Write the introduction",
          "priority": "medium",
          "acceptance_criteria_count": 1,
          "parallelizable": false,
          "batch": null,
          "recipe": null
        }
      ],
      "edges": []
    }
  }
}
```

### `penguin_blueprint_sync`

```json
{
  "arguments": {
    "content": "title: Guide\nproject_key: GUIDE\nitems:\n  - id: INTRO\n    title: Write the introduction\n    description: Explain local setup\n    acceptance_criteria: [The command runs]\n",
    "format": "yaml",
    "project_id": "0000000000000002"
  },
  "result": {
    "status": "dry_run",
    "source": "inline-blueprint",
    "blueprint": {
      "title": "Guide",
      "project_key": "GUIDE",
      "version": "0.1.0",
      "status": "draft",
      "item_count": 1,
      "labels": [],
      "owners": [],
      "ituv_enabled": true,
      "default_agent_role": "implementer",
      "default_required_tools": [],
      "default_skills": [],
      "recipes": [],
      "validation": []
    },
    "diagnostics": {
      "has_errors": false,
      "has_warnings": true,
      "diagnostics": [
        {
          "code": "BP-LINT-103",
          "severity": "warning",
          "message": "Task INTRO is missing an estimate",
          "source": "inline-blueprint",
          "line": null,
          "task_id": "INTRO",
          "suggestion": "Add estimate metadata to improve scheduling quality."
        }
      ],
      "error_count": 0,
      "warning_count": 1
    },
    "would_create_project": false,
    "project_id": "0000000000000002",
    "options": {"create_missing":true,"update_existing":false},
    "sync": {
      "project_id": "0000000000000002",
      "blueprint_title": "Guide",
      "created": ["INTRO"],
      "updated": [],
      "skipped": [],
      "total_items": 1
    },
    "project": {
      "id": "0000000000000002",
      "name": "Guide",
      "description": "Local setup",
      "status": "active",
      "workspace_path": "/demo/workspace/projects/0000000000000002",
      "context_path": "/demo/workspace/projects/0000000000000002/context",
      "tags": [],
      "priority": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "start_date": null,
      "due_date": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    }
  }
}
```

### `penguin_blueprint_status`

```json
{
  "arguments": {"project_id":"0000000000000002"},
  "result": {
    "project_id": "0000000000000002",
    "project_name": "Guide",
    "stats": {
      "project_id": "0000000000000002",
      "total_tasks": 1,
      "total_edges": 0,
      "status_counts": {"active":1},
      "phase_counts": {"pending":1},
      "ready_count": 1,
      "ready_task_ids": ["0000000000000003"],
      "critical_path_length": 1,
      "critical_path": ["0000000000000003"],
      "is_acyclic": true
    },
    "blueprint_task_count": 0,
    "blueprint_ids": []
  }
}
```

</details>

<details>
<summary>ITUV lifecycle and evidence</summary>

Read the current frontier before attempting a change. These mutation examples return previews.

### `penguin_ituv_capabilities`

```json
{
  "arguments": {},
  "result": {
    "slice": "4B",
    "read_only": false,
    "mutation_tools_exposed": true,
    "tools": [
      "penguin_ituv_capabilities",
      "penguin_ituv_status",
      "penguin_ituv_frontier",
      "penguin_ituv_signal",
      "penguin_ituv_mark_ready_for_review",
      "penguin_ituv_record_artifact"
    ],
    "phases": ["pending","implement","test","use","verify","done","blocked"],
    "statuses": [
      "active",
      "running",
      "pending_review",
      "completed",
      "cancelled",
      "failed",
      "archived"
    ],
    "status_transitions": {
      "active": ["running","cancelled","archived"],
      "running": ["active","failed","pending_review","cancelled"],
      "pending_review": ["active","completed","cancelled","failed"],
      "completed": ["active","archived"],
      "cancelled": ["active","archived"],
      "failed": ["active","archived"],
      "archived": ["active"]
    },
    "phase_transitions": {
      "pending": ["implement","blocked"],
      "implement": ["test","blocked","pending"],
      "test": ["use","verify","blocked","implement"],
      "use": ["verify","blocked","test"],
      "verify": ["test","use","done","blocked"],
      "blocked": ["pending","implement","test","use","verify"],
      "done": []
    },
    "dependency_policies": ["completion_required","review_ready_ok","artifact_ready"],
    "dependency_readiness_rules": {
      "completion_required": "Unlocks only when upstream status is completed.",
      "review_ready_ok": "Unlocks when upstream phase is done and status is pending_review or completed.",
      "artifact_ready": "Unlocks when valid matching artifact evidence exists on the upstream dependency task."
    },
    "known_gaps": [
      "Mutations default to dry_run=true. Set dry_run=false to apply.",
      "Task-specific readiness uses current ProjectManager dependency semantics.",
      "Approval requires the local review command or API."
    ]
  }
}
```

### `penguin_ituv_status`

```json
{
  "arguments": {"project_id":"0000000000000002","include_ready":false},
  "result": {
    "scope": {"project_id":"0000000000000002","task_id":null},
    "capabilities": {
      "slice": "4B",
      "read_only": false,
      "mutation_tools_exposed": true,
      "tools": [
        "penguin_ituv_capabilities",
        "penguin_ituv_status",
        "penguin_ituv_frontier",
        "penguin_ituv_signal",
        "penguin_ituv_mark_ready_for_review",
        "penguin_ituv_record_artifact"
      ],
      "phases": ["pending","implement","test","use","verify","done","blocked"],
      "statuses": [
        "active",
        "running",
        "pending_review",
        "completed",
        "cancelled",
        "failed",
        "archived"
      ],
      "status_transitions": {
        "active": ["running","cancelled","archived"],
        "running": ["active","failed","pending_review","cancelled"],
        "pending_review": ["active","completed","cancelled","failed"],
        "completed": ["active","archived"],
        "cancelled": ["active","archived"],
        "failed": ["active","archived"],
        "archived": ["active"]
      },
      "phase_transitions": {
        "pending": ["implement","blocked"],
        "implement": ["test","blocked","pending"],
        "test": ["use","verify","blocked","implement"],
        "use": ["verify","blocked","test"],
        "verify": ["test","use","done","blocked"],
        "blocked": ["pending","implement","test","use","verify"],
        "done": []
      },
      "dependency_policies": ["completion_required","review_ready_ok","artifact_ready"],
      "dependency_readiness_rules": {
        "completion_required": "Unlocks only when upstream status is completed.",
        "review_ready_ok": "Unlocks when upstream phase is done and status is pending_review or completed.",
        "artifact_ready": "Unlocks when valid matching artifact evidence exists on the upstream dependency task."
      },
      "known_gaps": [
        "Mutations default to dry_run=true. Set dry_run=false to apply.",
        "Task-specific readiness uses current ProjectManager dependency semantics.",
        "Approval requires the local review command or API."
      ]
    },
    "project": {
      "id": "0000000000000002",
      "name": "Guide",
      "description": "Local setup",
      "status": "active",
      "workspace_path": "/demo/workspace/projects/0000000000000002",
      "context_path": "/demo/workspace/projects/0000000000000002/context",
      "tags": [],
      "priority": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "start_date": null,
      "due_date": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    },
    "dag": {
      "project_id": "0000000000000002",
      "total_tasks": 1,
      "total_edges": 0,
      "status_counts": {"active":1},
      "phase_counts": {"pending":1},
      "ready_count": 1,
      "ready_task_ids": ["0000000000000003"],
      "critical_path_length": 1,
      "critical_path": ["0000000000000003"],
      "is_acyclic": true
    },
    "blocked_ready_candidates": []
  }
}
```

### `penguin_ituv_frontier`

```json
{
  "arguments": {"project_id":"0000000000000002"},
  "result": {
    "project": {
      "id": "0000000000000002",
      "name": "Guide",
      "description": "Local setup",
      "status": "active",
      "workspace_path": "/demo/workspace/projects/0000000000000002",
      "context_path": "/demo/workspace/projects/0000000000000002/context",
      "tags": [],
      "priority": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "start_date": null,
      "due_date": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    },
    "ready_count": 1,
    "ready_tasks": [
      {
        "id": "0000000000000003",
        "project_id": "0000000000000002",
        "title": "Write the introduction",
        "description": "Write the introduction",
        "status": "active",
        "phase": "pending",
        "priority": 1,
        "parent_task_id": null,
        "dependencies": [],
        "dependency_specs": [],
        "artifact_evidence": [],
        "recipe": null,
        "clarification_requests": [],
        "tags": [],
        "due_date": null,
        "progress": 0,
        "budget_tokens": null,
        "budget_minutes": null,
        "allowed_tools": null,
        "acceptance_criteria": [],
        "definition_of_done": null,
        "blueprint_id": null,
        "blueprint_source": null,
        "created_at": "2026-01-01T12:00:00",
        "updated_at": "2026-01-01T12:00:00",
        "metadata": {}
      }
    ],
    "next_task": {
      "id": "0000000000000003",
      "project_id": "0000000000000002",
      "title": "Write the introduction",
      "description": "Write the introduction",
      "status": "active",
      "phase": "pending",
      "priority": 1,
      "parent_task_id": null,
      "dependencies": [],
      "dependency_specs": [],
      "artifact_evidence": [],
      "recipe": null,
      "clarification_requests": [],
      "tags": [],
      "due_date": null,
      "progress": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "allowed_tools": null,
      "acceptance_criteria": [],
      "definition_of_done": null,
      "blueprint_id": null,
      "blueprint_source": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    },
    "dag": {
      "project_id": "0000000000000002",
      "total_tasks": 1,
      "total_edges": 0,
      "status_counts": {"active":1},
      "phase_counts": {"pending":1},
      "ready_count": 1,
      "ready_task_ids": ["0000000000000003"],
      "critical_path_length": 1,
      "critical_path": ["0000000000000003"],
      "is_acyclic": true
    },
    "blocked_ready_candidates": []
  }
}
```

### `penguin_ituv_signal`

```json
{
  "arguments": {"task_id":"0000000000000003","action":"block","reason":"Waiting for examples"},
  "result": {
    "status": "dry_run",
    "task_id": "0000000000000003",
    "action": "block",
    "dry_run": true,
    "before": {
      "id": "0000000000000003",
      "project_id": "0000000000000002",
      "title": "Write the introduction",
      "description": "Write the introduction",
      "status": "active",
      "phase": "pending",
      "priority": 1,
      "parent_task_id": null,
      "dependencies": [],
      "dependency_specs": [],
      "artifact_evidence": [],
      "recipe": null,
      "clarification_requests": [],
      "tags": [],
      "due_date": null,
      "progress": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "allowed_tools": null,
      "acceptance_criteria": [],
      "definition_of_done": null,
      "blueprint_id": null,
      "blueprint_source": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    },
    "would_apply": {"phase":"blocked"}
  }
}
```

### `penguin_ituv_mark_ready_for_review`

```json
{
  "arguments": {"task_id":"0000000000000003","response":"Ready for review"},
  "result": {
    "status": "dry_run",
    "task_id": "0000000000000003",
    "action": "mark_ready_for_review",
    "dry_run": true,
    "before": {
      "id": "0000000000000003",
      "project_id": "0000000000000002",
      "title": "Write the introduction",
      "description": "Write the introduction",
      "status": "active",
      "phase": "pending",
      "priority": 1,
      "parent_task_id": null,
      "dependencies": [],
      "dependency_specs": [],
      "artifact_evidence": [],
      "recipe": null,
      "clarification_requests": [],
      "tags": [],
      "due_date": null,
      "progress": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "allowed_tools": null,
      "acceptance_criteria": [],
      "definition_of_done": null,
      "blueprint_id": null,
      "blueprint_source": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    },
    "would_apply": {"status":"pending_review","phase":"done"}
  }
}
```

### `penguin_ituv_record_artifact`

```json
{
  "arguments": {"task_id":"0000000000000003","key":"guide","kind":"file","path":"guide.py"},
  "result": {
    "status": "dry_run",
    "task_id": "0000000000000003",
    "action": "record_artifact",
    "dry_run": true,
    "artifact": {
      "key": "guide",
      "kind": "file",
      "path": "guide.py",
      "producer_task_id": "0000000000000003",
      "created_at": "2026-01-01T12:00:00+00:00",
      "valid": false,
      "metadata": {}
    },
    "before": {
      "id": "0000000000000003",
      "project_id": "0000000000000002",
      "title": "Write the introduction",
      "description": "Write the introduction",
      "status": "active",
      "phase": "pending",
      "priority": 1,
      "parent_task_id": null,
      "dependencies": [],
      "dependency_specs": [],
      "artifact_evidence": [],
      "recipe": null,
      "clarification_requests": [],
      "tags": [],
      "due_date": null,
      "progress": 0,
      "budget_tokens": null,
      "budget_minutes": null,
      "allowed_tools": null,
      "acceptance_criteria": [],
      "definition_of_done": null,
      "blueprint_id": null,
      "blueprint_source": null,
      "created_at": "2026-01-01T12:00:00",
      "updated_at": "2026-01-01T12:00:00",
      "metadata": {}
    }
  }
}
```

</details>

<details>
<summary>RunMode jobs</summary>

The examples show admission receipts before workers start. Cancellation is cooperative. A locally persisted job recovered without its original worker is visible but cannot be controlled.

### `penguin_runmode_capabilities`

```json
{
  "arguments": {},
  "result": {
    "runtime_tools_enabled": true,
    "slice": "5B",
    "tools": {
      "available": [
        "penguin_runmode_capabilities",
        "penguin_runmode_list_jobs",
        "penguin_runmode_get_job",
        "penguin_runmode_start_task",
        "penguin_runmode_start_project",
        "penguin_runmode_cancel_job",
        "penguin_runmode_resume_clarification"
      ],
      "not_yet_exposed": []
    },
    "start_supported": true,
    "cancel_supported": true,
    "hard_cancel_supported": false,
    "resume_clarification_supported": true,
    "registry": {
      "type": "project_storage_backed",
      "job_count": 0,
      "live_job_count": 0,
      "running_count": 0,
      "durable_job_count": 0,
      "orphaned_job_count": 0,
      "supports_start": true,
      "supports_cancel": true,
      "hard_cancel_supported": false,
      "durable": true
    },
    "core": {
      "has_core": true,
      "has_project_manager": true,
      "has_engine": true,
      "has_start_run_mode": false,
      "has_active_run_mode_instance": false,
      "runmode_active": false,
      "continuous_mode": false,
      "current_status_summary": null,
      "run_mode_current_task": null
    },
    "gaps": [
      "Cancellation is cooperative/best-effort; Python threads are not force-killed.",
      "Durable job records persist in ProjectStorage when ProjectManager is available.",
      "RunMode execution is model-dependent and remains explicitly gated."
    ]
  }
}
```

### `penguin_runmode_start_task`

```json
{
  "arguments": {"task_id":"0000000000000003"},
  "result": {
    "job": {
      "job_id": "00000000-0000-4000-8000-000000000004",
      "kind": "task",
      "status": "pending",
      "project_id": "0000000000000002",
      "task_id": "0000000000000003",
      "session_id": null,
      "started_at": "2026-01-01T12:00:00+00:00",
      "updated_at": "2026-01-01T12:00:00+00:00",
      "finished_at": null,
      "result": null,
      "error": null,
      "metadata": {"project_lookup":null,"session_id":null,"directory":null,"durable":true},
      "cancel_requested": false,
      "cancel_requested_at": null,
      "cancel_signal_sent": false,
      "durable": true,
      "live": true,
      "controllable": true
    },
    "registry": {
      "type": "project_storage_backed",
      "job_count": 1,
      "live_job_count": 1,
      "running_count": 0,
      "durable_job_count": 1,
      "orphaned_job_count": 0,
      "supports_start": true,
      "supports_cancel": true,
      "hard_cancel_supported": false,
      "durable": true
    }
  }
}
```

### `penguin_runmode_list_jobs`

```json
{
  "arguments": {"project_id":"0000000000000002"},
  "result": {
    "jobs": [
      {
        "job_id": "00000000-0000-4000-8000-000000000004",
        "kind": "task",
        "status": "pending",
        "project_id": "0000000000000002",
        "task_id": "0000000000000003",
        "session_id": null,
        "parent_run_id": null,
        "attempt_number": 1,
        "agent_id": null,
        "environment_id": null,
        "heartbeat_at": "2026-01-01T12:00:00+00:00",
        "idempotency_key": null,
        "status_reason": null,
        "cancel_requested_at": null,
        "started_at": "2026-01-01T12:00:00+00:00",
        "updated_at": "2026-01-01T12:00:00+00:00",
        "finished_at": null,
        "cancel_requested": false,
        "cancel_reason": null,
        "result_summary": null,
        "result": null,
        "error": null,
        "metadata": {"project_lookup":null,"session_id":null,"directory":null,"durable":true},
        "durable": true,
        "live": true,
        "controllable": true,
        "cancel_signal_sent": false
      }
    ],
    "count": 1,
    "registry": {
      "type": "project_storage_backed",
      "job_count": 1,
      "live_job_count": 1,
      "running_count": 0,
      "durable_job_count": 1,
      "orphaned_job_count": 0,
      "supports_start": true,
      "supports_cancel": true,
      "hard_cancel_supported": false,
      "durable": true
    }
  }
}
```

### `penguin_runmode_get_job`

```json
{
  "arguments": {"job_id":"00000000-0000-4000-8000-000000000004"},
  "result": {
    "job": {
      "job_id": "00000000-0000-4000-8000-000000000004",
      "kind": "task",
      "status": "pending",
      "project_id": "0000000000000002",
      "task_id": "0000000000000003",
      "session_id": null,
      "parent_run_id": null,
      "attempt_number": 1,
      "agent_id": null,
      "environment_id": null,
      "heartbeat_at": "2026-01-01T12:00:00+00:00",
      "idempotency_key": null,
      "status_reason": null,
      "cancel_requested_at": null,
      "started_at": "2026-01-01T12:00:00+00:00",
      "updated_at": "2026-01-01T12:00:00+00:00",
      "finished_at": null,
      "cancel_requested": false,
      "cancel_reason": null,
      "result_summary": null,
      "result": null,
      "error": null,
      "metadata": {"project_lookup":null,"session_id":null,"directory":null,"durable":true},
      "durable": true,
      "live": true,
      "controllable": true,
      "cancel_signal_sent": false
    },
    "registry": {
      "type": "project_storage_backed",
      "job_count": 1,
      "live_job_count": 1,
      "running_count": 0,
      "durable_job_count": 1,
      "orphaned_job_count": 0,
      "supports_start": true,
      "supports_cancel": true,
      "hard_cancel_supported": false,
      "durable": true
    }
  }
}
```

### `penguin_runmode_cancel_job`

```json
{
  "arguments": {"job_id":"00000000-0000-4000-8000-000000000004","reason":"Change of plan"},
  "result": {
    "job": {
      "job_id": "00000000-0000-4000-8000-000000000004",
      "kind": "task",
      "status": "cancel_requested",
      "project_id": "0000000000000002",
      "task_id": "0000000000000003",
      "session_id": null,
      "started_at": "2026-01-01T12:00:00+00:00",
      "updated_at": "2026-01-01T12:00:00+00:00",
      "finished_at": null,
      "result": null,
      "error": null,
      "metadata": {
        "project_lookup": null,
        "session_id": null,
        "directory": null,
        "durable": true,
        "cancel_reason": "Change of plan"
      },
      "cancel_requested": true,
      "cancel_requested_at": "2026-01-01T12:00:00+00:00",
      "cancel_signal_sent": false,
      "durable": true,
      "live": true,
      "controllable": true
    },
    "cancel_requested": true,
    "cancel_signal_sent": false,
    "hard_cancel_supported": false,
    "message": "Cooperative cancellation requested. The job may still finish if the underlying RunMode path does not observe the signal.",
    "registry": {
      "type": "project_storage_backed",
      "job_count": 1,
      "live_job_count": 1,
      "running_count": 0,
      "durable_job_count": 1,
      "orphaned_job_count": 0,
      "supports_start": true,
      "supports_cancel": true,
      "hard_cancel_supported": false,
      "durable": true
    }
  }
}
```

### `penguin_runmode_start_project`

```json
{
  "arguments": {"project_id":"0000000000000002"},
  "result": {
    "job": {
      "job_id": "00000000-0000-4000-8000-000000000005",
      "kind": "project",
      "status": "pending",
      "project_id": "0000000000000002",
      "task_id": null,
      "session_id": null,
      "started_at": "2026-01-01T12:00:00+00:00",
      "updated_at": "2026-01-01T12:00:00+00:00",
      "finished_at": null,
      "result": null,
      "error": null,
      "metadata": {
        "project_lookup": "0000000000000002",
        "continuous": false,
        "time_limit": null,
        "session_id": null,
        "directory": null,
        "durable": true
      },
      "cancel_requested": false,
      "cancel_requested_at": null,
      "cancel_signal_sent": false,
      "durable": true,
      "live": true,
      "controllable": true
    },
    "registry": {
      "type": "project_storage_backed",
      "job_count": 2,
      "live_job_count": 2,
      "running_count": 0,
      "durable_job_count": 2,
      "orphaned_job_count": 0,
      "supports_start": true,
      "supports_cancel": true,
      "hard_cancel_supported": false,
      "durable": true
    }
  }
}
```

### `penguin_runmode_resume_clarification`

```json
{
  "arguments": {"task_id":"0000000000000003","answer":"Use Python 3.11"},
  "result": {
    "job": {
      "job_id": "00000000-0000-4000-8000-000000000006",
      "kind": "clarification_resume",
      "status": "pending",
      "project_id": "0000000000000002",
      "task_id": "0000000000000003",
      "session_id": null,
      "started_at": "2026-01-01T12:00:00+00:00",
      "updated_at": "2026-01-01T12:00:00+00:00",
      "finished_at": null,
      "result": null,
      "error": null,
      "metadata": {
        "project_lookup": null,
        "answered_by": null,
        "session_id": null,
        "directory": null,
        "durable": true
      },
      "cancel_requested": false,
      "cancel_requested_at": null,
      "cancel_signal_sent": false,
      "durable": true,
      "live": true,
      "controllable": true
    },
    "registry": {
      "type": "project_storage_backed",
      "job_count": 3,
      "live_job_count": 3,
      "running_count": 0,
      "durable_job_count": 3,
      "orphaned_job_count": 0,
      "supports_start": true,
      "supports_cancel": true,
      "hard_cancel_supported": false,
      "durable": true
    }
  }
}
```

</details>

<details>
<summary>Sessions, artifacts and checkpoints</summary>

The restore preview shows how much transcript history would be removed. It does not write the session.

### `penguin_session_list`

```json
{
  "arguments": {"limit":1},
  "result": {
    "sessions": [
      {
        "id": "session_20260101_120000_00000007",
        "slug": "session_20260101_120000_00000007",
        "projectID": "penguin",
        "directory": "/demo/repository",
        "agent_mode": "build",
        "title": "Review setup",
        "message_count": 3,
        "display_message_count": 3,
        "fallback_title": false,
        "version": "0.9.4",
        "time": {"created":1767268800000,"updated":1767268800000},
        "agent_id": "default",
        "modelSelection": {"ready":false,"sessionScoped":false,"source":"missing"}
      }
    ],
    "count": 1
  }
}
```

### `penguin_session_summary`

```json
{
  "arguments": {"session_id":"session_20260101_120000_00000007","message_limit":1},
  "result": {
    "session": {
      "id": "session_20260101_120000_00000007",
      "slug": "session_20260101_120000_00000007",
      "projectID": "penguin",
      "directory": "/demo/repository",
      "agent_mode": "build",
      "title": "Review setup",
      "message_count": 3,
      "display_message_count": 2,
      "fallback_title": false,
      "version": "0.9.4",
      "time": {"created":1767268800000,"updated":1767268800000},
      "providerID": "openai",
      "modelID": "gpt-5.2",
      "modelSelection": {
        "ready": true,
        "sessionScoped": false,
        "source": "global",
        "providerID": "openai",
        "modelID": "gpt-5.2",
        "qualifiedID": "openai/gpt-5.2",
        "providerSource": "global",
        "modelSource": "global"
      },
      "agent_id": "default"
    },
    "message_count_returned": 1,
    "message_limit": 1,
    "messages_preview": [
      {
        "id": "msg_00000008",
        "role": "assistant",
        "text_preview": "I reviewed the setup."
      }
    ],
    "summary": {
      "session_id": "session_20260101_120000_00000007",
      "title": "Review setup",
      "directory": "/demo/repository",
      "updated": 1767268800000,
      "last_user_message_preview": null
    }
  }
}
```

### `penguin_artifacts_list`

```json
{"arguments":{"task_id":"0000000000000003"},"result":{"artifacts":[],"count":0}}
```

### `penguin_checkpoints_list`

```json
{
  "arguments": {"session_id":"session_20260101_120000_00000007","limit":1},
  "result": {
    "checkpoints": [
      {
        "id": "cp_20260101_120000_00000009",
        "type": "manual",
        "created_at": "2026-01-01T12:00:00",
        "session_id": "session_20260101_120000_00000007",
        "message_count": 2,
        "name": null,
        "description": null,
        "auto": false
      }
    ],
    "count": 1,
    "stats": {}
  }
}
```

### `penguin_checkpoint_restore`

```json
{
  "arguments": {
    "session_id": "session_20260101_120000_00000007",
    "checkpoint_id": "cp_20260101_120000_00000009"
  },
  "result": {
    "dry_run": true,
    "session_id": "session_20260101_120000_00000007",
    "checkpoint_id": "cp_20260101_120000_00000009",
    "current_messages": 3,
    "restored_messages": 2
  }
}
```

</details>

<details>
<summary>Dynamic audits</summary>

The host declines the request to start the audit. The plan remains pending until the final cancel signal. No worker runs or produces artifacts.

### `penguin_workflow_plan_dynamic`

```json
{
  "arguments": {
    "objective": "Review the source files",
    "source_session_id": "session_20260101_120000_00000007",
    "project_id": "0000000000000001"
  },
  "result": {
    "workflow_id": "dyn_0000000000000000000000000000000a",
    "plan_digest": "000000000000000000000000000000000000000000000000000000000000000b",
    "approval_required": true,
    "risk_level": "low",
    "reviewers_required": 1,
    "max_dispatches": 5,
    "tools": [],
    "budget": {
      "max_agents": 8,
      "max_concurrent_agents": 3,
      "max_wall_clock_seconds": 900,
      "max_total_tokens": 65536
    },
    "steps": [
      {
        "step_id": "a",
        "kind": "explore",
        "title": "Setup",
        "prompt": "Check setup instructions.",
        "depends_on": [],
        "allowed_tools": [],
        "max_attempts": 2,
        "timeout_seconds": 120,
        "token_budget": 8192,
        "mutation_policy": "read_only"
      },
      {
        "step_id": "b",
        "kind": "explore",
        "title": "Examples",
        "prompt": "Review the sample output.",
        "depends_on": [],
        "allowed_tools": [],
        "max_attempts": 1,
        "timeout_seconds": 120,
        "token_budget": 8192,
        "mutation_policy": "read_only"
      },
      {
        "step_id": "reader",
        "kind": "review",
        "title": "Review",
        "prompt": "Review each finding.",
        "depends_on": ["a","b"],
        "allowed_tools": [],
        "max_attempts": 1,
        "timeout_seconds": 120,
        "token_budget": 8192,
        "mutation_policy": "read_only"
      },
      {
        "step_id": "final",
        "kind": "synthesize",
        "title": "Report",
        "prompt": "Write a short report.",
        "depends_on": ["reader"],
        "allowed_tools": [],
        "max_attempts": 1,
        "timeout_seconds": 120,
        "token_budget": 8192,
        "mutation_policy": "read_only"
      }
    ],
    "objective": "Review the source files",
    "project_id": "0000000000000001",
    "task_id": null,
    "source_session_id": "session_20260101_120000_00000007",
    "status": "awaiting_approval",
    "directory": "/demo/repository",
    "provider": "openai",
    "model": "gpt-5.2",
    "endpoint_digest": "000000000000000000000000000000000000000000000000000000000000000c",
    "scope_fingerprint": "000000000000000000000000000000000000000000000000000000000000000d"
  }
}
```

### `penguin_workflow_start_dynamic`

```json
{
  "arguments": {
    "workflow_id": "dyn_0000000000000000000000000000000a",
    "plan_digest": "000000000000000000000000000000000000000000000000000000000000000b"
  },
  "result": {"error":"workflow_rejected","message":"Operator approval was not granted"}
}
```

### `penguin_workflow_get`

```json
{
  "arguments": {"workflow_id":"dyn_0000000000000000000000000000000a"},
  "result": {
    "workflow_id": "dyn_0000000000000000000000000000000a",
    "plan_digest": "000000000000000000000000000000000000000000000000000000000000000b",
    "status": "awaiting_approval",
    "reason": null,
    "objective": "Review the source files",
    "project_id": "0000000000000001",
    "task_id": null,
    "source_session_id": "session_20260101_120000_00000007",
    "approved": false,
    "updated_at": "2026-01-01T12:00:00+00:00",
    "deadline": null,
    "budget": {
      "max_agents": 8,
      "max_concurrent_agents": 3,
      "max_wall_clock_seconds": 900,
      "max_total_tokens": 65536
    },
    "charged_tokens": 0,
    "steps": {"a":"pending","b":"pending","reader":"pending","final":"pending"},
    "runs": [
      {
        "run_id": "wfr_0000000000000000000000000000000e",
        "agent_id": "audit_0000000000000000000f",
        "step_id": "a",
        "attempt": 1,
        "status": "pending",
        "child_task_id": null,
        "session_id": null,
        "started_at": null,
        "finished_at": null,
        "reason": null,
        "charged_tokens": 0,
        "reported_tokens": null,
        "artifact_id": null
      },
      {
        "run_id": "wfr_00000000000000000000000000000010",
        "agent_id": "audit_00000000000000000011",
        "step_id": "b",
        "attempt": 1,
        "status": "pending",
        "child_task_id": null,
        "session_id": null,
        "started_at": null,
        "finished_at": null,
        "reason": null,
        "charged_tokens": 0,
        "reported_tokens": null,
        "artifact_id": null
      },
      {
        "run_id": "wfr_00000000000000000000000000000012",
        "agent_id": "audit_00000000000000000013",
        "step_id": "reader",
        "attempt": 1,
        "status": "pending",
        "child_task_id": null,
        "session_id": null,
        "started_at": null,
        "finished_at": null,
        "reason": null,
        "charged_tokens": 0,
        "reported_tokens": null,
        "artifact_id": null
      },
      {
        "run_id": "wfr_00000000000000000000000000000014",
        "agent_id": "audit_00000000000000000015",
        "step_id": "final",
        "attempt": 1,
        "status": "pending",
        "child_task_id": null,
        "session_id": null,
        "started_at": null,
        "finished_at": null,
        "reason": null,
        "charged_tokens": 0,
        "reported_tokens": null,
        "artifact_id": null
      }
    ],
    "artifacts": [],
    "report": null
  }
}
```

### `penguin_workflow_list`

```json
{
  "arguments": {"limit":1},
  "result": {
    "workflows": [
      {
        "workflow_id": "dyn_0000000000000000000000000000000a",
        "plan_digest": "000000000000000000000000000000000000000000000000000000000000000b",
        "status": "awaiting_approval",
        "reason": null,
        "objective": "Review the source files",
        "project_id": "0000000000000001",
        "task_id": null,
        "source_session_id": "session_20260101_120000_00000007",
        "approved": false,
        "updated_at": "2026-01-01T12:00:00+00:00",
        "deadline": null,
        "budget": {
          "max_agents": 8,
          "max_concurrent_agents": 3,
          "max_wall_clock_seconds": 900,
          "max_total_tokens": 65536
        },
        "charged_tokens": 0,
        "steps": {"a":"pending","b":"pending","reader":"pending","final":"pending"}
      }
    ]
  }
}
```

### `penguin_workflow_artifacts`

```json
{
  "arguments": {"workflow_id":"dyn_0000000000000000000000000000000a"},
  "result": {"artifacts":[]}
}
```

### `penguin_workflow_signal`

```json
{
  "arguments": {"workflow_id":"dyn_0000000000000000000000000000000a","signal":"cancel"},
  "result": {
    "workflow_id": "dyn_0000000000000000000000000000000a",
    "plan_digest": "000000000000000000000000000000000000000000000000000000000000000b",
    "status": "cancelled",
    "reason": "operator_cancel",
    "objective": "Review the source files",
    "project_id": "0000000000000001",
    "task_id": null,
    "source_session_id": "session_20260101_120000_00000007",
    "approved": false,
    "updated_at": "2026-01-01T12:00:00+00:00",
    "deadline": null,
    "budget": {
      "max_agents": 8,
      "max_concurrent_agents": 3,
      "max_wall_clock_seconds": 900,
      "max_total_tokens": 65536
    },
    "charged_tokens": 0,
    "steps": {"a":"cancelled","b":"cancelled","reader":"cancelled","final":"cancelled"},
    "runs": [
      {
        "run_id": "wfr_0000000000000000000000000000000e",
        "agent_id": "audit_0000000000000000000f",
        "step_id": "a",
        "attempt": 1,
        "status": "cancelled",
        "child_task_id": null,
        "session_id": null,
        "started_at": null,
        "finished_at": "2026-01-01T12:00:00+00:00",
        "reason": "not_dispatched",
        "charged_tokens": 0,
        "reported_tokens": null,
        "artifact_id": null
      },
      {
        "run_id": "wfr_00000000000000000000000000000010",
        "agent_id": "audit_00000000000000000011",
        "step_id": "b",
        "attempt": 1,
        "status": "cancelled",
        "child_task_id": null,
        "session_id": null,
        "started_at": null,
        "finished_at": "2026-01-01T12:00:00+00:00",
        "reason": "not_dispatched",
        "charged_tokens": 0,
        "reported_tokens": null,
        "artifact_id": null
      },
      {
        "run_id": "wfr_00000000000000000000000000000012",
        "agent_id": "audit_00000000000000000013",
        "step_id": "reader",
        "attempt": 1,
        "status": "cancelled",
        "child_task_id": null,
        "session_id": null,
        "started_at": null,
        "finished_at": "2026-01-01T12:00:00+00:00",
        "reason": "not_dispatched",
        "charged_tokens": 0,
        "reported_tokens": null,
        "artifact_id": null
      },
      {
        "run_id": "wfr_00000000000000000000000000000014",
        "agent_id": "audit_00000000000000000015",
        "step_id": "final",
        "attempt": 1,
        "status": "cancelled",
        "child_task_id": null,
        "session_id": null,
        "started_at": null,
        "finished_at": "2026-01-01T12:00:00+00:00",
        "reason": "not_dispatched",
        "charged_tokens": 0,
        "reported_tokens": null,
        "artifact_id": null
      }
    ],
    "artifacts": [],
    "report": null
  }
}
```

</details>
