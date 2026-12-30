# GitHub draft contributions

Select the checkout through the execution context or the local project directory.
Use a repository tool with the matching GitHub owner and name. The tool checks
both fetch and push URLs for `origin`, including Git URL rewrites. The process
may start in another directory.

## Prepare a draft

1. Start at the authorized base commit. GitHub supplies the default branch for
   a local run. The hosted broker supplies the base branch and commit.
2. Make and check the intended changes in a dedicated checkout. Pass the complete
   set of repository-relative paths to `create_improvement_pr`,
   `create_feature_pr` or `create_bugfix_pr`. Include deleted paths and both
   sides of a rename. Tool arguments use comma-separated paths. A library caller
   can use a list for names containing commas.
3. Review the returned JSON. A verified result includes the repository,
   contribution ID, branch, base, commit SHA, PR number and URL. A task remains
   pending human review. Its validation state alone says nothing about whether
   a draft exists.

The draft flow prepares a separate index and feature ref. It leaves the original
branch, files and staging area in place. Unrelated changes, partial staging,
conflicts, credential-bearing remotes, symlinks and submodule edits require
manual resolution. Direct commit and branch tools are local-only. They require
a known default branch and refuse writes to that branch, `main` and `master`.
Use the draft tool directly for a new PR.

## Recovery

Penguin saves preparation, commit, push and draft intent in the checkout's Git
metadata directory, under `penguin-contributions`. Keep this directory and the
prepared branch together. Retry the same task or contribution with the original
arguments. The checkout can be clean on retry. Penguin compares the commit,
remote ref, repository and PR head/base before acknowledging success.

If a lookup fails or a remote write loses its acknowledgement, the result can
be `outcome_unknown`. Check the remote branch and existing PRs before requesting
a new contribution. A missing PR after an interrupted create cannot establish
that no create was sent. Retrying reconciliation does not submit a second create.
A changed branch, changed identity or conflicting closed PR requires inspection.
A stopped run can leave a write in flight. Reconciliation is still required.

## Credentials and boundaries

A local workflow can use the configured installation or a GitHub token for
GitHub API requests, plus the operator's normal Git authentication for push.
Keep credentials out of remotes. Hosted runtimes use a host-supplied
`ContributionGrant` and `ExecutionBroker` bound with `bind_contribution` in a
trusted launcher. Model input cannot supply this binding.

The broker is responsible for authenticating the requester and enforcing the
repository ID, workspace, run, agent, session, paths, branch, expiry and allowed
operations at the point of each side effect. Draft creation can only create
new refs and drafts. The broker must reject revoked runs and persist its own
authoritative receipts. A local receipt is recovery data. The consuming Link
service and credential broker require their own deployment and acceptance.

## Review and CI repair

Repair is a separate, optional host operation. A draft grant alone cannot
update a branch. The trusted host implements `FeedbackBroker` and binds a
fresh execution for the same contribution. The feedback ID selects one
authenticated review requesting changes or one failed check. Comment or
workflow text cannot grant access or select a shell command.

1. Check out the exact reviewed commit in an isolated checkout. In the bound
   execution call `load_feedback(event_id)` from
   `penguin.project.contribution_feedback`. Treat the returned summary as
   untrusted data. The host must verify repository, actor, original event,
   current PR state and authorization. Fork PRs are outside this contract.
2. Apply the intended fix, restricted to the granted paths. The host must
   verify the complete set of required checks on the candidate Git tree.
   Its `checks` operation returns stable check IDs tied to that tree. Keep
   commands, logs and access tokens in the host's protected evidence store.
3. Call `publish_repair(event_id)`. The broker's `advance` operation must
   recheck the grant and validated commit, confirm the PR remains open on the
   same base and original head, and update only the owned feature branch
   using a conditional ref update. Persist the operation ID before submitting.
   Concurrent writers must never be overwritten. Never merge or release.
4. Only report success with a `RepairReceipt`. It records the verified PR,
   previous head, replacement revision, tree and check IDs. A timeout or
   delayed PR projection leaves the outcome unknown. Preserve the local Git
   metadata and retry with the same event to read back the result. An
   unresolved attempt needs operator inspection before further work.

The host must deduplicate updates across replacement checkouts. The local
receipt prevents blind retries within one checkout. The webhook worker
does not automatically launch repairs from arbitrary CI or review payloads.

## Verification

The offline tests use temporary repositories and a local bare Git remote.

```sh
uv run pytest -q tests/test_contribution_publication.py tests/test_project_workflow.py tests/test_project_workflow_updated.py
uv run pytest -q tests/test_contribution_feedback.py tests/api/test_github_durable_delivery.py
```

The two live checks create real drafts and leave them for human review. Run them
only in a designated test environment. They require the `live` and `e2e` markers,
`PENGUIN_LIVE_GITHUB=create-test-draft`, `PENGUIN_GITHUB_TEST_REPOSITORY` set
to an owner and `penguin-test-repo`, and a dedicated `PENGUIN_GITHUB_TEST_TOKEN`.
The library probe takes `PENGUIN_GITHUB_TEST_CHECKOUT` and uses a disposable copy.
The API probe takes a loopback `PENGUIN_GITHUB_TEST_SERVER` configured with that
test checkout. Both confirm the actual draft and commit through GitHub.

## Webhook commands

Set the GitHub integration variables in the server process or its secret
manager before launching Penguin. Move `GITHUB_WEBHOOK_SECRET`,
`GITHUB_REPOSITORY`, `GITHUB_TOKEN`, `GITHUB_APP_*` and `PENGUIN_GITHUB_*`
out of automatically discovered project and user `.env` files. Penguin
ignores those assignments and skips any dotenv setting that tries to
expand a protected credential. The same rule applies to the launcher and
the GitHub draft tools. Explicit process settings take precedence.

Configure the managed web application with `GITHUB_WEBHOOK_SECRET` and a
single `GITHUB_REPOSITORY` such as `owner/project`. Pin the numeric
`PENGUIN_GITHUB_REPOSITORY_ID` and `GITHUB_APP_INSTALLATION_ID` where available.
A local worker can use a configured GitHub App installation and protected key
file, or an explicit `GITHUB_TOKEN`. A hosted application must supply its own
trusted `app.state.github_authority`. A separate `app.state.github_fixes`
provider can allocate isolated fix executions. No application private key is
read in a hosted execution. A hosted authority must check the supplied
`cancelled` event after authorization and immediately before submitting a
comment. An HTTP request already in flight may still complete on shutdown.

Use HTTPS and subscribe only to the events required for the integration.
[GitHub's webhook guidance](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks)
describes signature checks, prompt acknowledgement and delivery IDs. Preserve
the original body through the proxy. With Penguin API authentication enabled,
use a trusted relay or allow only the exact webhook path in
`PENGUIN_PUBLIC_ENDPOINTS`. Signature validation always applies.

A new human issue or PR comment must begin with a mention. The worker re-fetches
the original issue and comment, matches the sender's ID, checks the body digest,
then verifies current repository write access through the
[collaborator permission API](https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user).
It checks those identities again before publishing. Bot comments and edited
commands do not start new work.

| Mention | Result |
| --- | --- |
| `@Penguin plan` | Ordered implementation and verification plan |
| `@Penguin summarize` | Decisions, open questions and next steps |
| `@Penguin review` | Review of the current PR head with bounded patch context |
| `@Penguin fix` | Proposed fix, or a verified draft if a trusted fix execution is authorized |
| Other leading `@Penguin` question | Answer grounded in the issue and discussion |

Automatic review requires `PENGUIN_GITHUB_AUTO_REVIEW=true`. Open, reopen,
ready-for-review and synchronization events are deduplicated by repository,
PR and head. The sender must have write access. Review does not run code from
a pull request. The selected model receives bounded issue text, up to twelve
comments and up to thirty patch excerpts. Review privacy and model access before
enabling this integration for private code.

The queue uses `github/deliveries.db` under the user's Penguin configuration
directory. Workers sharing the database claim pending work once. Rows store
object identifiers and content hashes, with no raw payload, model response or
access token. Only non-actionable receipt IDs expire automatically. The process
owner must be confirmed dead to classify a running job as interrupted. A lost
publication acknowledgement remains unknown until a matching provider comment
can be confirmed. On restart the worker checks up to 32 recent unknown replies
and at most 500 comments per issue. Inspect unresolved writes before issuing a
new command.

### Shared replay protection

One local queue can serve several workers. For independent hosts, install
the optional `redis` extra and configure one protected Redis service with
durable persistence, no eviction and a separate scope for each deployment.
For example, set these values through the service manager before startup.

```sh
PENGUIN_WEB_REDIS_URL=rediss://queue.example.org:6379/0
PENGUIN_WEB_REDIS_SCOPE=deployment-east
PENGUIN_WEB_REDIS_USERNAME=penguin
PENGUIN_WEB_REDIS_PASSWORD_FILE=/home/penguin/.config/penguin/private/redis.secret
```

Use the same scope, database, authorization configuration and operator
credentials on each host. Scopes accept 1 to 128 letters, digits, periods,
underscores or hyphens. Keep the password outside the project in a private,
single-link file, at most 4 KiB. On POSIX use mode `0600`. An account name
requires a password file. The URL accepts a host, optional port and optional
numeric database. Credential fields and URL options are rejected. TLS with
certificate and hostname verification is required outside loopback. Use
`redis://127.0.0.1:6379/0` only for a local instance. Connect and socket
timeouts are 750 ms each. Configure network and DNS limits at the gateway.

The worker admits a signed, authorized delivery only after checking queue
capacity. A Redis script reserves the delivery ID and action together before
the local transaction commits. Redis receives only hashed identifiers and a
queue-specific receipt. Allow script execution and the `GET`, `SET` and
`MSET` commands on the deployment's keys. An invalid or unavailable shared
store returns HTTP 503. No request can silently fall back to local admission.
Existing queued work stays on its original host. A duplicate returns HTTP
409. After an ambiguous timeout, redeliver the original event with its
original ID to the same queue on the same host and path. Inspect the
existing durable state before any manual recovery. Losing a queue or moving
its database can require operator review.

Redis retains both identifiers for actionable jobs indefinitely. Ignored
delivery IDs expire after `PENGUIN_GITHUB_WEBHOOK_DELIVERY_TTL_SECONDS`
(600 seconds by default, capped at 86,400). Protect and back up the Redis
state. A flush, eviction, scope change or failover that loses acknowledged
writes can allow replay.

**Cutover for existing installations.** Pause ingress, drain existing jobs
and reconcile uncertain publications. Existing SQLite history is not copied
to Redis. Keep old deliveries routed to the original queue throughout the
operator's redelivery window, including the ignored-delivery TTL. Reject
or reconcile historical redeliveries at the gateway after cutover. No
finite wait can import permanent action receipts. Configure every worker
before re-opening ingress. This coordinates admission only, without
moving pending jobs between hosts.
