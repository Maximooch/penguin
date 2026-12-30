# Execution environments

An environment records where Penguin runs tools. A task and its outcome are
separate from the checkout. An unsuccessful task may leave useful changes in
a healthy environment.

## Run a task in a worktree

Start in the root of an existing local repository with at least one commit.
Use the same Penguin workspace throughout. The commands print JSON. Replace
`ENV_ID` with the returned `environment_id`.

```bash
penguin environment create --provider worktree
penguin environment run ENV_ID "Improve error messages and run the related tests"
penguin environment status ENV_ID
penguin environment handoff ENV_ID
```

Use `--directory PATH` on `create` to choose another checkout. Use
`penguin environment --workspace PATH list` to select a different Penguin
workspace. The same workspace option works before each subcommand.
`run` accepts an optional positive `--max-iterations` value and uses
Penguin's existing RunMode and permission checks.

The default provider is `local`. Local runs use the selected directory
directly and can change its files. Git review counts and removal are available
only for the `worktree` provider.

## What the worktree contains

Each worktree starts at the source's committed HEAD with a detached HEAD.
Penguin records `source_dirty` if there were local changes and leaves
those edits, staged files and untracked files in the source checkout. There
is no automatic branch creation, commit, merge or push. Git operations use
explicit arguments and disable hooks, prompts, remote transport and system
and global configuration. Repositories that require external checkout
filters or included Git configuration need manual setup outside this workflow.

The local handoff includes the directory, base and current commit, counts
for tracked, untracked and ignored files, plus up to 200 changed paths.
Ignored paths stay private. Review in the retained checkout with
`git status --short`, `git diff BASE_COMMIT --` and
`git diff --cached BASE_COMMIT --`. Inspect untracked files separately.
You can create your own branch in the checkout and commit there if you want
to keep the work in Git.

## Scope and limits

The managed checkout becomes the working directory and the sole allowed
filesystem root for the run. Penguin preserves the caller's agent and
permission settings. Managed processes use the hosted environment allowlist
even on local installations. They receive essential OS settings and permitted
tool variables. Ambient provider credentials and parent bootstrap secrets are
excluded. In-process notebook Python is disabled within this scope.

Git worktrees share repository objects and refs. A worktree **does not
provide OS isolation**. Shell commands run as the host user and can access
resources allowed by the host. Keep normal tool approval and sandbox
policies enabled. Use trusted local repositories.

## Lifecycle and cleanup

`penguin environment list` returns recent records. The registry lives in
`~/.penguin/environments/<workspace digest>/` by default. Set
`PENGUIN_ENVIRONMENT_HOME` to a private absolute path outside the workspace
and source repositories to relocate it. Keep the same setting after restart.

A new checkout moves through `pending`, `spawning`, `connecting`, and
`ready`. The registry grants one `running` lease at a time. A normal exit
or cancellation returns a verified checkout to `ready`. A provisioning
failure records `failed` and retains any partial directory for inspection.

`status` marks a busy environment `stale` only after confirming its owner
exited on the same host and PID namespace. Inspection failures also mark an
environment stale. Review the checkout and use
`penguin environment reconnect ENV_ID` to revalidate it. This never replays
the interrupted task.

```bash
penguin environment stop ENV_ID
penguin environment stop ENV_ID --remove
```

Stopping retains the directory. Explicit removal checks the original
directory identity, Git registration, detached HEAD and changes again.
It refuses to remove a user checkout or worktree with a different commit,
attached branch, pending changes, untracked files, ignored files or hidden
index entries. It never uses forced removal. Leave the worktree idle while
reviewing or removing it.

## Web status

The existing web authentication applies to read-only
`GET /api/v1/environments?limit=100` and
`GET /api/v1/environments/{environment_id}`. Status includes the current
run ID, review counts from the last inspection and recent environment
transitions. Host paths, changed file names, credentials and prompts are
excluded. Provisioning, running and cleanup stay under local control.
