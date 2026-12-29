# Knowledge — How to Give Inaki Knowledge

This document explains how to add external knowledge sources to the agent. For the full YAML parameter reference see `docs/config-reference.md`.

---

## Key Concepts

Inaki has two ways of "remembering" things:

| Mechanism | What It Is | When It's Used |
|-----------|------------|----------------|
| **Memory** | User facts learned during conversations | Automatic, always active |
| **Knowledge** | Documents or databases provided by the user | Requires explicit configuration |

Knowledge sources are queried on each turn (automatic pre-fetch) and are also available via the `knowledge_search` tool for explicit searches.

---

## Case 1 — I Have a Folder with Documents

The most common case: you have `.md`, `.txt`, or `.pdf` files and you want Inaki to understand them.

**Step 1 — Configure the source in `~/.inaki/config/global.yaml`:**

```yaml
knowledge:
  sources:
    - id: "mis-docs"
      type: document
      path: ~/documentos/proyecto/
      glob: "**/*.md"
```

**Step 2 — Index:**

```bash
inaki knowledge index mis-docs
```

Expected output:
```
Indexando la fuente 'mis-docs' desde /home/pi/documentos/proyecto ...
Listo. Ficheros procesados: 12, sin cambios: 0, fragmentos nuevos: 48
```

**Step 3 — Verify:**

```bash
inaki knowledge list          # shows all sources and their status
inaki knowledge stats mis-docs  # files, chunks, last indexing, dimension
```

From here on, in every conversation Inaki retrieves the most relevant fragments for the current question and injects them into the context before responding.

### Supported Formats

| Format | Chunking Strategy |
|--------|-------------------|
| `.md`  | Split by headers (`#`/`##`/`###`), sliding window within each section |
| `.txt` | Pure sliding window |
| `.pdf` | Page-by-page extraction, sliding window over the total text |
| other  | Pure sliding window |

### Updating the Index

Indexing is **incremental**: it only re-processes files whose `mtime` changed since the last run. To add or update a document, simply:

1. Copy or modify the file in the configured folder
2. Run `inaki knowledge index <id>` again

Deleting a file from the folder does **not** remove it from the index; use `inaki knowledge delete <id> <file>` for that.

The index is stored in `~/.inaki/knowledge/<id>.db` — not in the project.

---

## Case 2 — I Have My Own SQLite Database

If you already have embeddings computed in SQLite (for example, generated with another pipeline), you can connect it directly without Inaki re-indexing it.

```yaml
knowledge:
  sources:
    - id: "mi-base"
      type: sqlite
      path: ~/data/knowledge.db
```

Inaki **does not write** to this DB — it only queries it. The DB must have the
schema Inaki expects for external sources:

```sql
CREATE TABLE chunks (
    id            INTEGER PRIMARY KEY,
    source_path   TEXT NOT NULL,
    content       TEXT NOT NULL,
    metadata_json TEXT              -- optional JSON object; may be NULL
);
CREATE VIRTUAL TABLE chunk_embeddings USING vec0(
    embedding FLOAT[384]
);
```

Each row of `chunk_embeddings` is linked to its chunk by `rowid = chunks.id`.

This is **not** the schema of the indexes Inaki builds for `document` sources, so
one of those `<home>/knowledge/{id}.db` files cannot be connected as a `sqlite` source.

**Critical requirement**: embeddings must be 384 dimensions (e5-small ONNX or equivalent), and scores assume L2-normalized vectors. The schema is checked on the first query, not at startup: if a table is missing or the dimension differs, the log shows a WARNING with the reason and the source returns no results.

---

## Case 3 — Custom Source via Extension

If neither of the two previous types works (for example, you want to query an external API, a PostgreSQL DB, or an Elasticsearch index), you can implement your own source in an extension (`<home>/ext/`):

```python
# ~/.inaki/ext/mi_extension/manifest.py

def _build_mi_fuente(agent_config, global_config, embedder):
    from ext.mi_extension.fuente import MiFuente
    return MiFuente(embedder=embedder)

KNOWLEDGE_SOURCES = [_build_mi_fuente]
```

The factory receives `(agent_config, global_config, embedder)` and must return an object that implements `IKnowledgeSource` (`inaki/kernel/ports/knowledge_port.py`). If the factory raises an exception, it is logged as WARNING and the remaining sources continue working.

If you also want the source to be **manageable** (ingest/reindex/list/delete via the `knowledge_admin` tool and the CLI), implement `IIndexableKnowledgeSource` instead — it extends `IKnowledgeSource` with the management methods. Plain `IKnowledgeSource` sources stay read-only and are skipped by management operations (this is intentional, to preserve Liskov: a read-only source must not be forced to implement `index()`).

The guaranteed registration order is: **(1) memory** → **(2) config sources** → **(3) extension sources**.

---

## Can I Send a Document Directly in Chat?

**Yes.** Send a `.md`/`.txt`/`.pdf` file through a channel (e.g. Telegram) with a
caption like *"save this in the knowledge base"* and the agent ingests it into the
RAG. No copying files by hand, no CLI.

How it works (and why it needs zero channel-specific code): the channel already
hands the downloaded file path to the LLM. The LLM then calls the **`knowledge_admin`**
tool with `operation=ingest`, which copies the file into a `document` source folder
and indexes it on the spot — regardless of that source's `glob` (a `.txt` is
accepted even if the glob is `**/*.md`).

> Requirements: the operator has to ask for it, in a private chat, and at least one
> `type: document` source must be configured. If there is exactly one, the agent uses it
> implicitly; with several, name the source.

### Managing Knowledge from Chat (the `knowledge_admin` tool)

The LLM can manage the index conversationally. One tool, several operations:

| Operation | What it does | Natural request | Who |
|-----------|--------------|-----------------|-----|
| `ingest`  | Add+index a file | "save this document" | operator |
| `list`    | Show indexed files | "what documents do you have?" | anyone |
| `stats`   | Index statistics | "how big is the knowledge base?" | anyone |
| `delete`  | Remove a file from the index | "delete that document" | operator |
| `reindex` | Re-scan a source | "re-index the docs" | operator |
| `sources` | List manageable sources | "which knowledge sources can you manage?" | anyone |

`ingest` can read any path the process can reach and the index is shared by every agent, so
the operations that write are reserved for the operator. Groups, delegated sub-agents and
scheduled tasks never have that privilege.

Only `document` sources are manageable (they implement `IIndexableKnowledgeSource`).
Memory and external SQLite sources are read-only and are never touched by these
operations.

### Managing Knowledge from the CLI / remotely

The same capability is available offline via the CLI and remotely via the admin
server — all backed by the same logic, no duplicated implementations:

```bash
inaki knowledge ingest <id> <path>      # add a single file and index it
inaki knowledge docs <id>               # list indexed files
inaki knowledge delete <id> <file>      # remove a file from the index
inaki knowledge delete <id> <file> --remove-file   # ...and delete the physical file
inaki knowledge index <id>              # re-index the files that changed
inaki knowledge stats <id>              # index statistics

# Against a running (possibly remote) daemon, via the generic admin tool endpoint:
inaki tool knowledge_admin --arg operation=list
inaki --remote http://raspi.local:6497 tool knowledge_admin --arg operation=stats
```

`inaki knowledge` always acts on the local instance and rejects `--remote`.

There is **no dedicated knowledge REST endpoint** on purpose: `POST /admin/tool/invoke`
already invokes any tool, including `knowledge_admin`. Capability lives once (use
case + tool); every surface is a thin client.

---

## Pre-fetch Control

By default Inaki performs an automatic pre-fetch on each turn. You can adjust it:

```yaml
knowledge:
  enabled: false          # Disables automatic pre-fetch.
                          # Sources remain available via knowledge_search.
  top_k_per_source: 3     # Maximum fragments per source.
  min_score: 0.5          # Minimum similarity score (0.0 – 1.0).
  max_total_chunks: 10    # Total fragment cap after fan-out.
```

If `enabled: false`, pre-fetch is skipped but the user can still invoke `knowledge_search` explicitly to search the sources.

---

## Reference Files

| Role | File |
|------|------|
| Full YAML reference | `docs/config-reference.md` — `KnowledgeConfig` |
| Ports (read-only + indexable) | `inaki/kernel/ports/knowledge_port.py` |
| Management use case | `inaki/knowledge/use_cases/manage_knowledge.py` |
| Document adapter | `inaki/knowledge/adapters/document_knowledge_source.py` |
| SQLite adapter | `inaki/knowledge/adapters/sqlite_knowledge_source.py` |
| Explicit search tool | `inaki/knowledge/tools/knowledge_search_tool.py` |
| Management tool (LLM) | `inaki/knowledge/tools/knowledge_admin_tool.py` |
| Management CLI | `inaki/cli/knowledge.py` |
