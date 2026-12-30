# Penguin backlog review guide

See [what changes in Penguin](./backlog-changes.md) for a plain-English guide to each draft.

This index maps the 54 workstreams to draft pull requests. A link indicates
work submitted for review. Some workstreams span several releases. The notes
describe remaining work, evidence limits and operator decisions. Items marked
as held are excluded from active implementation.

## Review order

Start with [#179](https://github.com/Maximooch/penguin/pull/179). Each draft targets its immediate parent. Review from the
base of a stack upward, then recheck the combined changes before landing them.
[#222](https://github.com/Maximooch/penguin/pull/222) brings together [#221](https://github.com/Maximooch/penguin/pull/221) and the strict session loader from [#191](https://github.com/Maximooch/penguin/pull/191).
Review both dependencies before child recovery. [#229](https://github.com/Maximooch/penguin/pull/229) joins [#224](https://github.com/Maximooch/penguin/pull/224) and
[#200](https://github.com/Maximooch/penguin/pull/200). [#232](https://github.com/Maximooch/penguin/pull/232) joins [#231](https://github.com/Maximooch/penguin/pull/231) and [#229](https://github.com/Maximooch/penguin/pull/229). Review both sides
before checking the combined behavior. [#246](https://github.com/Maximooch/penguin/pull/246) joins [#243](https://github.com/Maximooch/penguin/pull/243) and
[#242](https://github.com/Maximooch/penguin/pull/242). [#247](https://github.com/Maximooch/penguin/pull/247) joins [#246](https://github.com/Maximooch/penguin/pull/246) and [#245](https://github.com/Maximooch/penguin/pull/245).
[#253](https://github.com/Maximooch/penguin/pull/253) joins [#249](https://github.com/Maximooch/penguin/pull/249) and [#188](https://github.com/Maximooch/penguin/pull/188). [#255](https://github.com/Maximooch/penguin/pull/255) adds [#194](https://github.com/Maximooch/penguin/pull/194),
[#202](https://github.com/Maximooch/penguin/pull/202) and [#215](https://github.com/Maximooch/penguin/pull/215) to [#252](https://github.com/Maximooch/penguin/pull/252). [#256](https://github.com/Maximooch/penguin/pull/256) adds [#248](https://github.com/Maximooch/penguin/pull/248) and
[#214](https://github.com/Maximooch/penguin/pull/214) to [#250](https://github.com/Maximooch/penguin/pull/250).
[#261](https://github.com/Maximooch/penguin/pull/261) joins [#229](https://github.com/Maximooch/penguin/pull/229) and [#252](https://github.com/Maximooch/penguin/pull/252). [#262](https://github.com/Maximooch/penguin/pull/262) adds [#199](https://github.com/Maximooch/penguin/pull/199)
and [#186](https://github.com/Maximooch/penguin/pull/186) to [#257](https://github.com/Maximooch/penguin/pull/257).
[#263](https://github.com/Maximooch/penguin/pull/263) adds [#214](https://github.com/Maximooch/penguin/pull/214) to [#260](https://github.com/Maximooch/penguin/pull/260). [#264](https://github.com/Maximooch/penguin/pull/264) combines [#263](https://github.com/Maximooch/penguin/pull/263)
with [#196](https://github.com/Maximooch/penguin/pull/196), [#202](https://github.com/Maximooch/penguin/pull/202) and [#258](https://github.com/Maximooch/penguin/pull/258). [#265](https://github.com/Maximooch/penguin/pull/265) adds [#252](https://github.com/Maximooch/penguin/pull/252)
to [#258](https://github.com/Maximooch/penguin/pull/258). [#267](https://github.com/Maximooch/penguin/pull/267) adds [#252](https://github.com/Maximooch/penguin/pull/252) to [#266](https://github.com/Maximooch/penguin/pull/266). [#268](https://github.com/Maximooch/penguin/pull/268)
joins [#260](https://github.com/Maximooch/penguin/pull/260), [#198](https://github.com/Maximooch/penguin/pull/198) and [#202](https://github.com/Maximooch/penguin/pull/202). [#269](https://github.com/Maximooch/penguin/pull/269) combines [#264](https://github.com/Maximooch/penguin/pull/264),
[#261](https://github.com/Maximooch/penguin/pull/261), [#255](https://github.com/Maximooch/penguin/pull/255) and [#266](https://github.com/Maximooch/penguin/pull/266) for [#270](https://github.com/Maximooch/penguin/pull/270). [#271](https://github.com/Maximooch/penguin/pull/271) joins
[#264](https://github.com/Maximooch/penguin/pull/264), [#256](https://github.com/Maximooch/penguin/pull/256) and [#225](https://github.com/Maximooch/penguin/pull/225). [#272](https://github.com/Maximooch/penguin/pull/272) combines [#266](https://github.com/Maximooch/penguin/pull/266),
[#182](https://github.com/Maximooch/penguin/pull/182) and [#202](https://github.com/Maximooch/penguin/pull/202).
[#275](https://github.com/Maximooch/penguin/pull/275) combines [#269](https://github.com/Maximooch/penguin/pull/269), [#274](https://github.com/Maximooch/penguin/pull/274), [#267](https://github.com/Maximooch/penguin/pull/267), [#259](https://github.com/Maximooch/penguin/pull/259) and [#213](https://github.com/Maximooch/penguin/pull/213).
[#277](https://github.com/Maximooch/penguin/pull/277) combines [#271](https://github.com/Maximooch/penguin/pull/271) and [#272](https://github.com/Maximooch/penguin/pull/272). [#278](https://github.com/Maximooch/penguin/pull/278) combines [#273](https://github.com/Maximooch/penguin/pull/273)
and [#271](https://github.com/Maximooch/penguin/pull/271). [#281](https://github.com/Maximooch/penguin/pull/281) adds [#198](https://github.com/Maximooch/penguin/pull/198) and [#219](https://github.com/Maximooch/penguin/pull/219) to [#277](https://github.com/Maximooch/penguin/pull/277).
[#282](https://github.com/Maximooch/penguin/pull/282) joins [#278](https://github.com/Maximooch/penguin/pull/278) and [#219](https://github.com/Maximooch/penguin/pull/219).

**Combined backend.** [#283](https://github.com/Maximooch/penguin/pull/283) brings together [#280](https://github.com/Maximooch/penguin/pull/280), [#262](https://github.com/Maximooch/penguin/pull/262), [#265](https://github.com/Maximooch/penguin/pull/265),
[#268](https://github.com/Maximooch/penguin/pull/268), [#277](https://github.com/Maximooch/penguin/pull/277), [#278](https://github.com/Maximooch/penguin/pull/278), [#281](https://github.com/Maximooch/penguin/pull/281), [#282](https://github.com/Maximooch/penguin/pull/282) and the updated base in
[#179](https://github.com/Maximooch/penguin/pull/179). Its isolated Windows run passed 6,340 tests with 92 skipped and
116 deselected. Later layers have separate verification. The TUI safety
changes in [#184](https://github.com/Maximooch/penguin/pull/184) remain independent. [#296](https://github.com/Maximooch/penguin/pull/296) combines [#292](https://github.com/Maximooch/penguin/pull/292) with
[#291](https://github.com/Maximooch/penguin/pull/291) and verifies the contents of the wheel and source archive.

[#298](https://github.com/Maximooch/penguin/pull/298) combines [#296](https://github.com/Maximooch/penguin/pull/296) and [#284](https://github.com/Maximooch/penguin/pull/284). [#304](https://github.com/Maximooch/penguin/pull/304) brings together [#298](https://github.com/Maximooch/penguin/pull/298),
[#299](https://github.com/Maximooch/penguin/pull/299) and [#300](https://github.com/Maximooch/penguin/pull/300). The isolated backend through [#307](https://github.com/Maximooch/penguin/pull/307) passed 7,024
tests. [#310](https://github.com/Maximooch/penguin/pull/310) combines [#309](https://github.com/Maximooch/penguin/pull/309), [#307](https://github.com/Maximooch/penguin/pull/307) and [#303](https://github.com/Maximooch/penguin/pull/303). [#313](https://github.com/Maximooch/penguin/pull/313) adds
[#308](https://github.com/Maximooch/penguin/pull/308) to [#310](https://github.com/Maximooch/penguin/pull/310). [#316](https://github.com/Maximooch/penguin/pull/316) joins [#312](https://github.com/Maximooch/penguin/pull/312), [#313](https://github.com/Maximooch/penguin/pull/313) and [#315](https://github.com/Maximooch/penguin/pull/315).
The Windows run at this point passed 7,211 tests with 95 skipped and
116 deselected. It used temporary profiles, fake Redis and optional
credential-store test dependencies. Subsequent drafts have their own tests.

Live model spend, live service installation, deployments and external Link
actions are separate from the offline verification in these drafts.

**Windows test isolation.** When testing earlier layers without [#214](https://github.com/Maximooch/penguin/pull/214),
use a disposable profile. Set HOME, USERPROFILE, APPDATA, XDG_CONFIG_HOME,
PENGUIN_CONFIG_PATH, PENGUIN_WORKSPACE, PENGUIN_RUNTIME_EVENT_LEDGER_PATH
and both PENGUIN_PROVIDER_CREDENTIALS_STORE and PENGUIN_PROVIDER_AUTH_STORE
to isolated paths. Older fixtures can otherwise write dummy provider data
to a real user profile. Keep live provider and GitHub smoke switches off.

## Scope and verification

- Preserve per-call provider results and task-local compatibility getters.
  Each client owns its model configuration.
- Require explicit user trust for project MCP. Unknown tools and unregistered
  agents fail closed. Permission bypass requires an explicit process setting.
- Retry failed discovery on demand with bounded backoff. End failed assistant
  streams and settle accepted receipts only after confirming owner exit.
- Keep the existing runtime diagnostics default. Verify disputed modules,
  dynamic imports, entry points and packaging before removing anything.
- Use deterministic providers and fault injection for correctness. A static
  audit, a wire fixture and a live integration run provide different evidence.
  Check individual draft descriptions for test counts, skips and platform limits.
- Keep the earlier state-machine audit and draft Bend rules open for human
  review. Earlier commits do not imply sign-off.

## P0 Critical fixes

| ID | Workstream | Drafts | Review notes |
| --- | --- | --- | --- |
| P0.1 | Session identity and native transfer | [#185](https://github.com/Maximooch/penguin/pull/185), [#188](https://github.com/Maximooch/penguin/pull/188), [#191](https://github.com/Maximooch/penguin/pull/191), [#197](https://github.com/Maximooch/penguin/pull/197), [#200](https://github.com/Maximooch/penguin/pull/200) | Link must authorize, persist and restore exports on runtime changes. |
| P0.2 | Permissions, trust and agent policy | [#181](https://github.com/Maximooch/penguin/pull/181), [#183](https://github.com/Maximooch/penguin/pull/183), [#187](https://github.com/Maximooch/penguin/pull/187), [#190](https://github.com/Maximooch/penguin/pull/190), [#194](https://github.com/Maximooch/penguin/pull/194), [#258](https://github.com/Maximooch/penguin/pull/258), [#263](https://github.com/Maximooch/penguin/pull/263), [#271](https://github.com/Maximooch/penguin/pull/271), [#299](https://github.com/Maximooch/penguin/pull/299), [#304](https://github.com/Maximooch/penguin/pull/304), [#306](https://github.com/Maximooch/penguin/pull/306), [#307](https://github.com/Maximooch/penguin/pull/307), [#319](https://github.com/Maximooch/penguin/pull/319), [#321](https://github.com/Maximooch/penguin/pull/321) | Require user trust for project MCP. Deny unknown tools and private agent shells. Scope permission responses, questions and web audit views to credentials. Browser login may be required again. Link still needs to supply session identity. |
| P0.3 | Critical privacy and update safety | [#184](https://github.com/Maximooch/penguin/pull/184), [#189](https://github.com/Maximooch/penguin/pull/189), [#193](https://github.com/Maximooch/penguin/pull/193), [#219](https://github.com/Maximooch/penguin/pull/219), [#298](https://github.com/Maximooch/penguin/pull/298), [#302](https://github.com/Maximooch/penguin/pull/302), [#304](https://github.com/Maximooch/penguin/pull/304), [#306](https://github.com/Maximooch/penguin/pull/306), [#309](https://github.com/Maximooch/penguin/pull/309), [#321](https://github.com/Maximooch/penguin/pull/321) | Review historic credential exposure independently of file removal. Existing clones and Git history are unchanged. |
| P0.4 | OpenRouter wire contracts and prefix reuse | [#192](https://github.com/Maximooch/penguin/pull/192), [#195](https://github.com/Maximooch/penguin/pull/195), [#211](https://github.com/Maximooch/penguin/pull/211), [#216](https://github.com/Maximooch/penguin/pull/216), [#293](https://github.com/Maximooch/penguin/pull/293) | SDK and direct SSE fixtures cover the neutral transport and provider-specific attribution. Live billing remains unmeasured. |
| P0.5 | Per-call model and adapter state | [#180](https://github.com/Maximooch/penguin/pull/180), [#186](https://github.com/Maximooch/penguin/pull/186) | Use private configurations and task-local compatibility getters. Preserve independent OpenAI work. |
| P0.6 | Retry and error transport | [#195](https://github.com/Maximooch/penguin/pull/195), [#201](https://github.com/Maximooch/penguin/pull/201), [#204](https://github.com/Maximooch/penguin/pull/204), [#207](https://github.com/Maximooch/penguin/pull/207), [#293](https://github.com/Maximooch/penguin/pull/293), [#300](https://github.com/Maximooch/penguin/pull/300), [#302](https://github.com/Maximooch/penguin/pull/302), [#303](https://github.com/Maximooch/penguin/pull/303) | One owner controls retries. Reject incomplete groups. Usage recovery only reads receipts. Managed fallback requires trusted authorization before dispatch and a settlement receipt. |
| P0.7 | Functional regressions and Windows baseline | [#179](https://github.com/Maximooch/penguin/pull/179), [#182](https://github.com/Maximooch/penguin/pull/182), [#194](https://github.com/Maximooch/penguin/pull/194), [#202](https://github.com/Maximooch/penguin/pull/202), [#204](https://github.com/Maximooch/penguin/pull/204), [#212](https://github.com/Maximooch/penguin/pull/212), [#214](https://github.com/Maximooch/penguin/pull/214), [#225](https://github.com/Maximooch/penguin/pull/225), [#236](https://github.com/Maximooch/penguin/pull/236), [#239](https://github.com/Maximooch/penguin/pull/239), [#243](https://github.com/Maximooch/penguin/pull/243), [#248](https://github.com/Maximooch/penguin/pull/248), [#280](https://github.com/Maximooch/penguin/pull/280), [#292](https://github.com/Maximooch/penguin/pull/292) | Ordered batches, repeated reads, bare IDs, startup, browser disconnection and headless CLI covered. The historical incident cause remains unverified. |
| P0.8 | Startup and interactive latency | [#185](https://github.com/Maximooch/penguin/pull/185), [#196](https://github.com/Maximooch/penguin/pull/196), [#199](https://github.com/Maximooch/penguin/pull/199) | Verify cold and incremental behavior separately on supported systems. |
| P0.9 | Task claims and workflow gates | [#206](https://github.com/Maximooch/penguin/pull/206), [#210](https://github.com/Maximooch/penguin/pull/210), [#213](https://github.com/Maximooch/penguin/pull/213) | Review native and Temporal evidence, cancellation and restart behavior. |
| P0.10 | Context budgets and aggregate tool output | [#209](https://github.com/Maximooch/penguin/pull/209), [#211](https://github.com/Maximooch/penguin/pull/211), [#216](https://github.com/Maximooch/penguin/pull/216), [#217](https://github.com/Maximooch/penguin/pull/217), [#220](https://github.com/Maximooch/penguin/pull/220), [#273](https://github.com/Maximooch/penguin/pull/273) | Preserve the latest request and complete tool exchanges. Summaries are separately enabled and bounded. Verify actual provider spend separately. |

## P1 High priority

| ID | Workstream | Drafts | Review notes |
| --- | --- | --- | --- |
| P1.1 | Local daemon and OS supervision | [#205](https://github.com/Maximooch/penguin/pull/205) | Manual installation and platform service-manager acceptance remain separate. |
| P1.2 | Timed goals and restart-safe continuation | [#215](https://github.com/Maximooch/penguin/pull/215) | Release requires operator review of unattended scheduling and limits. |
| P1.3 | Execution environments | [#221](https://github.com/Maximooch/penguin/pull/221), [#227](https://github.com/Maximooch/penguin/pull/227) | Check child admission and workspace teardown together. Real remote hosts require operator acceptance. |
| P1.4 | Run API, task evidence and recovery sweeps | [#230](https://github.com/Maximooch/penguin/pull/230), [#234](https://github.com/Maximooch/penguin/pull/234), [#240](https://github.com/Maximooch/penguin/pull/240), [#244](https://github.com/Maximooch/penguin/pull/244), [#249](https://github.com/Maximooch/penguin/pull/249), [#252](https://github.com/Maximooch/penguin/pull/252), [#275](https://github.com/Maximooch/penguin/pull/275), [#276](https://github.com/Maximooch/penguin/pull/276), [#279](https://github.com/Maximooch/penguin/pull/279), [#285](https://github.com/Maximooch/penguin/pull/285), [#311](https://github.com/Maximooch/penguin/pull/311) | Scoped admissions, execution, recovery and approvals share task evidence, status and clarification identity. Estimated reservations do not enforce provider charges. |
| P1.5 | Child agent lifecycle and reliability | [#203](https://github.com/Maximooch/penguin/pull/203), [#208](https://github.com/Maximooch/penguin/pull/208), [#212](https://github.com/Maximooch/penguin/pull/212), [#218](https://github.com/Maximooch/penguin/pull/218), [#222](https://github.com/Maximooch/penguin/pull/222), [#223](https://github.com/Maximooch/penguin/pull/223), [#227](https://github.com/Maximooch/penguin/pull/227), [#228](https://github.com/Maximooch/penguin/pull/228), [#231](https://github.com/Maximooch/penguin/pull/231), [#232](https://github.com/Maximooch/penguin/pull/232), [#235](https://github.com/Maximooch/penguin/pull/235), [#238](https://github.com/Maximooch/penguin/pull/238), [#245](https://github.com/Maximooch/penguin/pull/245), [#247](https://github.com/Maximooch/penguin/pull/247), [#251](https://github.com/Maximooch/penguin/pull/251), [#254](https://github.com/Maximooch/penguin/pull/254), [#317](https://github.com/Maximooch/penguin/pull/317), [#319](https://github.com/Maximooch/penguin/pull/319) | Durable inbox, capacity limits, queued follow-ups, nested execution matrix and session admission across Core and SDK turns. Live provider checks require opt-in. |
| P1.6 | OpenCode V2 rollout | — | Held by request. |
| P1.7 | Bundled V1 reliability and metrics | [#184](https://github.com/Maximooch/penguin/pull/184) | Held after critical fixes by request. |
| P1.8 | State machine closeout | [#185](https://github.com/Maximooch/penguin/pull/185), [#188](https://github.com/Maximooch/penguin/pull/188), [#198](https://github.com/Maximooch/penguin/pull/198), [#202](https://github.com/Maximooch/penguin/pull/202), [#204](https://github.com/Maximooch/penguin/pull/204), [#210](https://github.com/Maximooch/penguin/pull/210), [#219](https://github.com/Maximooch/penguin/pull/219), [#224](https://github.com/Maximooch/penguin/pull/224), [#229](https://github.com/Maximooch/penguin/pull/229), [#233](https://github.com/Maximooch/penguin/pull/233), [#248](https://github.com/Maximooch/penguin/pull/248), [#249](https://github.com/Maximooch/penguin/pull/249), [#250](https://github.com/Maximooch/penguin/pull/250), [#252](https://github.com/Maximooch/penguin/pull/252), [#254](https://github.com/Maximooch/penguin/pull/254), [#258](https://github.com/Maximooch/penguin/pull/258), [#260](https://github.com/Maximooch/penguin/pull/260), [#321](https://github.com/Maximooch/penguin/pull/321) | Includes conversation turns, task blocks, approval scoping and edit rollback. Remaining contracts and draft Bend rules require review. |
| P1.9 | Provider parity and Responses follow-ups | [#192](https://github.com/Maximooch/penguin/pull/192), [#195](https://github.com/Maximooch/penguin/pull/195), [#201](https://github.com/Maximooch/penguin/pull/201), [#233](https://github.com/Maximooch/penguin/pull/233), [#237](https://github.com/Maximooch/penguin/pull/237), [#242](https://github.com/Maximooch/penguin/pull/242), [#246](https://github.com/Maximooch/penguin/pull/246), [#250](https://github.com/Maximooch/penguin/pull/250), [#290](https://github.com/Maximooch/penguin/pull/290), [#293](https://github.com/Maximooch/penguin/pull/293), [#295](https://github.com/Maximooch/penguin/pull/295), [#300](https://github.com/Maximooch/penguin/pull/300), [#301](https://github.com/Maximooch/penguin/pull/301), [#302](https://github.com/Maximooch/penguin/pull/302), [#303](https://github.com/Maximooch/penguin/pull/303) | Provider parity, pre-dispatch fallback and usage receipts use deterministic transports. Active Link authorization and live provider probes remain separate. |
| P1.10 | ACP and editor acceptance | [#268](https://github.com/Maximooch/penguin/pull/268) | Real SDK stdio fixtures cover setup cancellation, owned terminals, file operations and capability checks. Live editor acceptance remains separate. |
| P1.11 | Hosted contributions and webhook commands | [#253](https://github.com/Maximooch/penguin/pull/253), [#257](https://github.com/Maximooch/penguin/pull/257), [#262](https://github.com/Maximooch/penguin/pull/262) | Draft and repair intents, signed command queue, container workers and broker checks tested with synthetic events and local Git. Link supplies the external authority. Live GitHub and Docker engine checks remain. |
| P1.12 | Tool roots, search, analysis and edit metadata | [#260](https://github.com/Maximooch/penguin/pull/260), [#263](https://github.com/Maximooch/penguin/pull/263), [#266](https://github.com/Maximooch/penguin/pull/266), [#272](https://github.com/Maximooch/penguin/pull/272), [#277](https://github.com/Maximooch/penguin/pull/277), [#299](https://github.com/Maximooch/penguin/pull/299), [#315](https://github.com/Maximooch/penguin/pull/315), [#319](https://github.com/Maximooch/penguin/pull/319) | Protect file reads, check child shell scope and supervise local notebook workers. Structured file rules cannot confine arbitrary code. Check actual Linux and macOS backends and use separate browser profiles. |
| P1.13 | Immutable prompts, context and memory | [#264](https://github.com/Maximooch/penguin/pull/264), [#269](https://github.com/Maximooch/penguin/pull/269), [#270](https://github.com/Maximooch/penguin/pull/270), [#273](https://github.com/Maximooch/penguin/pull/273), [#282](https://github.com/Maximooch/penguin/pull/282), [#286](https://github.com/Maximooch/penguin/pull/286), [#314](https://github.com/Maximooch/penguin/pull/314), [#318](https://github.com/Maximooch/penguin/pull/318), [#322](https://github.com/Maximooch/penguin/pull/322), [#323](https://github.com/Maximooch/penguin/pull/323) | Opt-in summaries, neutral prompt settings, workspace scope and golden render tests. Review paid summaries separately from ordinary category trimming. |
| P1.14 | Runtime configuration and documentation | [#261](https://github.com/Maximooch/penguin/pull/261), [#262](https://github.com/Maximooch/penguin/pull/262), [#271](https://github.com/Maximooch/penguin/pull/271), [#274](https://github.com/Maximooch/penguin/pull/274), [#278](https://github.com/Maximooch/penguin/pull/278), [#283](https://github.com/Maximooch/penguin/pull/283), [#284](https://github.com/Maximooch/penguin/pull/284), [#295](https://github.com/Maximooch/penguin/pull/295), [#298](https://github.com/Maximooch/penguin/pull/298), [#304](https://github.com/Maximooch/penguin/pull/304), [#306](https://github.com/Maximooch/penguin/pull/306), [#307](https://github.com/Maximooch/penguin/pull/307), [#310](https://github.com/Maximooch/penguin/pull/310), [#318](https://github.com/Maximooch/penguin/pull/318) | Keep the runtime 400,000-token diagnostics default. HTTP reference, model catalog, environment trust and compatibility documentation included. Older guides still need review. |
| P1.15 | Package hygiene and decomposition | [#185](https://github.com/Maximooch/penguin/pull/185), [#246](https://github.com/Maximooch/penguin/pull/246), [#260](https://github.com/Maximooch/penguin/pull/260), [#261](https://github.com/Maximooch/penguin/pull/261), [#271](https://github.com/Maximooch/penguin/pull/271), [#274](https://github.com/Maximooch/penguin/pull/274), [#283](https://github.com/Maximooch/penguin/pull/283), [#291](https://github.com/Maximooch/penguin/pull/291), [#293](https://github.com/Maximooch/penguin/pull/293), [#295](https://github.com/Maximooch/penguin/pull/295), [#296](https://github.com/Maximooch/penguin/pull/296), [#301](https://github.com/Maximooch/penguin/pull/301), [#302](https://github.com/Maximooch/penguin/pull/302), [#310](https://github.com/Maximooch/penguin/pull/310), [#311](https://github.com/Maximooch/penguin/pull/311), [#312](https://github.com/Maximooch/penguin/pull/312), [#315](https://github.com/Maximooch/penguin/pull/315), [#316](https://github.com/Maximooch/penguin/pull/316), [#317](https://github.com/Maximooch/penguin/pull/317), [#318](https://github.com/Maximooch/penguin/pull/318) | Core imports, provider and web extractions, installed artifacts and public helper compatibility. Keep PenguinState and the deprecated CognitionSystem entry point. CLI and tool extractions continue. |

## P2 Product and quality

| ID | Workstream | Drafts | Review notes |
| --- | --- | --- | --- |
| P2.1 | Local model discovery | [#256](https://github.com/Maximooch/penguin/pull/256) | Discover configured local endpoints, including Ollama, without cloud credentials. Model capability claims require a trusted provider. |
| P2.2 | MCP follow-ups and server parity | [#198](https://github.com/Maximooch/penguin/pull/198), [#281](https://github.com/Maximooch/penguin/pull/281), [#287](https://github.com/Maximooch/penguin/pull/287), [#289](https://github.com/Maximooch/penguin/pull/289), [#294](https://github.com/Maximooch/penguin/pull/294), [#297](https://github.com/Maximooch/penguin/pull/297), [#307](https://github.com/Maximooch/penguin/pull/307), [#308](https://github.com/Maximooch/penguin/pull/308) | Local read-only HTTP surface, credential isolation, opt-in desktop authentication, explicit task edits and operator-approved restores. Verify deployments and real OAuth issuers separately. |
| P2.3 | Testing pyramid and provider fixtures | [#192](https://github.com/Maximooch/penguin/pull/192), [#207](https://github.com/Maximooch/penguin/pull/207), [#214](https://github.com/Maximooch/penguin/pull/214), [#283](https://github.com/Maximooch/penguin/pull/283), [#293](https://github.com/Maximooch/penguin/pull/293), [#296](https://github.com/Maximooch/penguin/pull/296), [#308](https://github.com/Maximooch/penguin/pull/308), [#310](https://github.com/Maximooch/penguin/pull/310), [#316](https://github.com/Maximooch/penguin/pull/316), [#318](https://github.com/Maximooch/penguin/pull/318) | The combined Windows backend through #316 passed 7,211 tests. The catalog and compatibility checks run offline. Earlier branches require profile isolation. |
| P2.4 | Prompt phases and modularization | [#270](https://github.com/Maximooch/penguin/pull/270), [#273](https://github.com/Maximooch/penguin/pull/273), [#282](https://github.com/Maximooch/penguin/pull/282), [#286](https://github.com/Maximooch/penguin/pull/286) | Session-scoped controls, request-specific context, golden prompts, offline scenario matrix and manual scoring guide. No claims about live model quality. |
| P2.5 | Skills packaging, trust and catalog | [#181](https://github.com/Maximooch/penguin/pull/181), [#313](https://github.com/Maximooch/penguin/pull/313), [#317](https://github.com/Maximooch/penguin/pull/317), [#320](https://github.com/Maximooch/penguin/pull/320), [#322](https://github.com/Maximooch/penguin/pull/322) | Explicit skill trust, package inspection, three text-only starter skills, session-bound activation and explicit reactivation after omission. TUI work remains held. |
| P2.6 | Browser status and packaging | [#182](https://github.com/Maximooch/penguin/pull/182), [#272](https://github.com/Maximooch/penguin/pull/272), [#277](https://github.com/Maximooch/penguin/pull/277) | Installed harness, scoped sessions, activity and bounded navigation. Chrome profile isolation remains an operator responsibility. |
| P2.7 | Channel adapters and Telegram | [#312](https://github.com/Maximooch/penguin/pull/312) | Channel-neutral service validates an existing binding and disables tools by default. Platform adapters and durable delivery remain follow-ups. |
| P2.8 | Scheduler and workspace convention | [#255](https://github.com/Maximooch/penguin/pull/255), [#259](https://github.com/Maximooch/penguin/pull/259) | Local workspace notes, finite UTC schedules and heartbeat limits. Explicit model and execution bounds apply. |
| P2.9 | Dynamic workflows | [#265](https://github.com/Maximooch/penguin/pull/265) | Opt-in read-only DAG audits include required human approval, evidence bounds and quorum. Live models and external approval UIs remain separate. |
| P2.10 | Observability console and dashboard | [#292](https://github.com/Maximooch/penguin/pull/292) | Dashboard timers release on disconnection and unmount. Unobserved values are no longer populated with fake activity. |
| P2.11 | Elastic trace labels and offline evaluation | — | Verify dataset scope and privacy. |
| P2.12 | Python API surface and recommended models | [#261](https://github.com/Maximooch/penguin/pull/261), [#278](https://github.com/Maximooch/penguin/pull/278), [#284](https://github.com/Maximooch/penguin/pull/284), [#291](https://github.com/Maximooch/penguin/pull/291), [#296](https://github.com/Maximooch/penguin/pull/296), [#318](https://github.com/Maximooch/penguin/pull/318) | Model catalog, Python clients, lazy imports, installed wheel entry points, cleanup and HTTP reference. Verify model access separately. |
| P2.13 | Validation and artifact evidence | [#210](https://github.com/Maximooch/penguin/pull/210), [#240](https://github.com/Maximooch/penguin/pull/240), [#267](https://github.com/Maximooch/penguin/pull/267) | Bind criterion evidence to the run and producing claim. Recheck artifact bytes and require review of unmapped evidence. |
| P2.14 | File search and startup measurements | [#196](https://github.com/Maximooch/penguin/pull/196), [#266](https://github.com/Maximooch/penguin/pull/266), [#270](https://github.com/Maximooch/penguin/pull/270) | Measured bounded source search. Broader indexing benchmarks remain separate from startup. |
| P2.15 | Archive search and curated notes | [#200](https://github.com/Maximooch/penguin/pull/200), [#264](https://github.com/Maximooch/penguin/pull/264), [#314](https://github.com/Maximooch/penguin/pull/314), [#315](https://github.com/Maximooch/penguin/pull/315), [#319](https://github.com/Maximooch/penguin/pull/319), [#323](https://github.com/Maximooch/penguin/pull/323) | Optional archive index, bounded workspace notes, exact approved content IDs and session-specific recall. Protected commands still require platform support. |
| P2.16 | Journal completion | — | Check existing implementation before extension. |
| P2.17 | Tool expansion and terminal support | [#202](https://github.com/Maximooch/penguin/pull/202), [#293](https://github.com/Maximooch/penguin/pull/293), [#315](https://github.com/Maximooch/penguin/pull/315), [#319](https://github.com/Maximooch/penguin/pull/319) | Supervised notebooks, deadlines and process ownership. Validate the protected Linux launch separately from the Windows denial path. |
| P2.18 | TUI checkpoints, packaging and polish | — | Held by request. |
| P2.19 | Web security, readiness and Link integration | [#191](https://github.com/Maximooch/penguin/pull/191), [#197](https://github.com/Maximooch/penguin/pull/197), [#199](https://github.com/Maximooch/penguin/pull/199), [#235](https://github.com/Maximooch/penguin/pull/235), [#258](https://github.com/Maximooch/penguin/pull/258), [#288](https://github.com/Maximooch/penguin/pull/288), [#290](https://github.com/Maximooch/penguin/pull/290), [#292](https://github.com/Maximooch/penguin/pull/292), [#298](https://github.com/Maximooch/penguin/pull/298), [#304](https://github.com/Maximooch/penguin/pull/304), [#305](https://github.com/Maximooch/penguin/pull/305), [#306](https://github.com/Maximooch/penguin/pull/306), [#309](https://github.com/Maximooch/penguin/pull/309), [#310](https://github.com/Maximooch/penguin/pull/310), [#311](https://github.com/Maximooch/penguin/pull/311), [#312](https://github.com/Maximooch/penguin/pull/312), [#317](https://github.com/Maximooch/penguin/pull/317), [#321](https://github.com/Maximooch/penguin/pull/321) | Single-use socket tickets, scoped audit and questions, optional Redis and keyring integrations. Trusted proxy configuration is explicit. Default failed-authentication limit is 60 per peer per minute. Check deployment and Link integration separately. |
| P2.20 | CLI, projects, RunMode and synthetic testing | [#179](https://github.com/Maximooch/penguin/pull/179), [#268](https://github.com/Maximooch/penguin/pull/268), [#270](https://github.com/Maximooch/penguin/pull/270), [#274](https://github.com/Maximooch/penguin/pull/274), [#275](https://github.com/Maximooch/penguin/pull/275), [#276](https://github.com/Maximooch/penguin/pull/276), [#279](https://github.com/Maximooch/penguin/pull/279), [#280](https://github.com/Maximooch/penguin/pull/280), [#283](https://github.com/Maximooch/penguin/pull/283), [#285](https://github.com/Maximooch/penguin/pull/285), [#290](https://github.com/Maximooch/penguin/pull/290), [#293](https://github.com/Maximooch/penguin/pull/293), [#295](https://github.com/Maximooch/penguin/pull/295), [#301](https://github.com/Maximooch/penguin/pull/301), [#302](https://github.com/Maximooch/penguin/pull/302), [#318](https://github.com/Maximooch/penguin/pull/318) | Project launch and budgets, blueprint dependencies, headless output, Modal and provider compatibility. Synthetic UI and live acceptance are separate. |

## P3 Longer term

| ID | Workstream | Drafts | Review notes |
| --- | --- | --- | --- |
| P3.1 | Link graph and workspace coherence | — | Separate Penguin hooks from Link-owned storage and UI. |
| P3.2 | Optical context, ablation and memory backends | — | Keep experimental behavior opt-in. |
| P3.3 | Formal models, mutation tests and fuzzing | — | Distinguish executable results from draft specifications. |
| P3.4 | OAK, oracle and episode model | — | Check product and persistence contracts. |
| P3.5 | Debugger, Git wrappers and media tools | — | Review each tool's permissions before enabling it. |
| P3.6 | Skills evaluation and later prompt phases | — | Use reproducible fixtures. |
| P3.7 | Disposable cross-platform test systems | — | Requires approved infrastructure for live provisioning. |
| P3.8 | Longer-term performance and scaling | — | Measure before introducing new runtime services. |
| P3.9 | Housekeeping | — | Preserve user files and unrelated local work. |

## External Link prerequisites

Link owns storage and authorization of exported session trees, detection of a
changed runtime instance, handling of interrupted receipts, and supplying the
session ID on permission replies. Coordinate that rollout before requiring the
session ID from every legacy caller. Link product and project-management
backlogs remain in their own repository.

## Stack directory

| Draft | Branch under `backlog/` | Base |
| --- | --- | --- |
| [#179](https://github.com/Maximooch/penguin/pull/179) | `critical-reliability` | `main` |
| [#180](https://github.com/Maximooch/penguin/pull/180) | `provider-config` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#181](https://github.com/Maximooch/penguin/pull/181) | `skill-containment` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#182](https://github.com/Maximooch/penguin/pull/182) | `browser-results` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#183](https://github.com/Maximooch/penguin/pull/183) | `project-trust` | [#181](https://github.com/Maximooch/penguin/pull/181) |
| [#184](https://github.com/Maximooch/penguin/pull/184) | `tui-safety` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#185](https://github.com/Maximooch/penguin/pull/185) | `session-storage` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#186](https://github.com/Maximooch/penguin/pull/186) | `provider-state` | [#180](https://github.com/Maximooch/penguin/pull/180) |
| [#187](https://github.com/Maximooch/penguin/pull/187) | `approval-scope` | [#183](https://github.com/Maximooch/penguin/pull/183) |
| [#188](https://github.com/Maximooch/penguin/pull/188) | `durable-receipts` | [#185](https://github.com/Maximooch/penguin/pull/185) |
| [#189](https://github.com/Maximooch/penguin/pull/189) | `incident-privacy` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#190](https://github.com/Maximooch/penguin/pull/190) | `tool-grants` | [#187](https://github.com/Maximooch/penguin/pull/187) |
| [#191](https://github.com/Maximooch/penguin/pull/191) | `session-admission` | [#188](https://github.com/Maximooch/penguin/pull/188) |
| [#192](https://github.com/Maximooch/penguin/pull/192) | `openrouter-wire` | [#186](https://github.com/Maximooch/penguin/pull/186) |
| [#193](https://github.com/Maximooch/penguin/pull/193) | `ledger-privacy` | [#189](https://github.com/Maximooch/penguin/pull/189) |
| [#194](https://github.com/Maximooch/penguin/pull/194) | `agent-denials` | [#190](https://github.com/Maximooch/penguin/pull/190) |
| [#195](https://github.com/Maximooch/penguin/pull/195) | `provider-attempts` | [#192](https://github.com/Maximooch/penguin/pull/192) |
| [#196](https://github.com/Maximooch/penguin/pull/196) | `lazy-indexing` | [#194](https://github.com/Maximooch/penguin/pull/194) |
| [#197](https://github.com/Maximooch/penguin/pull/197) | `session-transfer` | [#191](https://github.com/Maximooch/penguin/pull/191) |
| [#198](https://github.com/Maximooch/penguin/pull/198) | `mcp-recovery` | [#194](https://github.com/Maximooch/penguin/pull/194) |
| [#199](https://github.com/Maximooch/penguin/pull/199) | `web-startup` | [#185](https://github.com/Maximooch/penguin/pull/185) |
| [#200](https://github.com/Maximooch/penguin/pull/200) | `windows-archive` | [#197](https://github.com/Maximooch/penguin/pull/197) |
| [#201](https://github.com/Maximooch/penguin/pull/201) | `provider-retries` | [#195](https://github.com/Maximooch/penguin/pull/195) |
| [#202](https://github.com/Maximooch/penguin/pull/202) | `windows-processes` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#203](https://github.com/Maximooch/penguin/pull/203) | `request-trees` | [#194](https://github.com/Maximooch/penguin/pull/194) |
| [#204](https://github.com/Maximooch/penguin/pull/204) | `provider-events` | [#201](https://github.com/Maximooch/penguin/pull/201) |
| [#205](https://github.com/Maximooch/penguin/pull/205) | `local-daemon` | [#199](https://github.com/Maximooch/penguin/pull/199) |
| [#206](https://github.com/Maximooch/penguin/pull/206) | `task-claims` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#207](https://github.com/Maximooch/penguin/pull/207) | `provider-faults` | [#204](https://github.com/Maximooch/penguin/pull/204) |
| [#208](https://github.com/Maximooch/penguin/pull/208) | `subagent-admission` | [#203](https://github.com/Maximooch/penguin/pull/203) |
| [#209](https://github.com/Maximooch/penguin/pull/209) | `context-policy` | [#207](https://github.com/Maximooch/penguin/pull/207) |
| [#210](https://github.com/Maximooch/penguin/pull/210) | `workflow-gates` | [#206](https://github.com/Maximooch/penguin/pull/206) |
| [#211](https://github.com/Maximooch/penguin/pull/211) | `context-prefix` | [#209](https://github.com/Maximooch/penguin/pull/209) |
| [#212](https://github.com/Maximooch/penguin/pull/212) | `child-history` | [#208](https://github.com/Maximooch/penguin/pull/208) |
| [#213](https://github.com/Maximooch/penguin/pull/213) | `temporal-gates` | [#210](https://github.com/Maximooch/penguin/pull/210) |
| [#214](https://github.com/Maximooch/penguin/pull/214) | `profile-isolation` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#215](https://github.com/Maximooch/penguin/pull/215) | `timed-goals` | [#205](https://github.com/Maximooch/penguin/pull/205) |
| [#216](https://github.com/Maximooch/penguin/pull/216) | `context-packets` | [#211](https://github.com/Maximooch/penguin/pull/211) |
| [#217](https://github.com/Maximooch/penguin/pull/217) | `owned-references` | [#216](https://github.com/Maximooch/penguin/pull/216) |
| [#218](https://github.com/Maximooch/penguin/pull/218) | `child-controls` | [#212](https://github.com/Maximooch/penguin/pull/212) |
| [#219](https://github.com/Maximooch/penguin/pull/219) | `ledger-order` | [#193](https://github.com/Maximooch/penguin/pull/193) |
| [#220](https://github.com/Maximooch/penguin/pull/220) | `tool-output-budget` | [#217](https://github.com/Maximooch/penguin/pull/217) |
| [#221](https://github.com/Maximooch/penguin/pull/221) | `isolated-environments` | [#218](https://github.com/Maximooch/penguin/pull/218) |
| [#222](https://github.com/Maximooch/penguin/pull/222) | `child-recovery` | [#221](https://github.com/Maximooch/penguin/pull/221) |
| [#223](https://github.com/Maximooch/penguin/pull/223) | `agent-cli` | [#222](https://github.com/Maximooch/penguin/pull/222) |
| [#224](https://github.com/Maximooch/penguin/pull/224) | `stream-scope` | [#220](https://github.com/Maximooch/penguin/pull/220) |
| [#225](https://github.com/Maximooch/penguin/pull/225) | `windows-contracts` | [#214](https://github.com/Maximooch/penguin/pull/214) |
| [#226](https://github.com/Maximooch/penguin/pull/226) | `review-guide` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#227](https://github.com/Maximooch/penguin/pull/227) | `child-environments` | [#223](https://github.com/Maximooch/penguin/pull/223) |
| [#228](https://github.com/Maximooch/penguin/pull/228) | `child-summaries` | [#227](https://github.com/Maximooch/penguin/pull/227) |
| [#229](https://github.com/Maximooch/penguin/pull/229) | `owned-streams` | [#224](https://github.com/Maximooch/penguin/pull/224) |
| [#230](https://github.com/Maximooch/penguin/pull/230) | `run-history` | [#210](https://github.com/Maximooch/penguin/pull/210) |
| [#231](https://github.com/Maximooch/penguin/pull/231) | `child-projection` | [#228](https://github.com/Maximooch/penguin/pull/228) |
| [#232](https://github.com/Maximooch/penguin/pull/232) | `child-failures` | [#231](https://github.com/Maximooch/penguin/pull/231) |
| [#233](https://github.com/Maximooch/penguin/pull/233) | `provider-replay` | [#224](https://github.com/Maximooch/penguin/pull/224) |
| [#234](https://github.com/Maximooch/penguin/pull/234) | `run-execution` | [#230](https://github.com/Maximooch/penguin/pull/230) |
| [#235](https://github.com/Maximooch/penguin/pull/235) | `child-events` | [#231](https://github.com/Maximooch/penguin/pull/231) |
| [#236](https://github.com/Maximooch/penguin/pull/236) | `tool-delivery` | [#232](https://github.com/Maximooch/penguin/pull/232) |
| [#237](https://github.com/Maximooch/penguin/pull/237) | `anthropic-timeouts` | [#233](https://github.com/Maximooch/penguin/pull/233) |
| [#238](https://github.com/Maximooch/penguin/pull/238) | `child-diagnostics` | [#235](https://github.com/Maximooch/penguin/pull/235) |
| [#239](https://github.com/Maximooch/penguin/pull/239) | `ordered-delivery` | [#236](https://github.com/Maximooch/penguin/pull/236) |
| [#240](https://github.com/Maximooch/penguin/pull/240) | `run-evidence` | [#234](https://github.com/Maximooch/penguin/pull/234) |
| [#242](https://github.com/Maximooch/penguin/pull/242) | `responses-options` | [#237](https://github.com/Maximooch/penguin/pull/237) |
| [#243](https://github.com/Maximooch/penguin/pull/243) | `inspection-progress` | [#239](https://github.com/Maximooch/penguin/pull/239) |
| [#244](https://github.com/Maximooch/penguin/pull/244) | `automation-guards` | [#240](https://github.com/Maximooch/penguin/pull/240) |
| [#245](https://github.com/Maximooch/penguin/pull/245) | `child-mail` | [#238](https://github.com/Maximooch/penguin/pull/238) |
| [#246](https://github.com/Maximooch/penguin/pull/246) | `provider-boundary` | [#243](https://github.com/Maximooch/penguin/pull/243) |
| [#247](https://github.com/Maximooch/penguin/pull/247) | `provider-capacity` | [#246](https://github.com/Maximooch/penguin/pull/246) |
| [#248](https://github.com/Maximooch/penguin/pull/248) | `runtime-listeners` | [#179](https://github.com/Maximooch/penguin/pull/179) |
| [#249](https://github.com/Maximooch/penguin/pull/249) | `ituv-artifacts` | [#244](https://github.com/Maximooch/penguin/pull/244) |
| [#250](https://github.com/Maximooch/penguin/pull/250) | `background-resume` | [#247](https://github.com/Maximooch/penguin/pull/247) |
| [#251](https://github.com/Maximooch/penguin/pull/251) | `child-matrix` | [#247](https://github.com/Maximooch/penguin/pull/247) |
| [#252](https://github.com/Maximooch/penguin/pull/252) | `task-clarification` | [#249](https://github.com/Maximooch/penguin/pull/249) |
| [#253](https://github.com/Maximooch/penguin/pull/253) | `draft-publication` | [#249](https://github.com/Maximooch/penguin/pull/249) |
| [#254](https://github.com/Maximooch/penguin/pull/254) | `conversation-turns` | [#251](https://github.com/Maximooch/penguin/pull/251) |
| [#255](https://github.com/Maximooch/penguin/pull/255) | `workspace-notes` | [#252](https://github.com/Maximooch/penguin/pull/252) |
| [#256](https://github.com/Maximooch/penguin/pull/256) | `local-discovery` | [#250](https://github.com/Maximooch/penguin/pull/250) |
| [#257](https://github.com/Maximooch/penguin/pull/257) | `container-workers` | [#253](https://github.com/Maximooch/penguin/pull/253) |
| [#258](https://github.com/Maximooch/penguin/pull/258) | `approval-owner` | [#254](https://github.com/Maximooch/penguin/pull/254) |
| [#259](https://github.com/Maximooch/penguin/pull/259) | `daemon-schedules` | [#255](https://github.com/Maximooch/penguin/pull/255) |
| [#260](https://github.com/Maximooch/penguin/pull/260) | `edit-checkpoints` | [#250](https://github.com/Maximooch/penguin/pull/250) |
| [#261](https://github.com/Maximooch/penguin/pull/261) | `python-api` | [#229](https://github.com/Maximooch/penguin/pull/229) |
| [#262](https://github.com/Maximooch/penguin/pull/262) | `github-commands` | [#257](https://github.com/Maximooch/penguin/pull/257) |
| [#263](https://github.com/Maximooch/penguin/pull/263) | `trusted-roots` | [#260](https://github.com/Maximooch/penguin/pull/260) |
| [#264](https://github.com/Maximooch/penguin/pull/264) | `workspace-search` | [#263](https://github.com/Maximooch/penguin/pull/263) |
| [#265](https://github.com/Maximooch/penguin/pull/265) | `dynamic-audits` | [#258](https://github.com/Maximooch/penguin/pull/258) |
| [#266](https://github.com/Maximooch/penguin/pull/266) | `project-analysis` | [#263](https://github.com/Maximooch/penguin/pull/263) |
| [#267](https://github.com/Maximooch/penguin/pull/267) | `acceptance-evidence` | [#266](https://github.com/Maximooch/penguin/pull/266) |
| [#268](https://github.com/Maximooch/penguin/pull/268) | `acp-contracts` | [#260](https://github.com/Maximooch/penguin/pull/260) |
| [#269](https://github.com/Maximooch/penguin/pull/269) | `context-foundation` | [#264](https://github.com/Maximooch/penguin/pull/264) |
| [#270](https://github.com/Maximooch/penguin/pull/270) | `prompt-context` | [#269](https://github.com/Maximooch/penguin/pull/269) |
| [#271](https://github.com/Maximooch/penguin/pull/271) | `config-guard` | [#264](https://github.com/Maximooch/penguin/pull/264) |
| [#272](https://github.com/Maximooch/penguin/pull/272) | `browser-deadlines` | [#266](https://github.com/Maximooch/penguin/pull/266) |
| [#273](https://github.com/Maximooch/penguin/pull/273) | `explicit-summaries` | [#270](https://github.com/Maximooch/penguin/pull/270) |
| [#274](https://github.com/Maximooch/penguin/pull/274) | `cli-roots` | [#271](https://github.com/Maximooch/penguin/pull/271) |
| [#275](https://github.com/Maximooch/penguin/pull/275) | `project-foundation` | [#269](https://github.com/Maximooch/penguin/pull/269) |
| [#276](https://github.com/Maximooch/penguin/pull/276) | `project-run-controls` | [#275](https://github.com/Maximooch/penguin/pull/275) |
| [#277](https://github.com/Maximooch/penguin/pull/277) | `scoped-tool-sessions` | [#271](https://github.com/Maximooch/penguin/pull/271) |
| [#278](https://github.com/Maximooch/penguin/pull/278) | `catalog-settings` | [#273](https://github.com/Maximooch/penguin/pull/273) |
| [#279](https://github.com/Maximooch/penguin/pull/279) | `project-blueprints` | [#276](https://github.com/Maximooch/penguin/pull/276) |
| [#280](https://github.com/Maximooch/penguin/pull/280) | `terminal-prompts` | [#279](https://github.com/Maximooch/penguin/pull/279) |
| [#281](https://github.com/Maximooch/penguin/pull/281) | `mcp-consent` | [#277](https://github.com/Maximooch/penguin/pull/277) |
| [#282](https://github.com/Maximooch/penguin/pull/282) | `prompt-controls` | [#278](https://github.com/Maximooch/penguin/pull/278) |
| [#283](https://github.com/Maximooch/penguin/pull/283) | `backend-contracts` | [#280](https://github.com/Maximooch/penguin/pull/280) |
| [#284](https://github.com/Maximooch/penguin/pull/284) | `api-reference` | [#283](https://github.com/Maximooch/penguin/pull/283) |
| [#285](https://github.com/Maximooch/penguin/pull/285) | `task-launch` | [#283](https://github.com/Maximooch/penguin/pull/283) |
| [#286](https://github.com/Maximooch/penguin/pull/286) | `prompt-evaluation` | [#283](https://github.com/Maximooch/penguin/pull/283) |
| [#287](https://github.com/Maximooch/penguin/pull/287) | `mcp-events` | [#285](https://github.com/Maximooch/penguin/pull/285) |
| [#288](https://github.com/Maximooch/penguin/pull/288) | `specification-preview` | [#287](https://github.com/Maximooch/penguin/pull/287) |
| [#289](https://github.com/Maximooch/penguin/pull/289) | `mcp-server-catalogs` | [#288](https://github.com/Maximooch/penguin/pull/288) |
| [#290](https://github.com/Maximooch/penguin/pull/290) | `modal-endpoints` | [#286](https://github.com/Maximooch/penguin/pull/286) |
| [#291](https://github.com/Maximooch/penguin/pull/291) | `import-root` | [#283](https://github.com/Maximooch/penguin/pull/283) |
| [#292](https://github.com/Maximooch/penguin/pull/292) | `web-assets` | [#288](https://github.com/Maximooch/penguin/pull/288) |
| [#293](https://github.com/Maximooch/penguin/pull/293) | `complete-groups` | [#290](https://github.com/Maximooch/penguin/pull/290) |
| [#294](https://github.com/Maximooch/penguin/pull/294) | `mcp-restore` | [#289](https://github.com/Maximooch/penguin/pull/289) |
| [#295](https://github.com/Maximooch/penguin/pull/295) | `provider-compat` | [#293](https://github.com/Maximooch/penguin/pull/293) |
| [#296](https://github.com/Maximooch/penguin/pull/296) | `package-release` | [#292](https://github.com/Maximooch/penguin/pull/292) |
| [#297](https://github.com/Maximooch/penguin/pull/297) | `mcp-http` | [#294](https://github.com/Maximooch/penguin/pull/294) |
| [#298](https://github.com/Maximooch/penguin/pull/298) | `socket-contracts` | [#296](https://github.com/Maximooch/penguin/pull/296) |
| [#299](https://github.com/Maximooch/penguin/pull/299) | `protected-files` | [#297](https://github.com/Maximooch/penguin/pull/297) |
| [#300](https://github.com/Maximooch/penguin/pull/300) | `link-fallback` | [#295](https://github.com/Maximooch/penguin/pull/295) |
| [#301](https://github.com/Maximooch/penguin/pull/301) | `engine-split` | [#300](https://github.com/Maximooch/penguin/pull/300) |
| [#302](https://github.com/Maximooch/penguin/pull/302) | `engine-privacy` | [#301](https://github.com/Maximooch/penguin/pull/301) |
| [#303](https://github.com/Maximooch/penguin/pull/303) | `generation-receipts` | [#302](https://github.com/Maximooch/penguin/pull/302) |
| [#304](https://github.com/Maximooch/penguin/pull/304) | `runtime-trust` | [#298](https://github.com/Maximooch/penguin/pull/298) |
| [#305](https://github.com/Maximooch/penguin/pull/305) | `replay-integration` | [#304](https://github.com/Maximooch/penguin/pull/304) |
| [#306](https://github.com/Maximooch/penguin/pull/306) | `desktop-integration` | [#305](https://github.com/Maximooch/penguin/pull/305) |
| [#307](https://github.com/Maximooch/penguin/pull/307) | `oauth-integration` | [#306](https://github.com/Maximooch/penguin/pull/306) |
| [#308](https://github.com/Maximooch/penguin/pull/308) | `mcp-catalog` | [#307](https://github.com/Maximooch/penguin/pull/307) |
| [#309](https://github.com/Maximooch/penguin/pull/309) | `web-quotas` | [#306](https://github.com/Maximooch/penguin/pull/306) |
| [#310](https://github.com/Maximooch/penguin/pull/310) | `service-contracts` | [#309](https://github.com/Maximooch/penguin/pull/309) |
| [#311](https://github.com/Maximooch/penguin/pull/311) | `task-routes` | [#310](https://github.com/Maximooch/penguin/pull/310) |
| [#312](https://github.com/Maximooch/penguin/pull/312) | `chat-service` | [#311](https://github.com/Maximooch/penguin/pull/311) |
| [#313](https://github.com/Maximooch/penguin/pull/313) | `skill-sources` | [#310](https://github.com/Maximooch/penguin/pull/310) |
| [#314](https://github.com/Maximooch/penguin/pull/314) | `archive-index` | [#310](https://github.com/Maximooch/penguin/pull/310) |
| [#315](https://github.com/Maximooch/penguin/pull/315) | `scoped-notebooks` | [#314](https://github.com/Maximooch/penguin/pull/314) |
| [#316](https://github.com/Maximooch/penguin/pull/316) | `tools-combined` | [#315](https://github.com/Maximooch/penguin/pull/315) |
| [#317](https://github.com/Maximooch/penguin/pull/317) | `agent-routes` | [#312](https://github.com/Maximooch/penguin/pull/312) |
| [#318](https://github.com/Maximooch/penguin/pull/318) | `public-compat` | [#316](https://github.com/Maximooch/penguin/pull/316) |
| [#319](https://github.com/Maximooch/penguin/pull/319) | `protected-processes` | [#315](https://github.com/Maximooch/penguin/pull/315) |
| [#320](https://github.com/Maximooch/penguin/pull/320) | `skill-install` | [#313](https://github.com/Maximooch/penguin/pull/313) |
| [#321](https://github.com/Maximooch/penguin/pull/321) | `interactive-privacy` | [#317](https://github.com/Maximooch/penguin/pull/317) |
| [#322](https://github.com/Maximooch/penguin/pull/322) | `skill-context` | [#320](https://github.com/Maximooch/penguin/pull/320) |
| [#323](https://github.com/Maximooch/penguin/pull/323) | `curated-recall` | [#319](https://github.com/Maximooch/penguin/pull/319) |
