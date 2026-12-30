# What changes in Penguin

These 144 drafts through #323 are proposals for review. The descriptions
below explain how Penguin would behave after the relevant changes land.
A draft that depends on earlier work needs those changes too. Open the
[review order and dependencies](./backlog-review.md) for the branch map.

## What you would notice first

- **Resume the right conversation.** A missing chat ID gives you an error.
  If a server died after accepting your message, the next server can mark it
  interrupted once it confirms the original process exited.
- **Approve a specific operation.** A permission for one file, agent or
  conversation no longer gives a different one the same access.
- **Recover work without blindly repeating it.** If a child finished a task
  but the parent lost its connection, the result is still available.
  A tool with an uncertain outcome may need your review before it can run again.
- **Keep long chats usable.** Large tool results share an allowance.
  A preview can point back to the full result, and ordinary trimming keeps
  tool requests together with their answers.
- **See why a project is waiting.** A task can show that it needs an answer,
  a test result or human review. Replying to a question resumes the same run.

## What needs a decision or setup

- **Compatibility.** Register custom agents and give custom tools a policy.
  Trust project-supplied tool servers from user settings. You may need to
  sign in to a browser again. An explicit configuration path pointing to
  the removed repository template needs to point to your own file.
- **Optional features.** Summaries, recall of specific notes, local indexing,
  schedules, protected command execution and operating-system key storage
  each require setup. A summary can make a separate billable model request.
- **External services.** Link still needs to manage transfers, surface
  interrupted messages and supply the necessary identity and authorization.
  Docker, Temporal, Redis and GitHub integrations need their own deployments.
  Test doubles do not establish live service availability.
- **Unchanged.** The diagnostics default remains 400,000 tokens. The two
  TUI development tracks are on hold after the critical safety change.

## Find a change

- [Starting Penguin and running it locally](#starting-penguin-and-running-it-locally)
- [Saving, resuming and recovering conversations](#saving-resuming-and-recovering-conversations)
- [Permissions, private data and login](#permissions-private-data-and-login)
- [Model replies, retries and cost accounting](#model-replies-retries-and-cost-accounting)
- [Long conversations, search and memory](#long-conversations-search-and-memory)
- [Delegating work to other agents](#delegating-work-to-other-agents)
- [Projects, review and automation](#projects-review-and-automation)
- [File edits, browsers, terminals and editors](#file-edits-browsers-terminals-and-editors)
- [Skills and external tool servers](#skills-and-external-tool-servers)
- [Web, Python and release packaging](#web-python-and-release-packaging)
- [Review and integration only](#review-and-integration-only)

## Starting Penguin and running it locally

A script can start Penguin on a chosen port, wait until it’s ready, and receive a stream of usable results.

| Draft | Practical effect |
| --- | --- |
| [#179](https://github.com/Maximooch/penguin/pull/179) | The web launcher honors `--host` and `--port`. Windows can collect the tests that previously assumed a Unix administrator check, and the dependency lock matches CI. |
| [#184](https://github.com/Maximooch/penguin/pull/184) | The bundled terminal stops offering unrelated upstream updates and keeps saved transcripts inside the intended folder. This is the only TUI change in these stacks. |
| [#196](https://github.com/Maximooch/penguin/pull/196) | Opening a workspace no longer starts a full file scan right away. If indexing is interrupted, the next search can restart it. |
| [#199](https://github.com/Maximooch/penguin/pull/199) | The web server answers a startup check early and reports when it can actually accept work. Clients can wait instead of sending a request to a half-started instance. |
| [#205](https://github.com/Maximooch/penguin/pull/205) | You can choose to run Penguin as a local background service, then check it, start it or stop it from your account. There is no automatic installation. |
| [#215](https://github.com/Maximooch/penguin/pull/215) | A timed goal keeps its original end time across a restart. Restarting Penguin doesn’t give the goal a new time allowance. |
| [#225](https://github.com/Maximooch/penguin/pull/225) | Windows tests now use paths, commands and launch fixtures that work on Windows. This mostly affects contributors and release checks. |
| [#248](https://github.com/Maximooch/penguin/pull/248) | Closing a terminal session or a login flow releases its listeners. Event handlers can call back into Penguin without waiting on a lock they already hold. |
| [#256](https://github.com/Maximooch/penguin/pull/256) | You can list models from an approved local server, including Ollama, and keep the request on the selected endpoint. This does not require cloud credentials. |
| [#259](https://github.com/Maximooch/penguin/pull/259) | An operator can configure a limited number of scheduled prompts or routine check-ins in UTC. Each schedule has a chosen model, an end condition and no tool access. |
| [#274](https://github.com/Maximooch/penguin/pull/274) | A model selected at startup gets its own capabilities and limits. The project and workspace paths are resolved before tools are constructed. |
| [#280](https://github.com/Maximooch/penguin/pull/280) | Scripts can read a JSON record for each visible reply fragment and a final result or error. A missing resume ID fails clearly and a piped prompt never opens setup. |

## Saving, resuming and recovering conversations

If you reconnect to a specific chat, Penguin should continue that chat or explain why it cannot.

| Draft | Practical effect |
| --- | --- |
| [#185](https://github.com/Maximooch/penguin/pull/185) | Conversation names cannot point outside the session directory. Reopening a large workspace checks changed files instead of rereading every conversation. |
| [#188](https://github.com/Maximooch/penguin/pull/188) | A message accepted just before a crash can be marked interrupted once Penguin confirms the original process is gone. A slow process is left alone. |
| [#191](https://github.com/Maximooch/penguin/pull/191) | Link gets an error for an unknown conversation ID. A typo can no longer silently create an empty replacement conversation. |
| [#197](https://github.com/Maximooch/penguin/pull/197) | A host can export and restore a conversation, including its child sessions, when replacing a runtime. Link still has to authorize transfers and store those exports. |
| [#200](https://github.com/Maximooch/penguin/pull/200) | Windows archive reads stay in the intended folder. Local file links are interpreted consistently, including Windows drive letters. |
| [#219](https://github.com/Maximooch/penguin/pull/219) | A reconnect can resume from a distinct event number even when several workers saved events at once. Independent goals no longer reuse each other’s positions. |
| [#224](https://github.com/Maximooch/penguin/pull/224) | Live text, reasoning updates and the final event go to the same active request. An old stream cannot finish the next request. |
| [#229](https://github.com/Maximooch/penguin/pull/229) | Changing the selected chat while a reply is arriving no longer sends the saved reply to the newly selected chat. |
| [#250](https://github.com/Maximooch/penguin/pull/250) | After a worker stops, Penguin can check a saved background response and the effects of pending tools before deciding whether more work is needed. |
| [#254](https://github.com/Maximooch/penguin/pull/254) | Two turns sent to one conversation run in order. A parent waiting for a child can let that child work without freezing the chat. |
| [#302](https://github.com/Maximooch/penguin/pull/302) | If the conversation copy used for a turn has gone stale, Penguin stops instead of writing to another chat. Unexpected failures return a diagnostic ID. |

## Permissions, private data and login

An approval follows the person, conversation and operation that asked for it. Projects get less control over the machine running Penguin.

| Draft | Practical effect |
| --- | --- |
| [#181](https://github.com/Maximooch/penguin/pull/181) | A skill can only load its manifest and referenced files from inside its approved directory. |
| [#183](https://github.com/Maximooch/penguin/pull/183) | A project needs your user-level permission before starting its own MCP servers. Setting `security.enabled` to false in YAML cannot turn off checks. Bypass requires `PENGUIN_YOLO` at process startup. |
| [#187](https://github.com/Maximooch/penguin/pull/187) | Remembering permission for one file or command in a chat does not automatically approve a different resource or a different chat. |
| [#189](https://github.com/Maximooch/penguin/pull/189) | Raw server captures are replaced with sanitized incident notes. Old commits and existing clones still contain the original data. Rotate any exposed credentials that remain active. |
| [#190](https://github.com/Maximooch/penguin/pull/190) | Allow once is consumed by the intended tool call, including when execution moves to a background thread. |
| [#193](https://github.com/Maximooch/penguin/pull/193) | The runtime event log keeps status information and removes conversation text and tool contents from the stored event fields it manages. Your actual transcript remains separate. |
| [#194](https://github.com/Maximooch/penguin/pull/194) | An unregistered agent or a tool with no applicable permission rule is denied. Custom integrations need explicit policies. |
| [#214](https://github.com/Maximooch/penguin/pull/214) | Windows setup and credential tests use disposable profile locations. This protects real settings during future test runs and cannot restore earlier values. |
| [#258](https://github.com/Maximooch/penguin/pull/258) | A second credential cannot reply to your permission prompt or reuse the resulting approval. Browser users may need to sign in again. People sharing a credential share its identity. |
| [#263](https://github.com/Maximooch/penguin/pull/263) | A project configuration file cannot grant itself a broader directory for reading, writing or executing commands. |
| [#271](https://github.com/Maximooch/penguin/pull/271) | Configuration loading and validation agree on the existing 400,000-token diagnostics default. Projects cannot redirect private stores or diagnostic logs. |
| [#298](https://github.com/Maximooch/penguin/pull/298) | The browser opens a live connection with a short-lived, single-use ticket. The long-lived login credential stays out of the connection URL. |
| [#299](https://github.com/Maximooch/penguin/pull/299) | Structured file tools refuse protected files, even with broad approvals. Shell commands still need separate isolation. |
| [#304](https://github.com/Maximooch/penguin/pull/304) | A project’s environment file cannot supply operator credentials for features such as GitHub commands. This also brings several security changes together. |
| [#306](https://github.com/Maximooch/penguin/pull/306) | You can choose the operating system keyring for local provider credentials. If that option is unavailable, Penguin reports the problem instead of silently switching to plain storage. |
| [#309](https://github.com/Maximooch/penguin/pull/309) | By default a peer gets 60 failed login attempts per minute. Operators can also set usage quotas and explicitly identify trusted proxies. |
| [#319](https://github.com/Maximooch/penguin/pull/319) | Isolated child agents cannot open an unrestricted host shell. Optional archive protection uses a separate read-only project on supported Linux hosts and refuses protected launches where that isolation is unavailable. |
| [#321](https://github.com/Maximooch/penguin/pull/321) | Other credentials cannot read or answer your pending questions, replay your question events or inspect your web permission audit. A local operator retains the aggregate audit view. |

## Model replies, retries and cost accounting

A partial reply, a completed reply and a failed request have different outcomes. Penguin is more careful about sending the same paid request twice.

| Draft | Practical effect |
| --- | --- |
| [#180](https://github.com/Maximooch/penguin/pull/180) | Changing a model setting for one request or client leaves the original configuration and other clients alone. |
| [#186](https://github.com/Maximooch/penguin/pull/186) | Each call gets its own text, usage, reasoning and tool results. Older integrations that read the last result see the value for their own task. |
| [#192](https://github.com/Maximooch/penguin/pull/192) | OpenRouter’s two connection methods interpret streamed text, tools and interruptions consistently. Offline tests cover both. |
| [#195](https://github.com/Maximooch/penguin/pull/195) | Each attempt reports whether it finished, failed, or was cancelled. Error messages no longer masquerade as an assistant reply. |
| [#201](https://github.com/Maximooch/penguin/pull/201) | Retries have one owner and a limit. If the provider may already have received the request, Penguin avoids blindly resending it. |
| [#204](https://github.com/Maximooch/penguin/pull/204) | Retry notices stay separate from the saved answer. A terminal assistant error closes the stream and late text cannot restart it. |
| [#207](https://github.com/Maximooch/penguin/pull/207) | The web API and live chat report the same kind of model failure without sending raw provider diagnostics to the client. |
| [#233](https://github.com/Maximooch/penguin/pull/233) | When a conversation is sent back to a model, each native tool request stays paired with the corresponding response across providers. |
| [#237](https://github.com/Maximooch/penguin/pull/237) | An unresponsive Anthropic connection has a deadline. Cancelling a turn stops the wait. |
| [#242](https://github.com/Maximooch/penguin/pull/242) | OpenAI API-key and subscription requests include only the options supported by the chosen model and route. |
| [#246](https://github.com/Maximooch/penguin/pull/246) | Model calls and the record of tool executions move out of the central reasoning loop. This is an internal change that makes recovery easier to test. |
| [#247](https://github.com/Maximooch/penguin/pull/247) | Parents and children using the same provider account share a concurrency limit, ten by default. Excess requests wait their turn. |
| [#290](https://github.com/Maximooch/penguin/pull/290) | Modal requests use the intended endpoint. A shared endpoint requires a specific model so Penguin does not guess which model to run. |
| [#293](https://github.com/Maximooch/penguin/pull/293) | OpenRouter, Modal and RunInfra share the same response handling. A malformed or incomplete group of tool calls is rejected before the first tool runs. |
| [#295](https://github.com/Maximooch/penguin/pull/295) | Provider diagnostics keep safe metadata and can run offline. Older import paths are retained where supported. |
| [#300](https://github.com/Maximooch/penguin/pull/300) | If a managed request clearly failed before transmission, Link can authorize a single fallback. Delivery requires Link to confirm the outcome. Ordinary API-key users are never silently switched. |
| [#301](https://github.com/Maximooch/penguin/pull/301) | The reasoning loop is separated from the code that prepares requests, manages streams and records outcomes. No new setting or command is required. |
| [#303](https://github.com/Maximooch/penguin/pull/303) | When OpenRouter leaves out usage, Penguin can briefly look up that exact generation. It does not run the prompt again to recover the bill. |

## Long conversations, search and memory

You can keep more useful material in a long chat while controlling what saved information is sent to a model.

| Draft | Practical effect |
| --- | --- |
| [#209](https://github.com/Maximooch/penguin/pull/209) | Penguin checks model limits and a configurable input budget before sending. The balanced setting targets at most 48,000 input tokens and respects a smaller model limit. |
| [#211](https://github.com/Maximooch/penguin/pull/211) | Stable prompt material stays at the front. Older exchanges can be trimmed without leaving a tool reply detached from its request. |
| [#216](https://github.com/Maximooch/penguin/pull/216) | The input allowance includes provider formatting, tool definitions and reasoning overhead. The conversation uses the space that remains. |
| [#217](https://github.com/Maximooch/penguin/pull/217) | A reference to a large tool result or process log works only within its authorized scope. A guessed local path is insufficient. |
| [#220](https://github.com/Maximooch/penguin/pull/220) | Several noisy tools now share one output allowance per turn. The model gets previews and can request the original through an authorized reference. |
| [#255](https://github.com/Maximooch/penguin/pull/255) | A local workspace can supply startup notes only to the sessions and model destinations authorized by its operator. |
| [#264](https://github.com/Maximooch/penguin/pull/264) | Local search checks the workspace, agent and conversation before returning results. Private archives and hidden notes are excluded from ordinary indexing. |
| [#266](https://github.com/Maximooch/penguin/pull/266) | Search and project analysis stay in the authorized source tree, bound the amount of work and flag files that cannot be parsed. |
| [#270](https://github.com/Maximooch/penguin/pull/270) | A turn keeps the prompt settings it started with. Only eligible project instructions and relevant excerpts are included automatically. |
| [#273](https://github.com/Maximooch/penguin/pull/273) | Token estimates run locally. Optional summaries can use a separate, bounded model call and leave the original transcript intact. Ordinary trimming does not summarize. |
| [#282](https://github.com/Maximooch/penguin/pull/282) | Changing a prompt style in one session or agent no longer changes another caller’s preferences. |
| [#286](https://github.com/Maximooch/penguin/pull/286) | Prompt guidance is selected by work mode. Repeatable examples and checks show what is handed to the model without saving private conversation text. |
| [#314](https://github.com/Maximooch/penguin/pull/314) | Archive searches can filter dates and speakers and show messages around a match. An optional local index speeds up lookup, and the original files are checked before returning a result. |
| [#323](https://github.com/Maximooch/penguin/pull/323) | Only the exact notes selected for a session and model can be recalled automatically. Editing a note changes its ID, so the changed version needs approval again. Recall starts off. |

## Delegating work to other agents

A parent can track what each child did, steer it, and stop it without interfering with another conversation.

| Draft | Practical effect |
| --- | --- |
| [#203](https://github.com/Maximooch/penguin/pull/203) | Cancelling one request stops its own descendants. Another request’s agents keep running. |
| [#208](https://github.com/Maximooch/penguin/pull/208) | Repeated delivery of a request to start an agent no longer creates duplicate children. |
| [#212](https://github.com/Maximooch/penguin/pull/212) | A child can start another child without using up the last available worker while it waits. Completed task results survive a restart. |
| [#218](https://github.com/Maximooch/penguin/pull/218) | Stopping or cleaning up an agent releases its resources and leaves unrelated agents and their work alone. |
| [#221](https://github.com/Maximooch/penguin/pull/221) | A task can work in a separate Git checkout. You can inspect the checkout and remove the managed environment through Penguin. |
| [#222](https://github.com/Maximooch/penguin/pull/222) | After confirming that a worker exited, Penguin can reconcile unfinished child work instead of leaving it marked as running forever. |
| [#223](https://github.com/Maximooch/penguin/pull/223) | The terminal can list, watch and control child tasks by ID without having to reopen the original chat. |
| [#227](https://github.com/Maximooch/penguin/pull/227) | An agent stays in its assigned checkout when it runs a tool or resumes after a failure. |
| [#228](https://github.com/Maximooch/penguin/pull/228) | A parent receives a bounded summary of the children belonging to that particular turn. |
| [#231](https://github.com/Maximooch/penguin/pull/231) | Completed child results show up in ordinary web chat replies and streamed replies. |
| [#232](https://github.com/Maximooch/penguin/pull/232) | If the parent’s model fails after a child finishes, the completed child outcome is still available. |
| [#235](https://github.com/Maximooch/penguin/pull/235) | Link can resume a child’s progress events after reconnecting. The event stream carries status information without copying the child’s messages. |
| [#238](https://github.com/Maximooch/penguin/pull/238) | Repeated reports of the same child failure are grouped, and usage records track the attempts that were actually observed. |
| [#245](https://github.com/Maximooch/penguin/pull/245) | A child can leave a durable completion message. Follow-up instructions reach it between model calls, without rewriting an answer already in progress. |
| [#251](https://github.com/Maximooch/penguin/pull/251) | Multiple follow-ups are reserved in order. Offline tests exercise nested work, interrupted replies and delivery to the correct parent. |

## Projects, review and automation

A task has one current owner, a history and evidence for review. Automated work still needs explicit authorization.

| Draft | Practical effect |
| --- | --- |
| [#206](https://github.com/Maximooch/penguin/pull/206) | Two workers racing to start the same task cannot both claim it. An old worker cannot overwrite the newer owner’s result. |
| [#210](https://github.com/Maximooch/penguin/pull/210) | Built-in workflows require evidence of testing and actual use before submitting work for review. A missing check cannot be treated as a pass. |
| [#213](https://github.com/Maximooch/penguin/pull/213) | Workflows using Temporal, an optional external workflow service, apply the project checks and release cancelled work. |
| [#230](https://github.com/Maximooch/penguin/pull/230) | You can inspect a run’s saved history and see when its state changed. |
| [#234](https://github.com/Maximooch/penguin/pull/234) | Each attempt records whether it is still reporting progress, has been cancelled or is finished. A retry gets its own record. |
| [#240](https://github.com/Maximooch/penguin/pull/240) | Review evidence must belong to the specific attempt being reviewed. Yesterday’s successful run cannot satisfy today’s submission. |
| [#244](https://github.com/Maximooch/penguin/pull/244) | An operator can reconcile expired runs and invoke bounded local automation. Estimated cost limits are planning aids and cannot guarantee the final provider bill. |
| [#249](https://github.com/Maximooch/penguin/pull/249) | A task cannot skip directly past required review steps, and files submitted for review stay tied to the execution that produced them. |
| [#252](https://github.com/Maximooch/penguin/pull/252) | When a task needs clarification, you can answer the saved question and resume the same run with its existing history. |
| [#253](https://github.com/Maximooch/penguin/pull/253) | Authorized contribution jobs verify the checkout and branch before opening a GitHub draft. After an interruption they check whether the draft already exists. |
| [#257](https://github.com/Maximooch/penguin/pull/257) | An operator can run a single approved job in a Docker worker with a controlled checkout. A Docker host and suitable image are required. |
| [#262](https://github.com/Maximooch/penguin/pull/262) | A configured host can accept signed GitHub commands, check the requester’s rights again before acting and route requested fixes to the existing draft branch. |
| [#265](https://github.com/Maximooch/penguin/pull/265) | You can approve a read-only review plan with several independent checks. Penguin records the evidence and whether enough reviewers agreed. |
| [#267](https://github.com/Maximooch/penguin/pull/267) | A project can tie each acceptance criterion to a particular test, recipe or file. Changed files need fresh evidence and unmapped criteria stay open for human review. |
| [#276](https://github.com/Maximooch/penguin/pull/276) | The CLI and web API apply the same project, task and phase time limits. A multi-task Markdown import succeeds together or leaves the previous project intact. |
| [#279](https://github.com/Maximooch/penguin/pull/279) | A project blueprint is checked for invalid dependencies and cycles before Penguin saves it. |
| [#285](https://github.com/Maximooch/penguin/pull/285) | A web task starts against the verified project, session and caller. A same-named task in a different project is left alone. |
| [#288](https://github.com/Maximooch/penguin/pull/288) | You can preview a Markdown specification as tasks, dependencies and acceptance criteria without creating the project or running a model. |

## File edits, browsers, terminals and editors

Penguin reports what really happened and is less likely to repeat a tool that already changed something.

| Draft | Practical effect |
| --- | --- |
| [#182](https://github.com/Maximooch/penguin/pull/182) | Browser JavaScript tools return values such as false, zero and an empty string correctly. A missed load event is distinguished from a page that never became ready. |
| [#202](https://github.com/Maximooch/penguin/pull/202) | On Windows, stopping a managed command also cleans up the processes it launched, including children created during startup. |
| [#236](https://github.com/Maximooch/penguin/pull/236) | If Penguin cannot establish whether a tool already ran, it preserves what is known and refuses an unsafe replay. |
| [#239](https://github.com/Maximooch/penguin/pull/239) | If the third step in an ordered batch fails, the first two results stay visible and later steps that depend on success stop. |
| [#243](https://github.com/Maximooch/penguin/pull/243) | Repeated reads of unchanged material are flagged. A bare internal message ID no longer counts as the saved answer. The original incident’s cause remains unconfirmed. |
| [#260](https://github.com/Maximooch/penguin/pull/260) | Before writing or rolling back a file, Penguin checks the expected contents. A conflicting edit is reported instead of silently overwriting someone else’s changes. |
| [#268](https://github.com/Maximooch/penguin/pull/268) | Editors using the Agent Client Protocol can cancel setup. Terminal sessions, file edits and cleanup stay attached to the requesting editor connection. |
| [#272](https://github.com/Maximooch/penguin/pull/272) | Browser startup and navigation have deadlines. Edit tools also retain enough information to distinguish successful changes from failures. |
| [#277](https://github.com/Maximooch/penguin/pull/277) | A browser activity check reports a session’s own work without starting a browser. Separate site accounts still need separate browser profiles. |
| [#315](https://github.com/Maximooch/penguin/pull/315) | Local Python notebook cells run in a separate worker for each session, agent and directory. A hung cell can be stopped without automatically rerunning it. This does not undo earlier changes or sandbox arbitrary code. |

## Skills and external tool servers

MCP is the protocol Penguin uses to connect to external tools. Skills provide instructions and examples. Installing a skill does not give it extra tool permissions.

| Draft | Practical effect |
| --- | --- |
| [#198](https://github.com/Maximooch/penguin/pull/198) | A failed tool server is retried when it is needed again. The wait grows up to a limit, and healthy servers stay available. |
| [#281](https://github.com/Maximooch/penguin/pull/281) | Approval for one MCP server does not automatically carry over to a changed command or server definition. |
| [#287](https://github.com/Maximooch/penguin/pull/287) | Different web credentials use separate MCP clients. A server’s change notification can refresh its tool list on demand. |
| [#289](https://github.com/Maximooch/penguin/pull/289) | Connected clients can receive updates when a list of tools, resources or prompts they requested changes. |
| [#294](https://github.com/Maximooch/penguin/pull/294) | MCP clients can preview task edits. Restoring a transcript requires confirmation through the local connection and supports recovery after a failed restore. |
| [#297](https://github.com/Maximooch/penguin/pull/297) | An optional local HTTP connection exposes five read-only tools with authentication. It does not give a remote client general control of the machine. |
| [#307](https://github.com/Maximooch/penguin/pull/307) | An operator can explicitly sign in to an MCP server from the desktop. The resulting grant is tied to the selected server and issuer. |
| [#308](https://github.com/Maximooch/penguin/pull/308) | Examples for all 40 documented local MCP tools are exercised against a test server. Leaving out an optional argument now keeps its intended default. |
| [#313](https://github.com/Maximooch/penguin/pull/313) | Penguin can discover explicitly approved skill packages by reading their metadata without running their Python code. |
| [#320](https://github.com/Maximooch/penguin/pull/320) | You can preview a skill, inspect its scripts, install it locally and remove it with a backup. A public GitHub import requires a matching file digest and interactive confirmation. |
| [#322](https://github.com/Maximooch/penguin/pull/322) | A skill activates in the intended chat and can tell you if its instructions were left out of a later request. Three text-only starter skills cover Git, testing and documentation. |

## Web, Python and release packaging

These changes affect people embedding Penguin, calling its API, using its web client or installing a release.

| Draft | Practical effect |
| --- | --- |
| [#261](https://github.com/Maximooch/penguin/pull/261) | Python clients can manage their own session, stream responses and start tasks. Closing a client releases the resources it owns. |
| [#278](https://github.com/Maximooch/penguin/pull/278) | The recommended model and team examples are checked against the model catalog. Access to a particular provider still depends on your account. |
| [#284](https://github.com/Maximooch/penguin/pull/284) | The HTTP and live connection reference is generated from the actual app. Examples use the supported authentication routes. |
| [#291](https://github.com/Maximooch/penguin/pull/291) | Python imports use a single package root. The redundant top-level config template is removed. An explicit path pointing there needs to be changed. |
| [#292](https://github.com/Maximooch/penguin/pull/292) | The web client stops reconnecting after you leave a page and displays formatted messages through a restricted renderer. |
| [#296](https://github.com/Maximooch/penguin/pull/296) | Release checks verify that an installation contains the web assets, CLI and required package data while excluding local logs and other development files. |
| [#305](https://github.com/Maximooch/penguin/pull/305) | A deployment running several servers can use Redis to coordinate duplicate GitHub deliveries. This needs an operator-configured Redis service. |
| [#311](https://github.com/Maximooch/penguin/pull/311) | Two web applications in the same process use their own Penguin instance for project and task requests. |
| [#312](https://github.com/Maximooch/penguin/pull/312) | New chat integrations can use one shared service. They must bind an existing conversation and tools start off. This does not by itself connect Telegram. |
| [#317](https://github.com/Maximooch/penguin/pull/317) | Agent, skill and live event handlers are separated from the main route file. Disconnecting releases the associated subscriptions and ongoing status collection. |
| [#318](https://github.com/Maximooch/penguin/pull/318) | `PenguinState` remains available. The deprecated `CognitionSystem` handles completed text safely. Broken experimental workflow code is retired and its example now previews a project offline. |

## Review and integration only

These drafts make the stacks easier to test together. You don’t need to enable anything for them.

| Draft | Practical effect |
| --- | --- |
| [#226](https://github.com/Maximooch/penguin/pull/226) | Lists every workstream, the branches it depends on and what still needs human or external verification. |
| [#269](https://github.com/Maximooch/penguin/pull/269) | Combines the workspace, search and Python client changes so project context can be checked in one place. |
| [#275](https://github.com/Maximooch/penguin/pull/275) | Combines the CLI, scheduling and workflow changes needed for project commands. |
| [#283](https://github.com/Maximooch/penguin/pull/283) | Brings the earlier backend branches together for a full test run and a shared API reference. |
| [#310](https://github.com/Maximooch/penguin/pull/310) | Combines the provider engine, login and web service branches so later web changes use the same backend. |
| [#316](https://github.com/Maximooch/penguin/pull/316) | Combines the chat, skills, archive and notebook changes for a full backend test run. |
