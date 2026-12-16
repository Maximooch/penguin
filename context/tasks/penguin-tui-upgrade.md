# Penguin TUI upgrade — December 2026

**Status:** Candidate audited on December 11, 2026 UTC. Not shipped. Keep the
existing client as the default and rollback path while the V2 route is proven.

## Decision

Target the released [OpenCode v2.5.1](https://github.com/anomalyco/opencode/releases/tag/v2.5.1)
(`d98c6c183c72d0f9aa66108721b2a27c04936df2`, `@opencode/cli@2.5.1`, released
December 9, 2026 UTC). GitHub's latest release and npm's `latest` agreed in this
audit. Pin the verified artifact rather than resolving `latest` at startup.
Keep Penguin as the runtime, permissions, session storage, and event authority.
Use the upstream client with a thin Python compatibility layer and a small
Penguin-owned TUI plugin. Do not transplant the old renderer into the new API
or migrate Penguin's on-disk sessions into OpenCode's store.

| Baseline | Role |
|---|---|
| `main`: `penguin-tui/packages/opencode` at embedded version 1.1.48; OpenTUI 0.1.75 | Current client; inventory Penguin behavior before replacing it. Its launcher has both patched URL mode and legacy `attach` paths. |
| [Draft PR #90](https://github.com/Maximooch/penguin/pull/90) | Reference for an opt-in binary, dedicated V2 routes, event projection, and plugin. Replay useful changes on current `main`; don't merge the stale base wholesale. |
| Historical [2.0.18 refresh](penguin-tui-opencode-v2-refresh.md) | Partial port; not a released Penguin baseline. Reuse fixes with tests, not its assumptions about the finished contract. |
| OpenCode 2.5.1; OpenTUI 0.9.13 | Candidate. Renderer/platform behavior and Penguin wire compatibility are separate test surfaces. |

## What the code and binary show

- Compared tagged [`packages/protocol/openapi.json`](https://github.com/anomalyco/opencode/blob/v2.5.1/packages/protocol/openapi.json)
  by HTTP method and path: 2.0.18 has 136 operations; 2.5.1 has 212 (76 added,
  none removed by that metric). This does **not** establish schema compatibility
  or mean Penguin needs 212 routes. Diff the response/request shapes and event
  manifest for calls the client actually makes.
- `packages/cli/src/services/server-connection.ts` validates `GET /api/info`
  for an explicit `--server`; a version mismatch is a warning, not a hard
  gate. The released CLI has no `attach` command in its help. Explicit server
  mode uses Basic auth (`opencode` username; `OPENCODE_PASSWORD`, with
  `OPENCODE_SERVER_PASSWORD` fallback). Keep Penguin startup readiness on
  `/api/v1/health` and test the auth bridge for protected routes and SSE. Do
  not pass permissions or credentials through plugin state or command-line args.
- On macOS arm64, the upstream platform tarball matched npm's SHA-512 integrity
  metadata and its binary reported `opencode v2.5.1`. Against the historical
  2.0.18 refresh worktree on loopback with auth off, the released binary's
  `--server … api GET /api/info` succeeded with the mismatch warning. Direct
  HTTP probes returned `200` for `/api/info`, `/api/location`, `/api/session`,
  `/api/session/active`, and `/api/permission/request`; `/api/config`,
  `/api/model/default`, and `/api/form` returned `404`. These are contract
  probes, not evidence of a working interactive TUI. Not every missing route
  is a startup dependency: the default CLI passes its own local TUI config
  into `packages/tui/src/app.tsx`.
- `packages/client/src/solid/data.ts` handles `server.connected` by refreshing
  active sessions and location state. Reconnect therefore needs meaningful
  snapshots and stable IDs, not just a connected frame. The historical V2
  stream is volatile; Penguin's native event ledger already exists on `main`.
  Verify which V2 state can recover by rehydration and where the existing
  ledger or explicit gap handling is needed. Neither means crash-safe tool
  replay.
- The [typed plugin slots](https://github.com/anomalyco/opencode/blob/v2.5.1/packages/plugin/src/tui/context.ts)
  include `home.footer`, `prompt.footer`, `session.composer.top`, and
  `sidebar.content`. Start there and with commands. Test actual discovery from
  Penguin's config, the published plugin ABI, keyboard behavior, and what
  upstream features remain visible against a partial server. Don't rely on a
  slot for replacing the entry splash or claim unsupported controls work.

## Implementation and promotion gates

1. **Bring the thin V2 integration forward on current main.** Pin binary,
   protocol fixture, plugin ABI, and CI artifact metadata together. Separate
   V1/V2 cache and sidecar names; test install, auth failure and recovery,
   local autostart, external-server mode, and rollback to V1. Make sure the
   upstream updater cannot replace the Penguin-managed binary unexpectedly.
2. **Prove one complete session with the packaged client.** Cover Home,
   browse/create/reopen, model and agent selection, text prompt with tool
   progress, approve/deny and answer/cancel, and interrupt. Trace boot and
   session traffic to choose routes. Prioritize location/scoping, session
   identity and ordering, form/permission payloads, interrupt result, and
   transcript persistence. Return explicit unsupported behavior rather than a
   fake successful mutation for PTY, inbox/steer, worktrees, or undo. Verify
   those controls are absent or give an actionable error before promotion.
3. **Test lifecycle, parity, and distribution.** Drop the stream mid-turn and
   restart the backend; reopen and compare transcript, settled interactions,
   and run state. Include workspace isolation and authenticated HTTP/SSE;
   compare with V1 on macOS, Linux, and Windows. Record cold launch, warm
   launch, and submit-to-first-output on small and large histories. Inventory
   V1 `@file`, model selection, and project/task commands; document or replace
   regressions before flipping the default. A green API suite isn't a packaged
   client acceptance test.
4. **Add Penguin design in a separate change.** First: a quiet composer with
   explicit runtime states (`running`, `needs approval`, `interrupted`,
   `reconnecting`, `failed`) and model/workspace context. Second: an on-demand
   work view with active sessions, child agents, and attention items; selecting
   one opens the real session. Add diff/test/checkpoint evidence only where
   Penguin exposes trustworthy source data. No decorative splash or new
   renderer fork in the migration's critical path.

## Ecosystem references and what to borrow

| Interface | Borrow for Penguin |
|---|---|
| [OpenCode 2](https://github.com/anomalyco/opencode/tree/v2.5.1/packages/tui/src) | Keep upstream transcript, composer, navigation, and session controls where Penguin honors their contract. |
| [Claude Code agent view](https://code.claude.com/docs/en/agent-view) | Attention-first cross-session list, quick peek, then attach to the actual session. |
| [Codex App Server](https://learn.chatgpt.com/docs/app-server) | Acknowledge steering or stop requests separately from the resulting turn state. |
| [Pi sessions](https://docs.pi.dev/latest/sessions) and [extensions](https://docs.pi.dev/latest/extensions) | Keyboard-first navigation; put product-specific panels behind commands rather than crowd the composer. |
| [Hermes TUI](https://hermesagent.com/docs/user-guide/tui) | Inspect subagent/process work on demand; surface blockers without copying all background output into chat. |

## How to read the older plans

- [Session synthesis](../design/penguin-tui-session-synthesis.md): design and
  implementation history; reuse its decisions about runtime-owned state.
- [Upstream alignment](penguin-tui-upstream.md), [fork alignment](tui-opencode-fork-alignment-plan.md),
  [implementation](tui-opencode-implementation.md), and [post-merge](tui-post-merge-plan.md):
  V1 behavior, parity, and release history. Not the V2 implementation queue.
- [2.0.18 refresh](penguin-tui-opencode-v2-refresh.md): historical contract
  evidence and test cases; superseded here for the candidate and rollout.
- [Startup performance](web-tui-startup-performance-plan.md): August baseline,
  not a current benchmark. Current main already deferred several imports and
  changed session-index locking; remeasure before reopening those items.
- [Core bridge extraction](core-tui-bridge-extraction.md): architecture history.
  Reuse the current services; a second core refactor isn't a prerequisite.
