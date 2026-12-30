# Run recovery and verification

Open **Activity → Needs attention** in the local dashboard, or run the following
commands in the workspace that owns the Run. Replace the example IDs with the
IDs from the previous command. Set `PENGUIN_WORKSPACE` or use
`penguin runs --workspace PATH` before the subcommand.

```sh
penguin runs list --needs-attention
penguin runs show RUN_ID
penguin runs actions RUN_ID
```

| Field | What it answers |
| --- | --- |
| Execution | Did the worker finish, fail, stop or wait for input? |
| Acceptance | What did independent checks establish about the current inputs? |
| Review | Is this submission awaiting verification, pending review, approved or returned for changes? |
| Delivery | Did a scheduled result reach its destination adapter? |
| Unresolved actions | How many effects need a decision before related work can proceed? |

These views read existing evidence. Opening the dashboard never runs project
tests. A worker can finish successfully while acceptance is `unverified` and
delivery is `unknown`. A manual approval cannot make a missing check pass.

## Recover an interrupted action

Penguin journals tools executed under a durable Run. This includes project
claims, one-shot project RunMode attempts, tracked goal turns, automations,
scheduled jobs and durable MCP executions. A standalone chat or a script
calling a tool outside a Run has no such journal.

The workspace database records an intent, the exact input digest, a scope
digest and the worker generation. A separate committed dispatch marker
precedes the adapter call. The tool permission boundary records the authorized
resource digest when available. A completed tool response adds a result
digest. An old owner cannot settle the operation after losing its lease.
While the previous Run still owns an unfinished write or an uncheckpointed
receipt, a replacement cannot start the same work. This protection also
applies during the grace period before recovery can confirm a process exit.
The original Run can still resume after a clarification.

| Last observation after recovery | How to proceed |
| --- | --- |
| `not_dispatched` or `rejected` | The worker stopped before dispatch or permission was denied. New work goes through current authorization. |
| `interrupted` read | Read the source again with current permission. Check the new observation time. |
| `acknowledged` | The adapter returned. If the enclosing attempt stopped before a durable checkpoint, inspect the effect before continuing. |
| `unknown` | The effect may already exist. Leave it on hold until independent evidence resolves it. |

For a supported edit, point the comparison at the original authorized project
root. This command reads the current files without changing them.

```sh
penguin runs compare-files RUN_ID OPERATION_ID --root /path/to/project
```

An exact match with every expected after-state records `applied`. A match to
the original bytes could be a user revert. A partial change, an unrelated
edit, an inaccessible target or a changed link also leaves the hold in place.
The comparison covers edits staged by Penguin's edit service and tracked
`create_file` calls. For arbitrary shell or in-process Python code, inspect the
actual files or recipient. A process exit code alone cannot establish which
effects happened. A timed-out command may still be running.

For an external action, inspect the recipient's record using the operation ID,
payload identity and time. Once you have independent evidence, choose **one**
decision. Use a non-secret reference for `--proof`.

```sh
penguin runs resolve RUN_ID OPERATION_ID --outcome applied --proof receipt-1842
```

Only after confirming the action did not occur and cannot still complete, use
the negative decision.

```sh
penguin runs resolve RUN_ID OPERATION_ID --outcome not_applied --proof audit-903
```

Held tasks stay visible in task lists. Both schedulers skip them so other
ready tasks can proceed, even when the held task has the highest priority.

The original observation stays in history. Decisions are final and do not send
anything or restart the Run. Once every hold clears, a later attempt can
proceed through normal task or scheduler controls. A positive resolution
blocks the same tool and input on that task or goal even with a new model
call ID. A new occurrence of a recurring schedule is independent.

The [project recovery sweep](./task_management.md#recovery-after-a-process-exits)
waits for evidence of owner exit. A gateway scheduler recovers its own
reservations under the project lock. A [queued scheduled result](./gateway.md#inspect-a-scheduled-run)
can be delivered without another model turn. A lost send acknowledgement
leaves delivery unknown and requires a recipient check.

### Integrate a keyed recipient

A trusted tool adapter can use `penguin.runtime.connectors.send_with_receipt`
inside the tracked invocation. Implement `KeyedConnector` with current
authorization, a stable recipient/account/principal scope, an authoritative
lookup and a send method that passes through the operation ID as the remote
idempotency key. Return `Receipt` for the exact operation and byte digest.
Declare `Capabilities.retry_seconds` only for the recipient's documented
deduplication window.

```python
decision = await manager.runs.reconcile_connector(
    run_id, operation_id, connector, original_payload, retry=False
)
```

An existing matching receipt confirms the effect. With `retry=True` Penguin
can reserve one replay after an authoritative absence, fresh write permission
and a check against both the original and current retry windows. It uses the
original key and bytes. The reservation survives another crash. Generic
webhooks and shell commands have no such guarantee.

## Verify a result

Declare the task's acceptance criteria first. Before the worker claims it, put
one check per criterion in a JSON array, using the exact criterion text and
order. Save the file **outside** the project and Penguin workspace. Use a
trusted location for the daemon home and any Python validator too.

```json
[
  {
    "kind": "file",
    "criterion": "The sales export contains the Q4 total",
    "path": "reports/sales.csv",
    "reader": "csv",
    "expected": {"quarter": "Q4", "total": "125"}
  }
]
```

```sh
penguin runs approve-checks TASK_ID /trusted/checks.json
```

File paths are relative to the project's workspace path or, for independent
tasks, the Penguin workspace. The CSV reader requires a valid header and
well-formed rows. Every expected field must match in a single row. Use string
values for CSV. The JSON reader checks fields and types in a top-level object.
A missing, empty or malformed artifact cannot pass.

File-only checks run on first submission. A code check requires an explicit
local verification. A claimed worker that has finished and requested review
leaves its submission saved as `awaiting_verification`. It stays off the ready
queue across restarts. Use the same Run ID for verification and submission.

```sh
penguin runs verify RUN_ID
penguin runs show RUN_ID --private
penguin runs submit RUN_ID
```

`verify` returns a nonzero exit code if checks did not pass. `submit` accepts
a saved submission or a completed one-shot task Run. It also enforces the
[task evidence requirements](./task_management.md#review-evidence), including
any declared usage recipe. If the review is already pending, inspect the
evidence and skip submission. After human review, approve the exact Run.

```sh
penguin runs approve RUN_ID --reviewer alex
```

Each observation includes the checker version, validator digest, input digest,
revision where applicable, time and evidence ID. Changed inputs make affected
checks stale. Missing reports, modified validators and reports from a
different Run block approval. Evidence is checked again when recording the
decision. If a submitted result needs edits, return the task for changes
and submit a fresh attempt. A later change does not erase an earlier human
decision.

### Verify a Python regression

Use this option only for trusted local repositories and reviewed validators.
The verifier **executes code with the operator's privileges**. Temporary
directories and a restricted environment do not provide a sandbox. Use a
separate enforced environment for untrusted code.

Replace the example base SHA with the full ID of a real Git commit. Include
every source file needed by the test and CLI. Point `validator` at a separate
pytest file containing a test named `test_offset` plus relevant regression
tests. On Windows use an absolute path such as `C:/trusted/test_offset.py`.

```json
[
  {
    "kind": "code",
    "criterion": "The offset CLI adds one",
    "base_revision": "0123456789abcdef0123456789abcdef01234567",
    "inputs": ["app.py"],
    "validator": "/trusted/test_offset.py",
    "regression": "test_offset",
    "entrypoint": "app.py",
    "arguments": ["10"],
    "expected_stdout": "11"
  }
]
```

Install Git and uv, and make pytest and required dependencies available in
the environment running Penguin. Verification uses uv offline. It copies
the declared inputs from the base commit and the current working files into
separate directories, pins the validator bytes and compares pytest reports.
The named regression must fail at the base and pass on the candidate. Both
runs must collect the same nonempty set of tests. Missing, skipped or
ambiguous cases and new failures prevent verification. Existing failures stay
visible in the counts and private details. Finally, the candidate CLI must
exit successfully and produce the expected output.

The approval covers the declared inputs and checked revision. Undeclared
files and commands run outside the harness are outside that evidence.

## Storage and access

`projects.db` holds the action journal, local resolution references and
pending submissions. The gateway stores queued messages privately until the
send is settled. Plans and reports are content-pinned files under the
workspace's directory in `PENGUIN_DAEMON_HOME` (by default
`~/.penguin/runtime`). Preserve the database and control directory together.
Changing the daemon home or losing a report makes the associated evidence
unavailable.

Keep these stores, the validator and approved plan inaccessible to worker
writes. Local operator commands reject model and tool execution contexts.
A worker with unrestricted shell access under the same OS account can still
access that account's files. Use OS-level separation when the worker is
untrusted. HTTP Run inspection omits command text, raw arguments, delivered
content, criterion text and resolution proof. Local `--private` output may
contain sensitive test details.
