# Prompt Builder — Final Prompt Construction

## Overview

The prompt the LLM receives on each turn **is not static**. It is built dynamically at runtime by combining:

1. The agent's base system prompt (the body of its `SOUL.md`)
2. The per-entity user context (channel instructions and the hot memory of the interlocutor; see [`contexto-por-entidad.md`](contexto-por-entidad.md))
3. The memory digest of the interlocutor (a file consolidated per agent and entity; memory search is only the `memory` tool)
4. Relevant skills selected via semantic routing
5. Knowledge fragments pre-fetched for the turn, when the pre-fetch is on (see [`knowledge.md`](knowledge.md))
6. The schemas of selected tools (filtered or not by semantic routing)

The conversation history is sent as a separate message list from the system prompt, **truncated to the configured maximum** and **normalized** (see [Group normalization on load](#group-normalization-on-load-normalize_protocol_groups)) before being sent to the LLM.

---

## Full Construction Flow

```
RunAgentUseCase.execute(user_input)
│
├── 1. _history.load(agent_id, channel, chat_id, limit=max_messages)
│       → list[Message]  ← scoped history from SQLite (history.db)
│       → only the last N messages (if max_messages > 0)
│       → scoped by (agent_id, channel, chat_id)
│       → normalized: protocol groups (assistant+tool_calls ↔ tool results)
│         are completed-or-dropped and interleaved rows relocated
│
├── 2. _embedder.embed_query(user_input)
│       → query_vec: list[float]
│
├── 3. _read_digest(key)
│       → digest_text: str  ← memory digest of the interlocutor (file in the
│         agent's entity folder; '' if there is none yet)
│
├── 4. _skills.list_all() → all_skills
│   ├── If len(all_skills) > cfg.skills.semantic_routing_min_skills:
│   │       _skills.retrieve(query_vec, top_k=cfg.skills.semantic_routing_top_k)
│   │       → list[Skill]  ← only relevant skills
│   └── Otherwise:
│           retrieved_skills = all_skills  ← all skills
│
├── 5. expand_includes(base_prompt) + expand_includes(user_context)
│       → @include(<file>) directives expanded BEFORE the prompt is assembled
│       → only over the operator's base prompt and the per-user context
│   AgentContext.build_system_prompt(base_prompt)
│       → system_prompt: str  ← joined sections + substitution of {{WORKSPACE}}, {{DATE}}, etc.
│
├── 6. _tools.get_schemas() → all_schemas
│   ├── If len(all_schemas) > cfg.tools.semantic_routing_min_tools:
│   │       _tools.get_schemas_relevant(query_vec, top_k=cfg.tools.semantic_routing_top_k)
│   │       → tool_schemas: list[dict]  ← only relevant tools
│   └── Otherwise:
│           tool_schemas = all_schemas  ← all tools
│
└── 7. _llm.complete(messages, system_prompt, tools=tool_schemas)
        ↑                ↑                          ↑
    truncated        dynamic prompt          filtered schemas
    history
```

---

## History Truncation for the Prompt

`chat_history.max_messages` controls how many messages are injected into the prompt. Truncation is applied directly in the SQL query (`LIMIT`).

```
max_messages = 21  →  (example value) SELECT ... ORDER BY id DESC LIMIT 21
                      → last 21 messages from the scope (agent_id, channel, chat_id)

max_messages = 0   →  no truncation, full history for the scope
```

Configurable in `global.yaml`:

```yaml
chat_history:
  db_filename: "history.db"   # relative to app.data_dir
  max_messages: 21  # example; schema default 0 = no limit
```

---

## System Prompt Construction (`AgentContext.build_system_prompt`)

**File:** `inaki/kernel/domain/agent_context.py`

The prompt is built by concatenating sections. Only sections with content are included:

```
[base_prompt]

<user_context>                              ← only if there is per-entity context

<memory_digest>                             ← only if the digest file has content
                                            (it brings its own header)

## Skills disponibles:                      ← only if there are skills
### <name>
<description>

<instructions>

## Relevant Knowledge                       ← only if the pre-fetch returned chunks
### <source_id>
- [<score>] <content>

<extra_sections>
```

### Example of a generated final prompt

```
Sos Inaki, un asistente personal ágil y directo.
Respondés en español rioplatense. Usás las tools cuando hace falta.

# Recuerdos sobre el usuario
<!-- Generado por inaki — 2026-12-20T04:00Z -->

- [2026-11-02] El usuario trabaja principalmente con Python y prefiere respuestas concisas
- [2026-11-15] El usuario tiene un servidor Raspberry Pi 5 con Ubuntu

## Skills disponibles:

### Búsqueda Web
Busca información en internet usando DuckDuckGo

Cuando el usuario pregunta sobre eventos actuales, usá esta skill...
```

### File Inclusion (`@include(<file>)`)

**Function:** `expand_includes` in `inaki/kernel/_turn_pipeline.py` (a pure free function, **not** part of the `AgentContext` value object — file I/O lives in the use-case layer, not in the domain).

Before the prompt is assembled, `RunAgentUseCase` expands `@include(<file>)` directives. The included file's content is spliced in verbatim, which lets the operator compose a prompt out of reusable fragments.

**Where it runs — and where it does NOT.** Inclusion is applied **only** to two trusted, operator-authored texts:

1. The agent's **base system prompt** (from its `SOUL.md`).
2. The **per-entity context**: the agent's `channels/<channel>.md` and the interlocutor's `people/<slug>/hot.md` or `groups/<channel>/<chat_id>/hot.md` (see `inaki/kernel/run_agent.py::_read_user_context` and [`contexto-por-entidad.md`](contexto-por-entidad.md)).

It is deliberately **never** applied to the memory digest, retrieved knowledge (RAG), skill blocks, or `extra_sections`. If it were, an `@include(~/.inaki/config/global.yaml)` planted inside a RAG document or a consolidated memory would exfiltrate that file — credentials included — straight into the prompt — a prompt-injection-to-arbitrary-file-read vector. Keeping inclusion on operator-authored text only closes that hole.

**Rules:**

| Aspect | Behavior |
|--------|----------|
| Recognition | A directive is expanded **only when it is alone on its line** (leading indentation is tolerated: `^\s*@include(<file>)\s*$`). |
| Relative path | Resolved against the instance home `~/.inaki/` (injected as `RunAgentSettings.include_base_dir`, re-anchored by `--home`/`INAKI_HOME`). |
| Absolute path | Starts with `/` → used as-is. |
| Depth | **One level only.** The inserted content is emitted verbatim and **not** re-scanned, so an `@include` inside an included file is left literal (prevents loops and heavy iteration). |
| Missing file / read error | The **whole line is removed** and a `warning` is logged. |
| Dirty directive (not alone on its line, e.g. `Lorem ipsum @include(x)`) | Only the `@include(...)` token is stripped; the surrounding prose survives. A `warning` is logged. |
| Ordering | Inclusion runs **before** variable substitution — so an included file may itself contain `{{DATE}}` etc., which is then resolved normally. |

Example (in the agent's `SOUL.md` body, which is its `system_prompt`):

```text
Sos Inaki, un asistente personal.
@include(prompts/tone.md)
@include(/etc/inaki/shared/policies.md)
Hoy es {{WEEKDAY[ES]}} {{DATE}}.
```

`prompts/tone.md` resolves to `~/.inaki/prompts/tone.md`; the second is absolute. A `{{DATE}}` inside either file still gets substituted afterward.

### Variable Substitution (`{{...}}`)

After concatenating all sections (base prompt, user context, memory digest, skill blocks, and `extra_sections`), a substitution pass is run over the **complete text** (`_resolve_vars` in the same module). Matches use the `{{NAME}}` form and are **case-insensitive** (`{{date}}` is equivalent to `{{DATE}}`).

| Placeholder | Result | Source and Notes |
|-------------|--------|------------------|
| `{{WORKSPACE}}` | Absolute path of the agent's working directory | Same resolution as filesystem tools: `Path(workspace.path).expanduser().resolve()` from the config. If no root is injected (exceptional case), the text **is not modified**. |
| `{{TIMEZONE}}` | Timezone label | If `AgentContext.timezone` is a valid IANA zone (e.g., `Europe/Madrid`), that name is shown. If empty or invalid, the system's local abbreviation (`%Z`) is used when computing the time. |
| `{{DATETIME}}` | Local date and time | Fixed format `YYYY-MM-DD HH:MM` in the already-resolved zone (IANA from context or fallback to the host's local clock if the IANA fails). |
| `{{DATE}}` | Local date | `YYYY-MM-DD`. |
| `{{TIME}}` | Local time | `HH:MM` (24h). |
| `{{WEEKDAY}}` | Day of the week name | Without suffix: `strftime("%A")` per **system locale**. With two-letter language: `{{WEEKDAY[EN]}}`, `{{WEEKDAY[ES]}}`, `{{WEEKDAY[FR]}}` → fixed names in English, Spanish, or French. Any other code (e.g., `{{WEEKDAY[DE]}}`) is treated as no flag (same fallback as locale). The flag is case-insensitive (`[en]`, `[FR]`). |
| `{{WEEKDAY_NUMBER}}` | ISO 8601 day | String `1`–`7`: Monday = 1, …, Sunday = 7. |
| `{{CHANNEL}}` | Channel name | Alias of `{{CHANNEL.NAME}}`. E.g., `telegram`, `cli`, `rest`. If `None`, left as-is. |
| `{{CHANNEL.NAME}}` | Channel name | Same as `{{CHANNEL}}`. |
| `{{CHANNEL.CHATID}}` | Chat ID within the channel | E.g., `123456789` (Telegram private), `-1001234567890` (Telegram group), empty (CLI without a declared scope: left as-is). If `None`, left as-is. |
| `{{CHANNEL.CONTEXTID}}` | Context-entity key | The user's `slug` when the turn has a linked-user identity, otherwise the stable key of the conversation (`chat_id or user_id`, `ChannelContext.context_id`). Left literal on channel-less turns without a user identity (e.g., scheduler triggers). To name the hot-memory file, use `{{MEMORY.HOT_FILE}}` instead of building a path from this key. |
| `{{MEMORY.HOT_FILE}}` | Hot-memory file of the interlocutor | Absolute path of `people/<slug>/hot.md` (linked user) or `groups/<channel>/<chat_id>/hot.md` (any other identity) inside the agent's folder — the **same** path `_read_user_context` reads and injects, computed by the same function (`inaki/kernel/domain/entity_paths.py`). The LLM reads and writes exactly the file the agent loads next turn, from any channel. Left literal when the turn has no entity folder (sub-agent, or no identity: CLI without `channels.cli.user`). |
| `{{CHANNEL.SENDER}}` | Sender display name | Full name of the human who sent the message (e.g., `Alberto García`). Populated by the inbound adapter from `ChannelContext`. In Telegram, populated for **every** turn that has a human author: private chats, mention/reply in groups, voice/photo in groups, and **autonomous flushes in groups** (resolved to the most recent human author of the buffered batch). Stays `None` only when no human has spoken since the bot started (rare — typically only the first flush triggered exclusively by a broadcast). If `None`, left as-is. |
| `{{CHANNEL.USERNAME}}` | Sender username | Telegram username without `@` (e.g., `alberto2112`). `None` if the user has no username set. Resolution scope identical to `{{CHANNEL.SENDER}}`. If `None`, left as-is. |
| `{{CHANNEL.FIRST_NAME}}` | Sender first name | E.g., `Alberto`. `None` if not available. Resolution scope identical to `{{CHANNEL.SENDER}}`. If `None`, left as-is. |
| `{{CHANNEL.LAST_NAME}}` | Sender last name | E.g., `García`. `None` if not available. Resolution scope identical to `{{CHANNEL.SENDER}}`. If `None`, left as-is. |

**Context timezone:** `RunAgentUseCase` fills `AgentContext.timezone` with the user preference (global config); if there is no useful value, the date/time placeholders use the process's local timezone.

**Channel and sender identity:** The inbound adapter (Telegram, CLI, REST) populates `ChannelContext` with channel, chat_id, and sender fields. `RunAgentUseCase` passes them through to `AgentContext`. Sender resolution per source:

- **Telegram private chats** — populated from `update.message.from_user`.
- **Telegram groups, immediate paths** (voice, photo, mention/reply targeting the bot) — populated from the triggering message's `from_user`.
- **Telegram groups, autonomous flush** (text plain or buffered mentions) — populated from the *most recent human author* of the buffered batch. The bot snapshots the sender of every message that triggers a turn (`GroupFlow.last_sender[chat_id]`, in `inaki/channels/telegram/group_flow.py`) and the flush reads that snapshot. If the buffer triggers without any prior human message (rare; only when a broadcast is the sole trigger), sender stays `None`.
- **CLI / REST admin chat** — `{{CHANNEL.USERNAME}}` carries `channels.cli.user` when it is set; the other sender fields stay `None`.

The sender identity also remains embedded in group message content via `format_group_message` (e.g., `"@juan_dev (Juan Pérez) said: hola"` — handle first, sanitized display name in parentheses; see `format_sender`), independent of the variable resolution above. That embedded form lets the LLM disambiguate authorship turn-by-turn even when the canonical `{{CHANNEL.SENDER}}` resolves to "the most recent" author.

Any variable whose value is `None` is left as-is in the prompt (same criterion as `{{WORKSPACE}}`).

The catalog lives in `PROMPT_VARIABLES` (`inaki/kernel/domain/agent_context.py`): the regex and the variable picker of `inaki config web` are both derived from it.

**Any other `{{SOMETHING}}`** that doesn't match the table above **is left as-is** in the prompt (there is no generic template engine).

Valid examples in the agent's `SOUL.md`:

```text
Hoy es {{WEEKDAY[ES]}} {{DATE}} ({{TIME}}). Tu workspace es {{WORKSPACE}}.
Zona configurada: {{TIMEZONE}}
Canal: {{CHANNEL}} | Chat: {{CHANNEL.CHATID}}
Usuario: {{CHANNEL.SENDER}} (@{{CHANNEL.USERNAME}})
Tus notas sobre quien te habla están en {{MEMORY.HOT_FILE}}
```

---

## What Gets Sent to the LLM

The final call to `llm.complete()` receives three pieces:

| Parameter | Content | Source |
|-----------|---------|--------|
| `messages` | Truncated history + current user message | `SQLiteHistoryStore` → `load(limit=max_messages)` → `+ user_msg` |
| `system_prompt` | Base + user context + memory digest + skills | `AgentContext.build_system_prompt()` |
| `tools` | JSON schemas of selected tools | `ToolRegistry.get_schemas[_relevant]()` |

---

## Skill Selection via Semantic Routing

> This is NOT RAG — it is dynamic selection of capabilities (available skills/tools). Real RAG (external knowledge retrieval) is configured under `knowledge:`.

```
len(all skills) > skills.semantic_routing_min_skills (default: 10)
│
├── YES → retrieve(query_vec, top_k=semantic_routing_top_k)
│         Cosine similarity between query_vec and pre-indexed embeddings of each skill
│         → Only the top_k most relevant skills for the current message
│
└── NO → list_all() → all skills unfiltered
```

```yaml
skills:
  semantic_routing_min_skills: 10
  semantic_routing_top_k: 3
```

---

## Tool Selection via Semantic Routing

```
len(all tools) > tools.semantic_routing_min_tools (default: 10)
│
├── YES → get_schemas_relevant(query_vec, top_k=semantic_routing_top_k)
│         Cosine similarity between query_vec and each tool embedding
│         (description + routing_keywords)
│         → Only the top_k most relevant tools for the current message
│
└── NO → get_schemas() → all tools unfiltered
```

```yaml
tools:
  semantic_routing_min_tools: 10
  semantic_routing_top_k: 5
  tool_call_max_iterations: 5  # maximum retries in the tool call loop
```

---

## Embedding Lifecycle

| Embedding | When Computed | Who Computes It | Purpose |
|-----------|---------------|-----------------|---------|
| `embed_query(user_input)` | Each turn that needs it (skills or tools routing active, or knowledge pre-fetch; never on a `skip_routing` turn) | `RunAgentUseCase` | Select relevant skills and tools (and knowledge prefetch) |
| `embed_passage(skill name + description + tags)` | On startup (lazy) | `YamlSkillRepository` | Skill index |
| `embed_passage(tool.description + routing_keywords)` | Before the first tool semantic routing (lazy) | `ToolRegistry` | Tool index |
| `embed_passage(fact.content)` | During consolidation | `ConsolidateMemoryUseCase` | Save long-term memory |

Skill and tool embeddings are computed **once** on first use, held in memory and persisted in the SQLite embedding cache (`data/embedding_cache.db`, keyed by content hash), so a restart does not recompute them. See [`semantic-routing.md`](semantic-routing.md).

---

## History: What Gets Saved and What Doesn't

Persisted in `history.db` (`history` table, scoped by `agent_id, channel, chat_id`):

- `user` and `assistant` messages — always.
- The **tool-call trace** — the `assistant` message carrying `tool_calls` plus its
  matching `tool` results — when `chat_history.persist_tool_calls` is on
  (**default `true`**). This is what gives the main agent episodic memory of its own
  actions across turns: which path it wrote to, which file it already sent.
  Each persisted tool result is truncated to `persist_tool_result_max_chars`,
  keeping head (40 %) + tail (60 %) around a marker with a `ref`; the full output
  stays in the same row and the `tool_output` tool reads it back (the in-flight
  turn always sees the full output). See note `tool-output-completo`.

```
persist_tool_calls: true (default)     persist_tool_calls: false (legacy)
──────────────────────────────────     ──────────────────────────────────
role=user                              role=user
role=assistant  tool_calls=[write_file]  ← dropped after the turn
role=tool       tool_call_id=call_1      ← dropped after the turn
role=assistant                         role=assistant
```

Sub-agents (one-shot delegation) are excluded by design: they pass no
`persist_message`/`tool_trace` to the loop, so their trace is never persisted.
`thinking` is never persisted either (Anthropic requires a `signature` to
reconstruct it, and the domain does not model one).

**When rows are written** depends on `incremental-persist`: a turn that cannot end
in `__SKIP__` (`skip_marker is None` — i.e. every conversational turn) persists
**hot, message by message**, as the LLM generates it. A skip-capable turn
(autonomous group flush, scheduler, bg-results) accumulates and persists in a
batch after the loop, because whether to persist at all depends on the outcome.

### Group normalization on load (`normalize_protocol_groups`)

Both OpenAI and Anthropic reject (HTTP 400) a request where an `assistant` message
with `tool_calls` is not followed, contiguously, by a `tool` result for **every**
`tool_call_id`. The window (`max_messages`) and concurrent writers routinely break
that invariant on disk, so `SQLiteHistoryStore.load()` normalizes every window (`normalize_protocol_groups`, `inaki/kernel/domain/protocol_history.py`)
before it reaches the prompt:

| Situation on disk | What load() does |
|---|---|
| `tool` result whose `assistant` fell outside the window | dropped |
| `assistant`+`tool_calls` with **missing** results (daemon crashed mid-batch) | the whole group is dropped |
| `user` interleaved inside a group (in-flight injection) | **relocated** right after the complete group |
| plain `assistant` interleaved inside a group (an outbound adapter persisting its own send from inside the tool) | **relocated** right after the complete group |

This is a real load-bearing step, not a formality: before the interleaved-`assistant`
case was handled, a single row written mid-group made the loader discard the
**entire** tool call — the agent lost all record of an action it had actually
performed, re-sent files it had already sent, and denied having sent them. See
`outbound-send-single-owner` in `CLAUDE.md`.

The write side complements it: a caller that already owns the trace of a send tells
the outbound adapter not to duplicate it (`IChannelOutbound.send(record_history=False)`).

---

## How to Inspect the Prompt at Runtime

```bash
# One-shot from terminal
inaki inspect "busca el precio del dolar"
inaki inspect "ejecuta los tests" --agent dev

# Interactive inside CLI chat
/inspect busca el precio del dolar
```

The `inspect` command runs the complete pipeline (embedding → memory digest → semantic routing → truncation → prompt construction → tool selection) **without calling the LLM or persisting anything**, and prints:

- The memory digest that would enter the prompt
- Selected skills (with indication of whether skill semantic routing is active)
- Tools sent to the LLM (with indication of whether tool semantic routing is active)
- Complete final system prompt
