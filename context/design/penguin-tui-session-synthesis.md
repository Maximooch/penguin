# Penguin TUI: session history and design direction

**Scope:** Every session in the Penguin and Codex TUI shortlist: 10 Penguin sessions and 8 Codex discussions, plus a duplicate Codex archive entry. Dates are local session start dates in 2026; long threads cover later work. This is a synthesis of local transcripts and repo records, not a complete search of every TUI mention or a current upstream release audit.

**How to read the status labels:** **On main** means the cited change is in the local `main` history. **Implemented in session** means the transcript reports a working change or tests, not that it shipped. **Draft**, **Proposal**, and **Diagnosis** mean exactly that. Historical test counts and timings describe those runs, not fresh validation.

## The short version

Penguin should borrow OpenCode’s terminal interaction patterns while keeping Penguin responsible for what actually happened: which run is active, what is waiting for approval, what was saved, and why work stopped. The early fork put too much of that translation into the prompt and sync components. Both the gradual fork cleanup and the experimental V2 client were attempts to move that work behind a small, testable server boundary.

The sessions also explain why that matters to users. A spinner disappeared while work was still running; the same answer appeared twice live but was saved once; a V2 timer hid most of the wait; and missing usage data looked like zero dollars. These are different bugs with a shared lesson: the interface must not guess at facts the backend can report. Once those facts are reliable, the strongest Penguin-specific feature is a keyboard-driven view of active work, blockers, approvals, and evidence—not a larger chat transcript.

## How the pieces fit

```mermaid
flowchart LR
    User[Keyboard and terminal] --> TUI[Penguin terminal client]
    TUI -->|Requests and initial state| API[Penguin web API]
    API --> Runtime[Penguin runtime]
    Runtime --> Store[Saved session and message state]
    Store -->|Load or reload| API
    Runtime -->|Public events| Ledger[Durable event ledger]
    Runtime -->|Live updates| Stream[Event stream]
    Ledger -->|Scoped replay| Stream
    Stream -->|Update display| TUI
    TUI -->|Status and notifications| Term[Terminal or multiplexer]
```

The bundled client is derived from OpenCode and uses SolidJS and OpenTUI. It loads a snapshot over HTTP and receives updates over server-sent events (SSE). The server owns execution and saved records; the terminal owns presentation, shortcuts, and temporary UI state. The ledger is a bounded replay history, not a second source of saved conversations. The opt-in V2 experiment uses a different compatibility API and did **not** ship with all the bundled client's replay and interaction features.

```text
APR             MAY             JUN             JUL             AUG             SEP             OCT
Architecture -> Fork audit   -> Event ledger -> Onboarding   -> V2 draft    -> Upstream audit -> Terminal status
Themes          UX brainstorm   Link prototype   Cancellation    Search + boot   Permissions      Math + metrics
```

## Session-by-session record

### April — architecture and appearance

#### Apr 21 · Codex — Document TUI architecture
`019db052-81f8-79e3-8e14-9d10330525ef` · **Documentation and design**

The request was to give the OpenCode-derived TUI its own architecture map rather than bury it in the Python server documentation. The session wrote `penguin-tui/architecture.md`, mapping the launcher, client providers, API/event connection, synchronized state, and Penguin-specific send path. A preview failed on Mermaid labels containing inline-code backticks; simplifying the labels fixed it. The discussion then proposed a workflow board showing implementation, testing, use, and verification; a checkpoint/fork timeline; context budgets and truncation explanations; a multi-agent view; and a common approval inbox. These were product directions, not shipped features.

#### Apr 26 · Penguin — Penguin TUI Theme Ideas
`session_20260426_062720_71e401d4` · **On main: `1ef20d52a`**

A design brainstorm turned into nine registered themes: Emperor, Glacier High Contrast, Krill, Midnight Terminal, Penguin Classic, Polar Night, Research Lab, Solar Ice, and Tux. The range intentionally included both Penguin branding and practical alternatives such as high contrast. The change added palettes, not new rendering behavior. Making Emperor the default was a separate follow-up (`f0dc3046a`), not part of the theme-addition commit.

### May — worktree setup, fork cleanup, and product direction

#### May 21 · Codex — Create TUI upstream worktree
`019e4dc5-a220-74b0-b7df-93833440a4f8` · **Worktree and audit**

The session set up `penguin-tui-opencode-upstream` without disturbing the browser-fix checkout, working around tight disk space. It compared the embedded OpenCode baseline with upstream and found the largest Penguin-specific changes in the prompt, state synchronization, and SDK glue. The recommendation was to audit first, compare a stable release and a development snapshot separately, and move compatibility into Penguin's backend rather than maintain a large UI patch. The OpenTUI renderer upgrade and Link's event mapping were identified as separate risks. A later detour tested session titles: a greeting could be displayed as an inferred title without being saved, while a later substantive prompt triggered a generated title and a header update. Renaming the misleading log field was discussed, not established as shipped here.

#### May 25 · Codex — Upstream worktree archive copy
`019e5fac-6fe8-7fe0-9db7-1aaec3c2a991` · **Duplicate archive entry**

This entry contains the same worktree, upstream audit, and title discussion as the May 21 thread. It is listed for lookup, not counted as a second implementation or another design decision.

#### May 27 · Codex — Onboard penguin-tui upstream
`019e684e-e26f-76a2-97ad-e18b30f2d30a` · **Long-running implementation and review**

This is the main history of the incremental fork cleanup. It followed the worktree plan through narrowing the SDK, prompt, and initial-load changes; importing selected upstream behavior; and moving event and session semantics toward the server. One investigation found that Penguin could advertise `idle` at a stream or tool boundary even though the overall run was still working. The spinner was disappearing because of run-state reporting, not simply because its animation timer failed. Another found two turns mixed into one saved assistant message; the backend API reproduced the ordering error, so it was not just a display bug.

The Phase 11 work separated the ID of an event in the stream from IDs of messages and parts, hardened the compatibility projection, and exposed the limits of in-memory replay. This thread proposed Phase 11.5 as a dedicated durable-ledger step before new UI consumers. It reviewed PR #66 while still open; the later Penguin implementation thread records the merge. Read [the upstream plan](../tasks/penguin-tui-upstream.md) for phase-by-phase details.

#### May 27 · Penguin — Brainstorming Penguin TUI Improvements
`session_20260527_173835_a0ed4f50` · **Proposal**

The session asked what the terminal could do that a generic chat UI does not. Its ideas fell into four groups: **operate work** (project/task dashboard, subagent board, clarification inbox); **understand work** (runtime timeline, tool cards, context budget and truncation view); **review work** (diffs, tests, checkpoints, branches); and **find or start work** (session and artifact search, blueprint import). The important constraint was to fix the client/server boundary before adding dashboards: none should infer run state from incidental transcript text. A project view with blockers and evidence was a stronger bet than implementing every widget.

### June and July — make live work reliable

#### Jun 29 · Codex — Update fonts and colors
`019f15a9-4d3f-7a03-8978-0c24b6ef1ed2` · **Link prototype, not a Penguin feature**

This cross-product thread worked on Link's web appearance and composer. It ended with a stand-alone model-picker prototype and variants, then split model, reasoning intensity, and fast mode into separate controls. It borrowed the Penguin/OpenCode idea of a compact strip above the composer showing mode, model/provider, reasoning, fast mode, progress, and keyboard hints. The session reported typechecking and a working prototype route, not production integration. The useful idea for Penguin is that configuration and live state can be readable at a glance without filling the input area with controls.

#### Jun 30 · Penguin — Implement Phase 11.5 Runtime Event Handling
`session_20260630_154805_996ec8e4` · **On main: PR #66, `8b3c2f105`**

The session turned the Phase 11 event shape into a SQLite history of redacted public events, written when events are emitted. A client can reconnect with its last event ID; if that record aged out, the server explicitly says replay has a gap and the client must reload the affected state. Count, age, and soft disk-size limits bound retention. If a slow live client misses a frame, the live queue is not the recovery record; replay comes from the ledger.

Review tightened transaction rollback, size cleanup around SQLite checkpoints, and which failed cursor is reported. Focused tests covered ordering, replay, scope, retention, slow clients, and cleanup failures. Moving sequence assignment fully into durable storage was still a separate item, and the PR did not build an analytics UI.

#### Jul 13 · Penguin — How the Penguin TUI works
`session_20260713_095047_0bd9010f` · **Architecture walkthrough**

The walkthrough follows `penguin` or `ptui` from the launcher into the client. The TUI loads sessions, providers, configuration, and workspace details in parallel, then loads the full transcript and other details for the selected session. On send, it can display a temporary user message immediately while the server takes the real request. Batched live events then fill in assistant text, tools, approvals, and status. Reconnect and reload are part of this design, not optional polish. This session explains the bundled client; it is not a claim that the later V2 prototype has identical behavior.

#### Jul 14 · Penguin — Fix First-Run Onboarding, OpenRouter Requirement, and TUI Cancellation
`session_20260714_225442_5bb1e459` · **On main: PR #77, `ccda0fc5d`**

Windows 11 testing exposed three clear first-run problems: an unwanted OpenRouter key requirement, a missing/outdated setup flow, and Escape appearing not to stop a run promptly. The changes put setup before the TUI when needed, allowed provider/model/credential steps to be skipped, and kept the workspace as the essential choice. Cancellation work made cleanup and its bookkeeping deterministic; the thread also covered Google credential aliases and malformed setup errors. A first test fix missed a Python 3.12 callback race, so the follow-up moved deregistration into the cleanup coroutine and verified both CI Python variants and the TUI contract. The separate provider/network hang was raised but not established as fixed by that PR.

### August — V2 experiment, latency, and duplicate output

#### Aug 2 · Codex — OpenCode v2.0 and Penguin's upstream sync
`019fc3a1-b172-79e1-84c7-7129980d6030` · **Draft PR #90 in the session record**

OpenCode V2 was treated as a different API and plugin target, not a routine rebase. The implementation pinned an upstream binary, kept V1 as the default, exposed a Penguin-backed V2 API and event stream, and used a narrow plugin for Penguin customization. The draft showed home/session navigation, text prompts, tools, interruption, approvals/forms, and model/agent selection, with contract tests and separate packaging. Queueing/steering, attachments, durable replay, PTY, diffs/undo, and multi-tab/background UX were deferred or explicitly unsupported. Being in the worktree did not launch V2 by itself; the explicit selector and matching binary were required. See the [later V2 refresh audit](../tasks/penguin-tui-opencode-v2-refresh.md) for the artifact and protocol changes after the pin.

The thread also caught two misleading numbers. In one DeepSeek session the provider reported about 6.53 cents, but Penguin saved about 0.31 cents by keeping only the final model call per turn; the TUI rounded that incomplete total to `$0.00`. In one V2 `hi` request the displayed timer said 8.3 seconds, but submit-to-answer was about 23.7 seconds. The missing time was mainly a scan of roughly 3,324 conversation files before admitting the prompt. A separate child-session query scanned history again. A scope warning made persistence after reopen worth verifying; it was not proof that the answer was lost.

```text
One V2 prompt trace — approximate seconds, not a benchmark
Prompt admission / history scan  14.4 s  ██████████████
Session preparation               0.6 s  ▌
Provider request                  8.1 s  ████████
Finalize and render              ~0.1 s  ▏
```

The stage measurements are rounded and do not sum exactly to the observed wall time. The timer lesson is to start at submit, then account separately for server admission and provider work.

#### Aug 25 · Penguin — Optimize Penguin File Search Performance
`session_20260825_173022_9272d4bd` · **On main: `43d326dd0`**

Slow `@file` lookup moved from repeated route-level work to a workspace index owned by a search service. The service manages concurrent builds and filesystem updates; the client debounces typing. Background warmup overlapped server startup rather than blocking it, but a query sent before warmup completed could still wait for that same build. On the measured workspace the build took roughly 1.1–1.5 seconds. The user confirmed the improvement and noticed an important behavior gap: the index skipped known expensive directories but did not honor project `.gitignore` rules at that point. An ignore-list decision belongs in search policy; it should not be confused with filesystem authorization.

#### Aug 25 · Penguin — Web server and TUI startup performance
`session_20260825_192809_cd6d1453` · **Investigation and proposal**

The transcript had no final user-facing report; the [startup plan](../tasks/web-tui-startup-performance-plan.md) records the profiling. Cold server readiness took 10.3 seconds in the regular workspace versus 2.5 seconds in an empty one. Rebuilding the index for 3,453 conversation files took 5.2–6.6 seconds. Routine changes could mark the entire index stale; eager core setup delayed port binding; imports and blocking bootstrap work added overhead. Warm launcher overhead was about 112 ms, so optimizing the terminal renderer first would miss the main bottleneck. The plan recommended incremental index repair, a clear liveness/readiness split, deferred imports, and taking blocking work off request paths. These figures are one local baseline, not a promised launch time.

#### Aug 25 · Codex — Diagnose duplicate streaming
`01a03bf7-5a3c-7373-9b94-223bf52abca5` · **Diagnosis**

Both the saved Penguin transcript and Link's stored copy contained a single answer. The live event log showed two assistant message IDs carrying the same incremental text. A startup profiling experiment had created another `PenguinCore` inside the live server process; both cores listened to a shared event bus and translated the same raw chunks. That explains the live duplicate without blaming the provider or treating a Link change as the root cause. The design implication is to give listeners a clear lifecycle and keep profiling out of the live process. A separate abrupt-stop investigation in the same thread found a deliberate repeated-tool-result stop, not a network cutoff. The UI needed to explain that stop rather than merely cease updating. The thread is evidence of diagnosis, not a merged lifecycle fix.

### September — permissions and the next upstream pass

#### Sep 12 · Codex — Fix TUI tool permission boundaries
`01a09891-67ba-7872-9e86-8b6268407b74` · **Implemented in session**

Sibling-worktree edits failed at multiple layers: the tool denied the path, the approval request did not wait for a decision, and the editing layer independently rejected the operation. The reported fix made an out-of-workspace action wait for the TUI decision and resume the original call only on approval. The thread then added a deliberately session-scoped Full access setting reachable from `/permissions`, the prompt status label, or an approval prompt. It did not carry to new sessions or across backend restarts, and switching back cleared remembered approvals. The session reported 139 backend and four TUI client tests passing, with two unrelated type errors still present. The important invariant is that the server enforces the granted scope end to end; a badge or a chat message is not authorization.

#### Sep 24 · Penguin — Catch Up Penguin TUI with OpenCode’s Latest Features
`session_20260924_165505_d5eb4f56` · **Upstream audit and proposal**

The session compared the embedded fork with upstream as of September 24. It identified active-run steering and queued prompts, project/session navigation, a command palette and side questions, diff review, plugin extension points, and work toward a separate client package. It distinguished released features, V2 documentation, and development-branch plans instead of treating them as one release. The recommended approach was to pin an exact upstream target, keep feature parity separate from code parity, harden the Penguin boundary, and import features in small slices. Penguin's differentiation would come from showing project state, subagent work, approvals, checkpoints, and context decisions—not from maintaining a more customized fork for its own sake.

### October — useful signals outside and inside the terminal

#### Oct 8 · Codex — Explore OSC 7501 support
`01a11e6d-81ea-7161-a8e1-53a4a80e4cae` · **On main: `01dd7a881`**

OSC 7501 is a way for the program to report structured status to a supporting terminal. The user saw tab titles change but not richer status in cmux. Those were separate behaviors: Penguin can emit a status record, but the terminal decides whether to display it. This changed the design from relying on one protocol to treating rich status as optional, with compatible notification paths and useful details. The session also found that enabling details alone could not show a response excerpt if the completion notification never received the text. The committed work made details default on; the notification title change was deferred. The session reported 238 tests and a TypeScript check passing. None of that guarantees identical display in every terminal.

#### Oct 8 · Penguin — Add Token Speed and Cache Profiling, Fix Model Cost Estimates
`session_20261008_234314_a1c5490c` · **Proposal**

The requested sidebar and server-log stats were useful, but the thread recommended fixing accounting before showing new figures. Missing charges were being normalized to zero; some totals double-counted cached or reasoning tokens; and some cache-write fields were missed. The proposed contract distinguishes provider-reported, estimated, unknown, and subscription usage, and totals every provider call in a turn using non-overlapping categories. After that, expose request latency, time to first visible output, output rate, and cache read/write information. A session's share of a subscription limit should remain unknown unless supported by actual quota data. This is the broader design response to the V2 cost and timing examples, not a report that the dashboard shipped.

#### Oct 9 · Penguin — Adding LaTeX Rendering to the Penguin OpenTUI Interface
`session_20261009_233743_7fd01568` · **Proposal**

Treat math as presentation: preserve original Markdown/TeX in stored messages and exports and render equations only in the terminal transcript. The first release should handle display equations in terminal cells, with compact inline rendering and image-based typesetting considered later. The parser must avoid interpreting code or ordinary prices as math, tolerate incomplete streamed expressions, and fall back to source for malformed or unsupported input. The thread identified an existing OpenTUI/Solid package worth trying, but its OpenTUI pin differed from Penguin's; it was not a drop-in dependency. A small renderer trial is enough to prove the idea without changing the server or event protocol.

## Recommended next steps

| Order | Do this | Evidence it is ready |
|---|---|---|
| 1 | Make run state, permissions, and replay trustworthy before adding UI that depends on them. | A run remains visibly active across provider/tool gaps; waiting approvals are scoped; reconnect and reopen converge on one transcript; a terminal stop says why. |
| 2 | Measure from the user's action, not from the easiest server hook. | Repeat cold boot, warm boot, first file search, and prompt submission with both small and large histories. Separate admission, provider wait, and final rendering; remove full-history scans from interactive paths. |
| 3 | Refresh upstream in tested slices; keep a reversible fallback for V2. | Record the exact artifact and API target. Test real client boot, send, cancel, approval, reconnect, and reopen. Document intentionally unsupported features. |
| 4 | Build one Penguin-specific workflow: **Active work and needs input**. | From one keyboard-driven view, find an active or blocked run, see its agent and last meaningful event, open its transcript, and answer or review it without losing context. Use existing events and session records first. |
| 5 | Add understandable metrics and renderer polish independently. | Cost never reads as free when unknown; timings include time the user actually waited; math failures preserve readable source; rich terminal notifications degrade gracefully. |

## Related repo records

- [TUI architecture](../../penguin-tui/architecture.md) — the bundled client and server boundary.
- [Upstream alignment plan](../tasks/penguin-tui-upstream.md) — phase records, including the event envelope and durable ledger.
- [OpenCode V2 refresh audit](../tasks/penguin-tui-opencode-v2-refresh.md) — what changed after the experimental pin.
- [Web and TUI startup performance plan](../tasks/web-tui-startup-performance-plan.md) — the August profiling baseline and proposed changes.
