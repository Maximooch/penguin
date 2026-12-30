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

## Known Documentation Gaps

- Full JSON input/output examples should be added before public release.
- Runtime job records persist locally in ProjectStorage when a ProjectManager is available. Live records are merged with durable records; orphaned non-terminal records are visible but not controllable.
- Remote MCP transport/OAuth docs are future work.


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

Remote servers require `url`. Secrets should use `bearer_token_env_var` or `env_http_headers` so token values are resolved from the environment at runtime. OAuth/client registration is not implemented yet.
