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
