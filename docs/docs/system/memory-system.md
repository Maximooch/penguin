---
sidebar_position: 4
---

# Memory System

Penguin can search saved knowledge across turns. The default provider opens
`memory_db/penguin_memory.db` under the active workspace on the first memory
operation. SQLite full-text search runs locally. The default does not load an
embedding model.

## Configuration

Omitting `tools` or `memory` uses the [local memory defaults](../configuration.md#local-memory).
A trusted user configuration can choose another provider or reuse a specific
database.

```yaml
tools:
  allow_memory_tools: true
memory:
  enabled: true
  provider: sqlite
  storage_path: ~/penguin_workspace/memory_db
  providers:
    sqlite:
      database_file: penguin_memory.db
      enable_fts: true
      enable_embeddings: false
```

Omit `storage_path` to follow a per-client workspace override. Explicit
`provider: auto` enables provider selection in the order LanceDB, FAISS,
SQLite and file storage. Other providers can require optional dependencies
or download embedding models. ChromaDB remains disabled. Changing providers
leaves the existing files untouched and does not migrate records.

Set `memory.enabled: false` to disable the provider. Setting
`tools.allow_memory_tools: false` hides and denies memory tools, including
memory search and reindexing, and blocks memory routes. The historical tool
gate also governs `analyze_codebase`. A project may narrow access. It cannot
supply an alternate store or override a user opt-out.

## Indexing and retrieval

- The first provider request schedules an incremental scan of regular Markdown,
  plain text and YAML files under `notes/`. The scan skips hidden paths, links
  and files larger than one MiB. An immediate first search can complete before
  that scan finishes.
- `memory_search` returns visible matches. The result limit is 1–100.
  `reindex_workspace` can explicitly index supported regular files under
  authorized roots. Hidden paths, session archives, credential directories,
  runtime stores and files larger than one MiB are excluded.
- Use `conversation_search` and `conversation_open` for saved conversations.
  The memory scan excludes raw session files. Previous raw conversation
  records remain on disk and are hidden from memory results.
- The default local actor can add summary and declarative notes to
  `notes/summary_notes.yml` and `notes/declarative_notes.yml` under the
  workspace selected for that operation. These files are shared locally and
  carry no tenant identity. Authenticated callers and child agents cannot
  edit them through the memory tools. Saving a note does not insert it into
  the next prompt.

### Editing notes

Use a block-style YAML list. Each entry needs a category of up to 128
characters and content of up to 8,192 characters. A summary can also have
a timestamp. Keep each file under one MiB and at most 2,048 entries. Plain
scalar fields are supported. Anchors, duplicate keys, links, and nested
values are rejected.

```yaml
- category: Release process
  content: Run the offline checks before preparing the release notes.
```

You can edit or remove rows directly. Penguin serializes cooperating writers,
reloads the file before appending, and refuses to overwrite malformed data.
Keep a backup before editing a large document. A successful append normally
preserves comments in block lists. Flow lists or explicit YAML document
terminators may cause the document to be rewritten.

Run `penguin memory notes` to review local content IDs. You can
[select specific notes for a session](../usage/workspace_notes.md#select-individual-notes-for-a-session)
in the operator's profile. Recall is off by default.

## Finding a previous conversation

Use `conversation_search` to find literal text in visible user and assistant
messages. For example, a model can narrow a search to a date range and role.

```json
{
  "query": "release checklist",
  "date_from": "2025-04-01",
  "date_to": "2025-04-30",
  "roles": ["user"],
  "limit": 5
}
```

Dates include the entire UTC day. Timestamps with a UTC offset are also
accepted. A missing message timestamp inherits the session creation time.
Use `case_sensitive`, `session_id` or `agent_id` to narrow the search further.
The result includes the session reference, original message index, excerpt
and non-overlapping match count. The score adds the fraction of matched text
to the count. Ties favor the more recently written file, then its path and
the original position.

Pass the saved reference and index to `conversation_open` to read nearby
messages without switching sessions.

```json
{
  "session_id": "release_notes",
  "around_message": 17,
  "context_messages": 2,
  "include_metadata": false
}
```

The centered window allows 0–14 messages per side and defaults to five.
To page forward, use `message_start` and an optional exclusive `message_end`
instead. Forward pages default to 10 records and are capped at 30. Internal
records keep their index with a redaction marker. No prompt attachment or
conversation write occurs during either lookup.

The tools require read access to the workspace's `conversations/` directory.
Detached child sessions and authenticated callers cannot use this local
archive because older transcripts have no verifiable per-user owner. Shell
and Python commands have their own execution permissions. See
[protecting conversation archives](../tools/processes.md#protecting-conversation-archives)
for the optional process boundary and operating system requirements.

### Optional local archive index

Direct lookup works without an index. To speed up repeated searches of large
archives, run `penguin archive refresh`. Pass `--workspace PATH` to select a
different Penguin data workspace, or `--json` for counts. This local command
requires a Python SQLite build with FTS5 trigram and in-memory database
snapshot support. It does not contact a provider.

The derived database, private integrity key and signature live under
`~/.config/penguin/archive-index/`. The contentless index stores trigrams,
relative file names and message positions. Treat it as sensitive even though
it omits complete message bodies. It can contain terms from a deleted message
until the next refresh. `penguin archive clear` removes this workspace's
database, key and signature without changing transcripts. A coordination
lock file can remain.

Search verifies the database before opening it in memory. It reads each
source through checked file handles and compares the exact bytes with the
indexed digest. Unchanged files with no matches can skip JSON parsing. A
changed or new file gets a direct scan, and results always come from the
current JSON. Short queries, unsupported SQLite builds and failed integrity
checks also use the direct scanner. A refresh never happens during a search.

## Access boundaries

The local HTTP surface supports `POST /api/v1/memory/store`,
`POST /api/v1/memory/search`, `GET /api/v1/memory/stats` and
`GET /api/v1/memory/{memory_id}`. New writes use the active workspace, agent,
verified credential and any bound session. The caller cannot assert a
different owner through request metadata. Entries with no session binding
can be shared by sessions of that same owner and agent. A detached child
session cannot read parent memory. Retrieval checks records again after the
provider returns. An unavailable or non-owned ID returns the same 404.

The server uses the verified credential identity. Rotating a credential, a
temporary startup token or a signing secret can change that identity. Earlier
records stay on disk. Unlabelled legacy entries are available to the local
workspace operator, subject to any recorded session and path restrictions.
Authenticated or session-scoped callers receive a readiness response from the
stats endpoint. Only the unscoped local operator receives store-wide counts.

## Direct provider access

The low-level factory opens a store for a trusted application. Direct
provider calls bypass the tool and HTTP access checks. Use the managed
interfaces when exposing memory to other users or agents.

```python
from penguin.memory import create_memory_provider


async def search_local(query: str) -> list[dict]:
    provider = create_memory_provider({"provider": "sqlite"})
    await provider.initialize()
    try:
        return await provider.search_memory(query)
    finally:
        await provider.close()
```
