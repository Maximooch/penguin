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
- Summary and declarative notes are YAML files under `notes/`. Saving a note
  does not insert it into the next prompt. Retrieval and context attachment
  remain explicit operations.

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
