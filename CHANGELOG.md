Changelog
=========

(I should've started this at the beginning of Penguin, but I suppose better late than never..)

All notable changes to this project are documented in this file.

0.9.4 — 2026-12-07
------------------

Added
- Expanded Agent Client Protocol (ACP) support over stdio: persisted sessions with append-only replay journals, scoped history deletion, model and mode controls, context usage, images and embedded inputs, and negotiated plans, tool progress, child-session updates, file-edit snapshots, and interactive questions.
- Added opt-in isolated ACP runtimes and additional workspace roots, per-session client MCP servers, and negotiated client-backed file and terminal operations.
- Added native Windows managed-process capture and teardown, including a fallback when native task-tree cleanup fails, and expanded cross-platform ACP and runtime regression coverage.

Changed
- Unified turn and provider lifecycle handling: bounded output continuations, shared streamed-tool-call assembly, consistent error classification, and no retry after a turn starts producing output. Explicit per-model output limits now take precedence over capped catalog defaults.
- Routed legacy ActionXML process commands through the shared runtime, defaulted managed stdin to closed, and scoped process completion notices and event subscriptions to their owners.
- Hardened tool capabilities, MCP and runtime isolation, approval routing and revocation, local deployment and upload boundaries, and release credentials and artifact extraction. Refreshed security-sensitive Python, TUI, and docs dependencies and pinned CI actions.
- Archived the legacy Textual TUI and browser tools under `misc/`, removed the unused agent visualizer example, and pointed the dashboard at the server event ledger.

Fixed
- Session saves, indexing, backup recovery, rollback, and checkpoint lifecycle now handle concurrent writes, replacement failures, and Windows sharing conflicts more reliably. Continuation sessions preserve steering and tool-call/result adjacency without confusing session parentage.
- ACP load, cancellation, deletion, approval and child/process cleanup now stay scoped to the initiating session or prompt; failed transitions no longer leave partially loaded state or discard live sessions.
- RunMode and durable chat preserve terminal outcomes, stop on non-recoverable states, keep interrupted work resumable, scope WebSocket replies, and let lagging SSE clients catch up from the ledger.
- Corrected Ollama streaming and finish reasons, OpenAI OAuth credential and callback scoping, OpenRouter tool-call ID normalization, Modal proxy credential precedence, model-switch rollback, and ordered tool-image delivery.
- Fixed event-ledger ordering, restart sequencing and storage reclamation; kept FAISS vectors and SQLite full-text search in sync with live records; made file re-indexing replace stale memory and persist metadata atomically.
- Fixed CLI stream deduplication and teardown, headless `/exit`, TUI sidebar handling, server startup and shutdown, atomic sidecar installs, and excessive Git polling on idle watches.
- Improved tool and plugin cleanup, partial edit rollback, browser/MCP startup recovery, shell environment precedence, and GitHub webhook filtering for bot-authored comments.

Compatibility
- Penguin now requires Python 3.11 or 3.12. The legacy `legacy_tui` extra and `penguin-tui-proto` entry point were removed; the OpenCode-based TUI remains supported.

0.9.3 — 2026-10-15
------------------

Highlights
- **More reliable long-running work**: Recover stale tool loops, continue truncated provider output, and preserve quiet process waits without prematurely ending execution.
- **Scoped execution and permissions**: Harden Link execution authority, hosted tool environments, process lifecycle permissions, approvals, and native-tool isolation.
- **Durable interoperability**: Add authenticated A2A serving with persisted task receipts, durable Link chat acceptance/results, and read-only conversation archive lookup.
- **Cache-stable context**: Preserve the transcript while using request-local context epochs and turn-scoped Codex cache routing with pooled transport.

Added
- Authenticated standard A2A server routes, code-capability discovery, SQLite task receipts, and failure/cancellation lifecycle coverage.
- Read-only conversation archive search and bounded retrieval without switching the active session.
- Unified process execution, continuous output capture, bounded stdin writes, independent polling, and scoped completion notices.
- TUI terminal status and response notifications, plus provider-advertised Codex service tiers and Ultrafast model support.

Changed
- Strengthened Link capability restrictions across unsandboxed execution, run-scoped inference credentials, and hosted environment inheritance.
- Accelerated workspace file search and added a locked source-runtime installation path.
- Updated Python, TUI, and documentation dependencies to address security alerts; documentation builds now use Node.js 24.
- Declared Pydantic 2.11.3 or newer (below 3), matching the required A2A SDK, and aligned Python 3.10/3.12 CI coverage with that dependency contract.

Fixed
- Truncated provider output ending a task instead of continuing across provider-call boundaries.
- Native assistant prose accidentally being interpreted as ActionXML tool execution.
- Durable request cancellation, interrupted inference regeneration, result persistence, and late cancellation of completed A2A tasks.
- Shell-expansion approval bypasses, nested Git push classification, process permission checks, and archive-read authorization.
- Serialized ordered tool batches failing dispatch validation and large tool output losing marked head/tail previews.
- TUI child-session parent identifier narrowing and Link contract-test lint failures.

Compatibility note
- Python 3.10 through 3.12 remain supported. Pydantic 1 is no longer supported because the required A2A SDK depends on Pydantic 2.

0.9.2 — 2026-08-20
------------------

Highlights
- **Durable session goals**: Added session-scoped `/goal` and `/247` workflows with persisted lifecycle state, RunMode execution, API support, TUI controls, and explicit partial/blocked completion handling.
- **Expanded inference options**: Added native Modal Auto Endpoint and RunInfra providers plus Link-backed personal subscription inference across Chat Completions and Responses-compatible paths.
- **Safer delegated execution**: Stabilized sub-agent event-loop ownership, admission policy, child model selection, message delivery, cancellation, and execution-scope isolation.
- **Faster live output**: Removed source-side assistant-delta coalescing and moved runtime-event persistence off the SSE hot path with batched ledger writes.
- **Operational visibility**: Added the packaged Penguin dashboard with session, task, context, cost, performance, reliability, runtime-event, and server-log views.

Added
- Durable session-goal persistence, lifecycle APIs, OpenCode-compatible events, TUI commands, and sidebar status summaries.
- Native `todowrite` and `todoread` tools backed by the active session's todo metadata.
- Modal and RunInfra provider adapters, credentials, model catalog entries, reasoning controls, native tool support, and TUI connection flows.
- Link external-subscription discovery and inference, including scoped execution authority and per-request permission/approval policies.
- Dashboard queries and panels for projects, runtime events, server logs, usage, cost, performance, reliability, context, and session exploration.
- Deterministic coverage for provider contracts, goal execution, async tool dispatch, Link authorization, SSE batching, setup, and multi-agent runtime behavior.

Changed
- Reworked prompt composition around separate profile, soul, action, workflow, and configurable prompt-setting dimensions while reducing duplicated prompt text.
- Simplified first-run setup so workspace initialization is required but provider configuration can be deferred until connection time.
- Emitted assistant stream deltas immediately while batching runtime-event ledger commits outside the live SSE delivery path.
- Dropped Python 3.9 support; Penguin now supports Python 3.10 through 3.12 and uses updated Python tooling and dependency security floors.
- Improved OpenRouter-compatible reasoning transport, reasoning-content recovery, nested tool-call extraction, request diagnostics, and provider-specific runtime resolution.

Fixed
- TUI cancellation returning slowly or leaving sessions in a running state while adapter cleanup completed.
- Provider discovery after optional setup was skipped, including first-connection flows without pre-existing credentials or model state.
- Link Responses compatibility, ChatGPT subscription model resolution, organization-context forwarding, runtime selection, credential scoping, and execution-authority enforcement.
- Sub-agent coroutine dispatch, executor ownership, wait-timeout preservation, disabled-capability handling, child lineage, shutdown, delivery acknowledgements, and child model selection.
- Dependency security alerts across the Python package, documentation site, examples, and TUI workspace.
- Clean-wheel CLI startup by declaring the runtime progress-bar dependency, Link authorization responses missing their session identifier, and CI checkout failures caused by tracked local worktree metadata.

Compatibility note
- Python 3.9 is no longer supported. Use Python 3.10, 3.11, or 3.12.

Known issues
- Output-boundary (per-call `FinishReason.LENGTH`) continuation is not yet implemented. Four tests in `tests/test_engine_task_finish_contract.py` (`test_unbounded_task_continues_once_from_persisted_length_partial`, `test_unbounded_response_continues_from_persisted_length_partial`, `test_length_continuation_respects_explicit_iteration_limit`, `test_length_continuation_checks_explicit_stop_before_next_provider_call`) currently fail on `main`; the intended behavior is tracked by `TODO(task-loop)` / `TODO(response-loop)` comments in `penguin/engine.py`.

0.9.1 — 2026-07-09
------------------

Highlights
- **GPT-5.6 day-one compatibility**: Added OpenAI/Codex catalog support for GPT-5.6 Sol, Terra, and Luna when advertised and provisioned for the authenticated account.
- **Metadata-driven reasoning**: Preserved provider-advertised reasoning levels through model selection and request execution, including OpenAI-safe `ultra` to `max` request mapping.
- **Reasoning contract hardening**: Added provider-capability validation and explicit REST/WebSocket rejection for unsupported reasoning variants before persistence or execution.
- **CLI refactor campaign**: Added a dedicated ACBRA plan for decomposing CLI startup, model configuration, command services, rendering, and interactive lifecycle behavior before broader ergonomics work.

Added
- Dynamic GPT-5.6 Codex model and reasoning-level discovery for authenticated OpenAI accounts.
- Request-level reasoning variant validation against provider capabilities and cached catalog metadata.
- `context/tasks/cli-acbra-testing-refactor.md` as the characterization-first Python CLI decomposition campaign.

Changed
- Carried Codex reasoning metadata into request-scoped model configuration rather than relying only on static model configuration.
- Used stable OpenAI account identity for cached Codex catalog metadata so OAuth token rotation does not discard model capabilities.
- Preserved explicit reasoning opt-outs and supported configured efforts when applying catalog defaults.

Fixed
- Unsupported reasoning variants being silently ignored, persisted, or forwarded through incompatible provider paths.
- GPT-5.6 reasoning effort exposure so the non-catalog fallback uses the documented `none`, `low`, `medium`, `high`, `xhigh`, and `max` levels.
- CLI startup reconstruction losing implicit or explicit reasoning configuration for the configured model.

Known preview note
- GPT-5.6 availability is controlled by OpenAI's staged rollout. A model may briefly appear in the account catalog before its execution backend is provisioned; Penguin forwards the documented model ID and surfaces the upstream error.

0.9.0 — 2026-07-07
------------------

Highlights
- **ACBRA core-runtime decomposition closed**: `PenguinCore` is now a thin compatibility/orchestration facade over focused `penguin.core_runtime` modules for startup, model/runtime handling, streaming, action mapping, RunMode events, checkpoints, diagnostics, OpenCode bridging, token usage, and agent lifecycle helpers.
- **Durable runtime event ledger**: Added persisted runtime-event recording plus canonical runtime-event envelope projection so web/TUI clients can consume normalized, replayable state instead of ad hoc event shapes.
- **Penguin TUI upstream campaign closed through Phase 10**: Stabilized OpenCode-compatible event frames, prompt/session compatibility, notification controls, backend command registry foundations, provider/model catalog state, and session hydration state.
- **TUI reliability hardening**: Improved paste handling, prompt context handling, malformed tool input, inline tool errors, live assistant turn ordering, running-state submit blocking, model selection, session lists, usage telemetry, and startup performance.
- **Operational logging**: Added per-run web server log files with configurable directory/file controls.

Added
- Durable runtime event ledger and canonical runtime event envelope projection.
- Runtime event projection docs and backend/TUI contract updates for the upstream TUI path.
- TUI desktop/terminal notification policy controls.
- Backend command registry foundations for the OpenCode-compatible TUI backend.
- Session model hydration state and provider model catalog state for TUI consumers.
- Per-run `penguin-web` server log files under the Penguin workspace by default.

Changed
- Refactored core runtime boundaries into focused `penguin.core_runtime` modules while preserving public compatibility paths.
- Moved OpenCode event emission toward service-layer ownership and normalized event frames.
- Improved startup behavior by decoupling catalog/session hydration work from critical path execution.
- Improved model/provider selection and session compatibility edges across Penguin web/TUI surfaces.

Fixed
- TUI review hardening issues around paste handling, prompt context handling, malformed tool input, inline tool errors, duplicate/blank session handling, session list depth, usage telemetry, model selection, and assistant turn ordering.
- Runtime event envelope blockers and compatibility gaps for downstream web/TUI consumers.
- Exposure of multi-agent tools to Responses-style provider flows.
- OpenAI OAuth environment refresh after callback and OpenRouter model catalog entries without valid context length.

0.7.0 — 2026-04-27
------------------

Highlights
- **Native tool-call runtime hardening**: Completed the tool-call runtime architecture work through Phase 5.6, including provider transcript normalization, native tool-call ordering, and stricter tool-result handling.
- **Web/TUI security overhaul**: Hardened local auth bootstrap, protected HTTP/SSE/WebSocket paths, strengthened upload handling, and added webhook replay defenses.
- **Project bootstrap workflow**: Added project init/start commands, exposed project/task parity routes, expanded TUI project and task commands, and tightened session workspace scoping.
- **Run Mode reliability**: Thinned `Engine.run_task` into the unified iteration loop, preserved non-terminal task outcomes, surfaced blocked project frontiers, and hardened executor cleanup/status semantics.
- **OpenAI/Codex improvements**: Added `service_tier`/fast-mode support, improved OAuth-backed Codex latest-model access, and fixed OpenRouter/OpenAI tool-continuity regressions.
- **TUI polish**: Added Penguin TUI themes and defaulted the TUI to the Emperor theme.

Added
- Project bootstrap commands for init/start flows in CLI/TUI surfaces.
- Project and task API parity routes for web/API consumers.
- `/fast` mode command and deeper OpenAI/Codex service-tier request support.
- Penguin TUI theme support, including Emperor as the default theme.
- Deterministic tests for project start, TUI command routing, web hardening, provider contracts, native tool runtime IR, and Run Mode truth surfaces.

Changed
- Removed the old Ink-based CLI and retired unused desktop surface code.
- Normalized docs package management and refreshed frontend/docs dependencies within compatibility bounds.
- Refactored shared web auth helpers and local browser/TUI bootstrap flows around server-written session auth.
- Reworked native tool-call handling around a stricter runtime architecture and ordered TUI event delivery.

Fixed
- Web auth guards, local startup defaults, upload handling, and GitHub webhook replay validation.
- TUI local auth regressions by preferring server-written auth cache state over provisional environment tokens.
- Project executor cleanup paths, malformed status payload handling, duplicate project init behavior, and blocked run frontier visibility.
- Anthropic tool-result adjacency plus native tool-call transcript and TUI ordering regressions.
- Codex reasoning/completion leaks and ChatGPT-backed Codex latest-model access.

0.5.0 — 2026-01-28
-------------------

Highlights
- **Journal 247 Phase 1**: Session journaling system for persistent session tracking and recovery.
- **Permission Engine**: Configurable security framework with approval flows, audit logging, and agent-specific permissions.
- **Major CLI Refactoring**: Event-driven architecture with extracted manager classes (Display, Session, Streaming, Event).
- **Multi-Agent Parallelization**: Background agent execution, `delegate_explore_task`, and context window management.
- **Link Integration**: LLM proxy for unified billing and cost management.

Added
- Session journaling system (Journal 247) with automatic session persistence.
- Permission engine with configurable approval flows, audit logging, and read-only agent support.
- Streaming controls: `/cancel` command and ESC key for immediate cancellation.
- Checkpoint system: `/checkpoint`, `/checkpoints`, `/rollback <id>`, `/branch <id> [name]`.
- Context management: `/context add|list|write|edit|remove|note|clear`.
- Model selection: `/models`, `/model set <MODEL_ID>`, `/stream on|off`.
- Diagnostics: `/tokens`, `/tokens detail`, `/truncations [limit]`.
- Run Mode commands: `/run task "Name"`, `/run continuous ["Name"]`.
- `delegate_explore_task` for autonomous sub-agent codebase exploration.
- Link LLM proxy integration with WALLET_GUARD to prevent infinite loops.
- Lazy loading for environment variables and API keys (faster startup).
- Multi-location context file loading with flexible path resolution.

Changed
- CLI completely refactored to event-driven streaming architecture.
- Extracted manager classes: DisplayManager, SessionManager, StreamingManager, EventManager.
- Improved OpenRouterGateway stream handling to preserve whitespace-only segments.
- Standardized token limit naming convention across configuration.
- Dynamic context window management (models use max 85% of available context).
- Increased default `max_iterations` from 10 to 5000.
- WebSocket connection handling with improved state checks and error recovery.

Fixed
- WebSocket streaming stability and RuntimeError handling.
- Empty response loop prevention with forced context advance.
- `/image` command parsing for drag-and-drop and multiline paths.
- Prevented 🐧 Penguin emoji duplication during streaming.
- Tool reliability: multi-edit stability and code execution improvements.
- Context truncation handling in `_enhanced_write` method.
- Auto-continuation bug in conversation handling.
- Conversation saving and session management issues.

Experimental
- Ink CLI (TypeScript): Accumulator pattern, static rendering, extracted hooks.
- Image drag-and-drop support in TUI experiments.

0.4.0 — 2025-11-16
-------------------

Highlights
- Multi/sub‑agent runtime: per‑agent conversations, model configs, tool defaults, and optional context‑window clamps for sub‑agents.
- Interleaved reasoning: tool/action → reflect → resume loop with improved eventing and resilience.
- Event‑driven Python CLI: revised streaming pipeline, better tool result ordering, and richer in‑chat commands.
- Web API improvements: WebSocket streaming fixes and GitHub webhook integration groundwork.

Added
- In‑chat commands:
  - `/models`, `/model set <MODEL_ID>` for runtime model selection.
  - `/stream on|off` to toggle token streaming.
  - Checkpoints: `/checkpoint`, `/checkpoints`, `/rollback <id>`, `/branch <id> [name]`.
  - Diagnostics: `/tokens`, `/tokens detail`, `/truncations [limit]`.
  - Context helpers: `/context add|list|write|edit|remove|note|clear`.
- Run Mode commands in chat: `/run task "Name" [desc]`, `/run continuous ["Name" [desc]]`.
- Project/Task management commands exposed more prominently in CLI flows.
- Image support surfaced in the CLI UX (drag‑and‑drop behavior in TUI experiments).

Changed
- Python CLI refactor to an event‑driven streaming architecture; improved rendering and layout.
- Model/provider configuration flow and selection UI refreshed (interactive `/models`).
- Prompting improvements and adoption of OpenRouter Responses API where available.

Fixed
- Tools reliability: multi‑edit and code execution stability improvements.
- WebSocket streaming stability and Run Mode coordination issues.
- Numerous UI fixes (reasoning pane, code fences, duplicate message prevention, settings hotkeys).

Notes
- No breaking API changes expected for typical users. Some CLI command names/locations have been consolidated; run `/help` in chat or see the CLI docs for details.
- The TypeScript CLI is experimental and not included in the PyPI package.