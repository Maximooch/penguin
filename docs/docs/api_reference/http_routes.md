# HTTP operations

Penguin declares 230 HTTP operations on 201 paths.
This index covers the default app before startup. Optional services can
add routes at startup. Check the running server's `/openapi.json` for
field constraints and `components.schemas` for the named models.

Public and protected describe the default HTTP authentication middleware.
Handlers can require additional credentials, signatures or ownership.
A question mark marks an optional input. Path parameters are required.
A dash means the schema leaves that field unspecified. Handlers may read
raw bodies, stream responses or return errors beyond those declared here.

See [API server](api_server.md) for authentication, readiness and examples.
Regenerate with `uv run scripts/generate_http_reference.py`. Append `--check` to verify the index.

## WebSockets

These paths come from the router. OpenAPI describes only HTTP operations.
Authenticate before the handshake using the client guidance in
[Web interface](../usage/web_interface.md).

- `/api/v1/chat/stream`
- `/api/v1/events/ws`
- `/api/v1/tasks/stream`
- `/api/v1/ws/messages`
- `/api/v1/ws/telemetry`

## /api/v1/agents

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/agents` | Protected | query `simple`? | — | 200 JSON, 422 |
| `POST /api/v1/agents` | Protected | — | JSON `AgentSpawnRequest` | 200 JSON, 422 |
| `GET /api/v1/agents/{agent_id}` | Protected | — | — | 200 JSON, 422 |
| `PATCH /api/v1/agents/{agent_id}` | Protected | — | JSON `AgentPatchRequest` | 200 JSON, 422 |
| `DELETE /api/v1/agents/{agent_id}` | Protected | query `preserve_conversation`? | — | 200 JSON, 422 |
| `POST /api/v1/agents/{agent_id}/control` | Protected | — | JSON `AgentControlRequest` | 200 JSON `object`, 422 |
| `POST /api/v1/agents/{agent_id}/delegate` | Protected | — | JSON `AgentDelegateRequest` | 200 JSON, 422 |
| `GET /api/v1/agents/{agent_id}/history` | Protected | query `include_system`?, query `limit`? | — | 200 JSON, 422 |
| `POST /api/v1/agents/{agent_id}/register` | Protected | — | JSON `AgentRegister` | 200 JSON, 422 |
| `GET /api/v1/agents/{agent_id}/sessions` | Protected | — | — | 200 JSON, 422 |

## /api/v1/approvals

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/approvals` | Protected | query `session_id`? | — | 200 JSON, 422 |
| `POST /api/v1/approvals/pre-approve` | Protected | — | JSON `PreApprovalRequest` | 200 JSON, 422 |
| `GET /api/v1/approvals/session/{session_id}` | Protected | — | — | 200 JSON, 422 |
| `DELETE /api/v1/approvals/session/{session_id}` | Protected | — | — | 200 JSON, 422 |
| `GET /api/v1/approvals/{request_id}` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/approvals/{request_id}/approve` | Protected | header `x-penguin-session-id`? | JSON `ApprovalAction`? | 200 JSON, 422 |
| `POST /api/v1/approvals/{request_id}/deny` | Protected | header `x-penguin-session-id`? | JSON `ApprovalDenyAction`? | 200 JSON, 422 |

## /api/v1/auth

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `POST /api/v1/auth/logout` | Public | — | — | 200 JSON `LoggedOut` |
| `GET /api/v1/auth/session` | Public | — | — | 200 `text/plain` `string` |
| `POST /api/v1/auth/session` | Public | — | JSON `LocalAuthSessionRequest` | 200 JSON `BrowserSession`, 400, 401, 403, 413, 415, 422, 429, 503 |
| `POST /api/v1/auth/ws-ticket` | Protected | — | JSON `TicketRequest` | 200 JSON `WebSocketTicket`, 400, 401, 403, 413, 415, 422, 429, 503 |
| `PUT /api/v1/auth/{providerID}` | Protected | — | JSON `object / null`? | 200 JSON, 422 |
| `DELETE /api/v1/auth/{providerID}` | Protected | — | — | 200 JSON, 422 |

## /api/v1/browser

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/browser/status` | Protected | query `agent_id`?, query `session_id`? | — | 200 JSON `object`, 422 |

## /api/v1/capabilities

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/capabilities` | Protected | — | — | 200 JSON |

## /api/v1/chat

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `POST /api/v1/chat/message` | Protected | — | JSON `MessageRequest` | 200 JSON, 422 |

## /api/v1/checkpoints

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/checkpoints` | Protected | query `limit`?, query `session_id`? | — | 200 JSON, 422 |
| `POST /api/v1/checkpoints/cleanup` | Protected | — | — | 200 JSON |
| `POST /api/v1/checkpoints/create` | Protected | — | JSON `CheckpointCreateRequest` | 200 JSON, 422 |
| `GET /api/v1/checkpoints/stats` | Protected | — | — | 200 JSON |
| `POST /api/v1/checkpoints/{checkpoint_id}/branch` | Protected | — | JSON `CheckpointBranchRequest` | 200 JSON, 422 |
| `POST /api/v1/checkpoints/{checkpoint_id}/rollback` | Protected | — | — | 200 JSON, 422 |

## /api/v1/commands

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/commands` | Protected | — | — | 200 JSON `list[object]` |

## /api/v1/config

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/config` | Protected | — | — | 200 JSON |
| `PATCH /api/v1/config` | Protected | — | JSON `object / null`? | 200 JSON, 422 |
| `GET /api/v1/config/providers` | Protected | — | — | 200 JSON |

## /api/v1/context-files

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/context-files` | Protected | — | — | 200 JSON |
| `POST /api/v1/context-files/load` | Protected | — | JSON `ContextFileRequest` | 200 JSON, 422 |

## /api/v1/conversations

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/conversations` | Protected | — | — | 200 JSON |
| `POST /api/v1/conversations/checkpoint` | Protected | — | JSON `ConversationCheckpointRequest` | 200 JSON, 422 |
| `POST /api/v1/conversations/create` | Protected | — | — | 200 JSON |
| `GET /api/v1/conversations/{conversation_id}` | Protected | — | — | 200 JSON, 422 |
| `GET /api/v1/conversations/{conversation_id}/history` | Protected | query `agent_id`?, query `channel`?, query `include_system`?, query `limit`?, query `message_type`? | — | 200 JSON, 422 |

## /api/v1/coord

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `POST /api/v1/coord/broadcast` | Protected | — | JSON `CoordBroadcast` | 200 JSON, 422 |
| `POST /api/v1/coord/role-chain` | Protected | — | JSON `CoordRoleChain` | 200 JSON, 422 |
| `POST /api/v1/coord/rr-workflow` | Protected | — | JSON `CoordRRWorkflow` | 200 JSON, 422 |
| `POST /api/v1/coord/send-role` | Protected | — | JSON `CoordRoleSend` | 200 JSON, 422 |

## /api/v1/environments

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/environments` | Protected | query `limit`? | — | 200 JSON `object`, 422 |
| `GET /api/v1/environments/{environment_id}` | Protected | — | — | 200 JSON `object`, 422 |

## /api/v1/events

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/events/sse` | Protected | header `Last-Event-ID`?, query `agent_id`?, query `conversation_id`?, query `directory`?, query `last_event_id`?, query `session_id`? | — | 200 `text/event-stream`, 422 |

## /api/v1/find

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/find/file` | Protected | query `conversation_id`?, query `directory`?, query `dirs`?, query `limit`?, query `query`?, query `session_id`?, query `type`? | — | 200 JSON `list[string]`, 422 |

## /api/v1/formatter

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/formatter/status` | Protected | query `conversation_id`?, query `directory`?, query `session_id`? | — | 200 JSON, 422 |

## /api/v1/health

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/health` | Public | — | — | 200 JSON |

## /api/v1/instance

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `POST /api/v1/instance/dispose` | Protected | — | — | 200 JSON |

## /api/v1/integrations

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `POST /api/v1/integrations/github/webhook` | Protected | — | — | 200 JSON `object` |

## /api/v1/link

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/link/capabilities` | Protected | — | — | 200 JSON `object` |
| `GET /api/v1/link/chat-request` | Protected | query `client_message_id`, query `runtime_instance_id`?, query `session_id` | — | 200 JSON, 422 |
| `POST /api/v1/link/chat-request/cancel` | Protected | query `client_message_id`, query `session_id` | — | 200 JSON `object`, 422 |
| `POST /api/v1/link/chat-request/steer` | Protected | — | JSON `LinkSteerRequest` | 200 JSON `object`, 422 |
| `POST /api/v1/link/child-events` | Protected | query `follow`? | JSON `MessageRequest` | 200 `text/event-stream`, 422 |
| `GET /api/v1/link/session/{session_id}/export` | Protected | — | — | 200 JSON `SessionTransfer`, 413, 422 |
| `PUT /api/v1/link/session/{session_id}/import` | Protected | header `Content-Encoding`?, query `directory`?, query `replace`? | JSON `SessionTransfer` | 200 JSON, 409, 413, 415, 422 |

## /api/v1/lsp

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/lsp/status` | Protected | query `conversation_id`?, query `directory`?, query `session_id`? | — | 200 JSON, 422 |

## /api/v1/mcp

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/mcp` | Protected | query `refresh`? | — | 200 JSON `MCPHostStatus`, 422 |
| `POST /api/v1/mcp/close` | Protected | — | — | 200 JSON `MCPHostStatus` |
| `POST /api/v1/mcp/reconnect` | Protected | query `server_name`? | — | 200 JSON `MCPHostStatus`, 422 |
| `POST /api/v1/mcp/refresh` | Protected | — | — | 200 JSON `MCPHostStatus` |

## /api/v1/memory

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `POST /api/v1/memory/search` | Protected | — | JSON `MemorySearchRequest` | 200 JSON `object`, 422 |
| `GET /api/v1/memory/stats` | Protected | — | — | 200 JSON `object` |
| `POST /api/v1/memory/store` | Protected | — | JSON `MemoryStoreRequest` | 200 JSON `object`, 422 |
| `GET /api/v1/memory/{memory_id}` | Protected | — | — | 200 JSON `object`, 422 |

## /api/v1/messages

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `POST /api/v1/messages` | Protected | — | JSON `MessageEnvelope` | 200 JSON, 422 |
| `POST /api/v1/messages/human-reply` | Protected | — | JSON `HumanReplyRequest` | 200 JSON, 422 |
| `POST /api/v1/messages/to-agent` | Protected | — | JSON `ToAgentRequest` | 200 JSON, 422 |
| `POST /api/v1/messages/to-human` | Protected | — | JSON `ToHumanRequest` | 200 JSON, 422 |

## /api/v1/models

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/models` | Protected | — | — | 200 JSON |
| `GET /api/v1/models/current` | Protected | — | — | 200 JSON |
| `GET /api/v1/models/discover` | Protected | — | — | 200 JSON |
| `POST /api/v1/models/load` | Protected | — | JSON `ModelLoadRequest` | 200 JSON, 422 |
| `POST /api/v1/models/switch` | Protected | — | JSON `ModelLoadRequest` | 200 JSON, 422 |

## /api/v1/notifications

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/notifications/config` | Protected | — | — | 200 JSON `object` |

## /api/v1/orchestration

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/orchestration/config` | Protected | — | — | 200 JSON |
| `GET /api/v1/orchestration/health` | Protected | — | — | 200 JSON |

## /api/v1/path

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/path` | Protected | query `conversation_id`?, query `directory`?, query `session_id`? | — | 200 JSON, 422 |

## /api/v1/permission

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/permission` | Protected | query `sessionID`?, query `session_id`? | — | 200 JSON, 422 |
| `POST /api/v1/permission/{request_id}/reply` | Protected | header `x-penguin-session-id`? | JSON `PermissionReplyAction` | 200 JSON, 422 |

## /api/v1/projects

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/projects` | Protected | — | — | 200 JSON |
| `POST /api/v1/projects` | Protected | — | JSON `ProjectCreateRequest` | 200 JSON, 422 |
| `POST /api/v1/projects/init` | Protected | — | JSON `ProjectInitRequest` | 200 JSON, 422 |
| `POST /api/v1/projects/run` | Protected | — | JSON `ProjectRunRequest` | 200 JSON, 422 |
| `POST /api/v1/projects/start` | Protected | — | JSON `ProjectStartRequest` | 200 JSON, 422 |
| `GET /api/v1/projects/{project_id}` | Protected | — | — | 200 JSON, 422 |
| `DELETE /api/v1/projects/{project_id}` | Protected | — | — | 200 JSON, 422 |

## /api/v1/prompt

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/prompt/options` | Protected | — | — | 200 JSON `PromptOptions` |

## /api/v1/provider

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/provider` | Protected | — | — | 200 JSON |
| `GET /api/v1/provider/auth` | Protected | — | — | 200 JSON |
| `POST /api/v1/provider/{providerID}/oauth/authorize` | Protected | — | JSON `ProviderOAuthAuthorizeRequest` | 200 JSON, 422 |
| `POST /api/v1/provider/{providerID}/oauth/callback` | Protected | — | JSON `ProviderOAuthCallbackRequest` | 200 JSON, 422 |

## /api/v1/question

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/question` | Protected | query `sessionID`?, query `session_id`? | — | 200 JSON, 422 |
| `POST /api/v1/question/{request_id}/reject` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/question/{request_id}/reply` | Protected | — | JSON `QuestionReplyAction` | 200 JSON, 422 |

## /api/v1/runs

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/runs` | Protected | query `limit`?, query `project_id`?, query `status`?, query `task_id`? | — | 200 JSON `object`, 422 |
| `GET /api/v1/runs/{run_id}` | Protected | — | — | 200 JSON `object`, 422 |
| `POST /api/v1/runs/{run_id}/cancel` | Protected | — | — | 200 JSON `object`, 422 |
| `GET /api/v1/runs/{run_id}/events` | Protected | query `after`?, query `limit`? | — | 200 JSON `object`, 422 |
| `GET /api/v1/runs/{run_id}/evidence` | Protected | — | — | 200 JSON `object`, 422 |

## /api/v1/security

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/security/audit` | Protected | query `agent_id`?, query `category`?, query `limit`?, query `result`? | — | 200 JSON, 422 |
| `GET /api/v1/security/audit/stats` | Protected | — | — | 200 JSON |
| `GET /api/v1/security/config` | Protected | — | — | 200 JSON |
| `PATCH /api/v1/security/config` | Protected | — | JSON `SecurityConfigUpdate` | 200 JSON, 422 |
| `POST /api/v1/security/yolo` | Protected | query `enable`? | — | 200 JSON, 422 |

## /api/v1/session

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/session` | Protected | query `directory`?, query `limit`?, query `roots`?, query `search`?, query `start`? | — | 200 JSON, 422 |
| `POST /api/v1/session` | Protected | query `directory`? | JSON `object / null`? | 200 JSON, 422 |
| `GET /api/v1/session/status` | Protected | query `directory`? | — | 200 JSON, 422 |
| `GET /api/v1/session/{session_id}` | Protected | — | — | 200 JSON, 422 |
| `PATCH /api/v1/session/{session_id}` | Protected | — | JSON `object / null`? | 200 JSON, 422 |
| `DELETE /api/v1/session/{session_id}` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/abort` | Protected | — | — | 200 JSON, 422 |
| `GET /api/v1/session/{session_id}/access` | Protected | — | — | 200 JSON, 422 |
| `PUT /api/v1/session/{session_id}/access` | Protected | — | JSON `SessionAccessRequest` | 200 JSON, 422 |
| `GET /api/v1/session/{session_id}/diff` | Protected | query `messageID`? | — | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/fork` | Protected | query `directory`? | JSON `SessionForkRequest / null`? | 200 JSON, 422 |
| `GET /api/v1/session/{session_id}/goal` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/goal` | Protected | — | JSON `SessionGoalUpdateRequest / null`? | 200 JSON, 422 |
| `DELETE /api/v1/session/{session_id}/goal` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/goal/pause` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/goal/resume` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/goal/run` | Protected | — | JSON `SessionGoalRunRequest / null`? | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/goal/time` | Protected | — | JSON `SessionGoalTimeRequest` | 200 JSON, 422 |
| `GET /api/v1/session/{session_id}/message` | Protected | query `limit`? | — | 200 JSON, 422 |
| `GET /api/v1/session/{session_id}/prompt` | Protected | query `agent_id`? | — | 200 JSON `PromptSettings`, 422 |
| `PATCH /api/v1/session/{session_id}/prompt` | Protected | query `agent_id`? | JSON `PromptUpdate` | 200 JSON `PromptSettings`, 422 |
| `GET /api/v1/session/{session_id}/reasoning-debug` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/revert` | Protected | — | JSON `SessionRevertRequest / null`? | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/summarize` | Protected | — | JSON `object / null`? | 200 JSON, 422 |
| `GET /api/v1/session/{session_id}/todo` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/session/{session_id}/unrevert` | Protected | — | — | 200 JSON, 422 |

## /api/v1/sessions

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/sessions/{session_id}/token-usage` | Protected | query `agent_id`?, query `conversation_id`? | — | 200 JSON `object`, 422 |

## /api/v1/skills

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/skills` | Protected | query `refresh`?, query `session_id`? | — | 200 JSON `object`, 422 |
| `GET /api/v1/skills/{name}` | Protected | query `max_resources`?, query `session_id`? | — | 200 JSON `object`, 422 |
| `POST /api/v1/skills/{name}/activate` | Protected | — | JSON `SkillActivateRequest` | 200 JSON `object`, 422 |
| `POST /api/v1/skills/{name}/deactivate` | Protected | — | JSON `SkillDeactivateRequest` | 200 JSON `object`, 422 |

## /api/v1/specs

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `POST /api/v1/specs/parse` | Protected | — | JSON `SpecificationInput` | 200 JSON `SpecificationPreview`, 400, 401, 413, 415, 422 |

## /api/v1/system

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/system/config` | Protected | — | — | 200 JSON |
| `POST /api/v1/system/config/execution-mode` | Protected | — | JSON `SystemConfigRequest` | 200 JSON, 422 |
| `GET /api/v1/system/config/llm` | Protected | — | — | 200 JSON |
| `POST /api/v1/system/config/llm` | Protected | — | JSON `LLMConfigRequest` | 200 JSON, 422 |
| `POST /api/v1/system/config/project-root` | Protected | — | JSON `SystemConfigRequest` | 200 JSON, 422 |
| `POST /api/v1/system/config/workspace-root` | Protected | — | JSON `SystemConfigRequest` | 200 JSON, 422 |
| `GET /api/v1/system/info` | Protected | — | — | 200 JSON |
| `GET /api/v1/system/settings` | Protected | query `conversation_id`?, query `directory`?, query `session_id`? | — | 200 JSON, 422 |
| `GET /api/v1/system/status` | Protected | — | — | 200 JSON |

## /api/v1/system-info

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/system-info` | Protected | — | — | 200 JSON |

## /api/v1/tasks

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/tasks` | Protected | query `project_id`?, query `status`? | — | 200 JSON, 422 |
| `POST /api/v1/tasks` | Protected | — | JSON `TaskCreateRequest` | 200 JSON, 422 |
| `POST /api/v1/tasks/execute` | Protected | — | JSON `TaskRequest` | 200 JSON, 422 |
| `POST /api/v1/tasks/execute-sync` | Protected | — | JSON `TaskRequest` | 200 JSON, 422 |
| `GET /api/v1/tasks/{task_id}` | Protected | — | — | 200 JSON, 422 |
| `DELETE /api/v1/tasks/{task_id}` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/tasks/{task_id}/clarification/resume` | Protected | — | JSON `ClarificationAnswerRequest` | 200 JSON, 422 |
| `POST /api/v1/tasks/{task_id}/complete` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/tasks/{task_id}/execute` | Protected | — | JSON `TaskExecutionRequest / null`? | 200 JSON, 422 |
| `POST /api/v1/tasks/{task_id}/start` | Protected | — | — | 200 JSON, 422 |

## /api/v1/telemetry

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/telemetry` | Protected | — | — | 200 JSON |

## /api/v1/token-usage

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/token-usage` | Protected | query `agent_id`?, query `conversation_id`?, query `session_id`? | — | 200 JSON `object`, 422 |

## /api/v1/upload

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `POST /api/v1/upload` | Protected | — | `multipart/form-data` `Body_upload_file_api_v1_upload_post` | 200 JSON, 422 |

## /api/v1/vcs

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/vcs` | Protected | query `conversation_id`?, query `directory`?, query `session_id`? | — | 200 JSON, 422 |

## /api/v1/workflows

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /api/v1/workflows` | Protected | query `limit`?, query `project_id`?, query `status`? | — | 200 JSON, 422 |
| `POST /api/v1/workflows` | Protected | — | JSON `WorkflowStartRequest` | 200 JSON, 422 |
| `GET /api/v1/workflows/dynamic` | Protected | query `limit`? | — | 200 JSON `object`, 422 |
| `POST /api/v1/workflows/dynamic` | Protected | — | JSON `AuditRequest / StartRequest` | 200 JSON `object`, 422 |
| `POST /api/v1/workflows/dynamic/plan` | Protected | — | JSON `AuditRequest` | 200 JSON `object`, 422 |
| `GET /api/v1/workflows/{workflow_id}` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/workflows/{workflow_id}/approve` | Protected | — | JSON `ApprovalRequest` | 200 JSON `object`, 422 |
| `GET /api/v1/workflows/{workflow_id}/artifacts` | Protected | — | — | 200 JSON `object`, 422 |
| `POST /api/v1/workflows/{workflow_id}/cancel` | Protected | — | — | 200 JSON, 422 |
| `GET /api/v1/workflows/{workflow_id}/events` | Protected | query `after`? | — | 200 JSON `object`, 422 |
| `GET /api/v1/workflows/{workflow_id}/events/stream` | Protected | query `after`? | — | 200 JSON, 422 |
| `POST /api/v1/workflows/{workflow_id}/pause` | Protected | — | — | 200 JSON, 422 |
| `GET /api/v1/workflows/{workflow_id}/preview` | Protected | — | — | 200 JSON `object`, 422 |
| `POST /api/v1/workflows/{workflow_id}/resume` | Protected | — | — | 200 JSON, 422 |
| `POST /api/v1/workflows/{workflow_id}/signal` | Protected | — | JSON `WorkflowSignalRequest` | 200 JSON, 422 |

## Other paths

| Operation | Access | Other parameters | Request body | Responses |
| --- | --- | --- | --- | --- |
| `GET /` | Public | — | — | 200 JSON, `text/html` |
| `PUT /auth/{providerID}` | Protected | — | JSON `object / null`? | 200 JSON, 422 |
| `DELETE /auth/{providerID}` | Protected | — | — | 200 JSON, 422 |
| `GET /authorize` | Public | — | — | 200 JSON, `text/html` |
| `GET /chat` | Public | — | — | 200 JSON, `text/html` |
| `GET /config` | Protected | — | — | 200 JSON |
| `PATCH /config` | Protected | — | JSON `object / null`? | 200 JSON, 422 |
| `GET /config/providers` | Protected | — | — | 200 JSON |
| `GET /dashboard` | Public | — | — | 200 JSON, `text/html` |
| `GET /find/file` | Protected | query `conversation_id`?, query `directory`?, query `dirs`?, query `limit`?, query `query`?, query `session_id`?, query `type`? | — | 200 JSON `list[string]`, 422 |
| `GET /formatter` | Protected | query `conversation_id`?, query `directory`?, query `session_id`? | — | 200 JSON, 422 |
| `POST /instance/dispose` | Protected | — | — | 200 JSON |
| `GET /lsp` | Protected | query `conversation_id`?, query `directory`?, query `session_id`? | — | 200 JSON, 422 |
| `GET /path` | Protected | query `conversation_id`?, query `directory`?, query `session_id`? | — | 200 JSON, 422 |
| `GET /permission` | Protected | query `sessionID`?, query `session_id`? | — | 200 JSON, 422 |
| `POST /permission/{request_id}/reply` | Protected | header `x-penguin-session-id`? | JSON `PermissionReplyAction` | 200 JSON, 422 |
| `GET /provider` | Protected | — | — | 200 JSON |
| `GET /provider/auth` | Protected | — | — | 200 JSON |
| `GET /provider/{providerID}/local` | Protected | — | — | 200 JSON `object`, 422 |
| `POST /provider/{providerID}/local/refresh` | Protected | — | — | 200 JSON `object`, 422 |
| `POST /provider/{providerID}/oauth/authorize` | Protected | — | JSON `ProviderOAuthAuthorizeRequest` | 200 JSON, 422 |
| `POST /provider/{providerID}/oauth/callback` | Protected | — | JSON `ProviderOAuthCallbackRequest` | 200 JSON, 422 |
| `GET /question` | Protected | query `sessionID`?, query `session_id`? | — | 200 JSON, 422 |
| `POST /question/{request_id}/reject` | Protected | — | — | 200 JSON, 422 |
| `POST /question/{request_id}/reply` | Protected | — | JSON `QuestionReplyAction` | 200 JSON, 422 |
| `GET /session` | Protected | query `directory`?, query `limit`?, query `roots`?, query `search`?, query `start`? | — | 200 JSON, 422 |
| `POST /session` | Protected | query `directory`? | JSON `object / null`? | 200 JSON, 422 |
| `GET /session/status` | Protected | query `directory`? | — | 200 JSON, 422 |
| `GET /session/{session_id}` | Protected | — | — | 200 JSON, 422 |
| `PATCH /session/{session_id}` | Protected | — | JSON `object / null`? | 200 JSON, 422 |
| `DELETE /session/{session_id}` | Protected | — | — | 200 JSON, 422 |
| `POST /session/{session_id}/abort` | Protected | — | — | 200 JSON, 422 |
| `GET /session/{session_id}/diff` | Protected | query `messageID`? | — | 200 JSON, 422 |
| `POST /session/{session_id}/fork` | Protected | query `directory`? | JSON `SessionForkRequest / null`? | 200 JSON, 422 |
| `GET /session/{session_id}/goal` | Protected | — | — | 200 JSON, 422 |
| `POST /session/{session_id}/goal` | Protected | — | JSON `SessionGoalUpdateRequest / null`? | 200 JSON, 422 |
| `DELETE /session/{session_id}/goal` | Protected | — | — | 200 JSON, 422 |
| `POST /session/{session_id}/goal/pause` | Protected | — | — | 200 JSON, 422 |
| `POST /session/{session_id}/goal/resume` | Protected | — | — | 200 JSON, 422 |
| `POST /session/{session_id}/goal/run` | Protected | — | JSON `SessionGoalRunRequest / null`? | 200 JSON, 422 |
| `POST /session/{session_id}/goal/time` | Protected | — | JSON `SessionGoalTimeRequest` | 200 JSON, 422 |
| `GET /session/{session_id}/message` | Protected | query `limit`? | — | 200 JSON, 422 |
| `GET /session/{session_id}/reasoning-debug` | Protected | — | — | 200 JSON, 422 |
| `POST /session/{session_id}/revert` | Protected | — | JSON `SessionRevertRequest / null`? | 200 JSON, 422 |
| `POST /session/{session_id}/summarize` | Protected | — | JSON `object / null`? | 200 JSON, 422 |
| `GET /session/{session_id}/todo` | Protected | — | — | 200 JSON, 422 |
| `POST /session/{session_id}/unrevert` | Protected | — | — | 200 JSON, 422 |
| `GET /vcs` | Protected | query `conversation_id`?, query `directory`?, query `session_id`? | — | 200 JSON, 422 |
