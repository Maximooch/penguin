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
operations at the point of each side effect. It must create only new refs and
drafts for the selected contribution, reject revoked runs, and persist its own
authoritative receipts. A local receipt is recovery data. The consuming Link
service and credential broker require their own deployment and acceptance.

## Verification

The offline tests use temporary repositories and a local bare Git remote.

```sh
uv run pytest -q tests/test_contribution_publication.py tests/test_project_workflow.py tests/test_project_workflow_updated.py
```

The two live checks create real drafts and leave them for human review. Run them
only in a designated test environment. They require the `live` and `e2e` markers,
`PENGUIN_LIVE_GITHUB=create-test-draft`, `PENGUIN_GITHUB_TEST_REPOSITORY` set
to an owner and `penguin-test-repo`, and a dedicated `PENGUIN_GITHUB_TEST_TOKEN`.
The library probe takes `PENGUIN_GITHUB_TEST_CHECKOUT` and uses a disposable copy.
The API probe takes a loopback `PENGUIN_GITHUB_TEST_SERVER` configured with that
test checkout. Both confirm the actual draft and commit through GitHub.
