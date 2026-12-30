---
name: git
description: Use for Git history, staging, branch management, commit messages and merge conflict resolution.
---

# Work with Git

Start in the repository that owns the requested change. Check its current
branch, upstream and working tree with `git status --short --branch`. In a
multi-repository project, repeat this for each affected repository.

## Prepare a commit

1. Compare `git diff --stat` and `git diff --cached --stat`. Inspect both
   diffs for the requested paths. Keep unrelated changes and prior staging intact.
2. Stage only reviewed paths or selected hunks when the request includes staging.
   If one file mixes independent changes, check the staged patch line by line.
3. Run the relevant checks and `git diff --cached --check`. Read the complete
   staged patch before committing. A pre-existing staged change will otherwise
   become part of the same commit.
4. Match the repository's recent message style. Name the changed behavior in
   the subject. Use the body for the reason, compatibility effects and tests.
5. Check the resulting commit and working tree. Report the branch, commit and
   any remaining local changes relevant to the request.

## Resolve a conflict

Identify whether the repository is merging, rebasing or cherry-picking. Use
`git ls-files -u` and the base, stage 2 and stage 3 versions to understand each
side. During a rebase, stage 2 represents the branch being replayed onto.
Reconcile both intentions, check for remaining conflict markers and rerun the
affected tests before continuing the requested operation.

Keep local inspection separate from publishing. Confirm the target branch and
remote before any requested push. Preserve existing work when ownership is
unclear, especially before a reset, clean, history rewrite or force push.
