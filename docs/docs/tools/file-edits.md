# File edits

Use `edit_file` for an exact replacement. The old text must match once unless
you explicitly request `replace_all`. For multiple changes to one file, pass
an ordered `edits` list. Use `apply_patch` for contextual updates, additions,
deletions and moves across files.

## What happens during an edit

Penguin reads the original files and checks every hunk before publishing
changes. It stages complete replacements in the same directory as each target.
The editor retains the dominant newline convention and ordinary Unix
permission bits. It creates no `.bak` files.

Before each replacement, Penguin checks the file identity, modification time,
permissions and exact original bytes. This catches equal-size edits even when
another writer preserves the timestamp. Windows retries after sharing
violations repeat the checks. File creation fails if a different writer has
already created the destination.

If a check fails, **read the file again** and rebuild the edit against the
current version. If a later file fails after earlier files were published,
Penguin attempts to restore the original bytes in reverse order. It leaves any
subsequent third-party changes in place and reports the paths it could not
restore. Check those files before retrying.

Each file replacement is atomic. Other processes can observe a partially
published group of files. A process crash can leave staged files or a partial
group. An outside writer can still race a final check and the filesystem
operation. Avoid concurrent edits to the same files when those guarantees
matter. Replacing a file creates a new inode and does not preserve hard-link
relationships or filesystem-specific extended attributes.

## Unified patch compatibility

The Python helpers `apply_diff_to_file`, `apply_unified_patch` and `MultiEdit`
use the same staging and rollback checks for ordinary file edits. A repeated
target gets a single final write. The editor rejects conflicting paths,
out-of-range insertions, malformed hunk lengths and ambiguous offsets.
Failed edits no longer copy original files and patches to `errors_log/diffs`.

Set `PENGUIN_PATCH_ROBUST=1` to use Git from the repository root. The
optional backend ignores inherited Git overrides, disables hooks and
file-system monitors, and rejects repository-configured filter and merge
drivers. Shadow checkpoints are unsigned. Git checks and
applies the patch locally. A Git attempt ends with its own success, error or
conflict. Penguin does not replay it through the ordinary file writer. With
`PENGUIN_PATCH_THREEWAY=1`, Git can update the index for targeted files or
leave conflict markers for resolution. Inspect the working tree and index
before retrying a conflict.

`PENGUIN_PATCH_SHADOW=1` requires a Git checkout and selects a local linked
worktree at `.penguin_shadow_worktree`. Use `PENGUIN_PATCH_BRANCH` to select
a branch and `PENGUIN_PATCH_COMMIT_MSG` to name the commit. Penguin stages
and commits only the patch targets there. It refuses a dirty or unrelated
shadow directory and never falls back to writing the main checkout after
a shadow failure. It runs no fetch, pull or push. Git owns publication for
these optional modes. If a shadow commit fails, inspect that checkout before
trying again.
