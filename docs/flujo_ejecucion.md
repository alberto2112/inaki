# Execution Flow — Inaki v2

## A Conversation Turn, End to End

`RunAgentUseCase` (`inaki/kernel/run_agent.py`) orchestrates a full turn. The phases
live as free functions in `_turn_pipeline.py` (same contract as `_tool_loop.py`:
explicit dependencies, no `self`) and `_execute_turn` chains them:

1. Resolve the conversation's identity, then load its history, scoped by
   `(agent_id, channel, chat_id)` (unless `merge_chats` is on), along with the memory
   digest and the sticky routing state
2. `run_semantic_routing()` — if active: embed the input, filter relevant
   tools/skills by cosine similarity, apply sticky TTL (with short-input bypass).
   → [`semantic-routing.md`](semantic-routing.md)
3. `prefetch_knowledge()` — retrieve knowledge chunks reusing the query embedding
   (shared with `inspect()`). → [`knowledge.md`](knowledge.md)
4. Build `AgentContext` and the dynamic system prompt (base prompt + user context +
   memory digest + skills + knowledge chunks + extra sections).
   → [`prompt_builder.md`](prompt_builder.md)
5. `assemble_turn_messages()` — direct `user_input` vs. history-derived coalesced batch —
   and persist the user message **before** calling the LLM, so it survives a provider
   failure
6. Call the LLM via `run_tool_loop()` (below)
7. Persist the `assistant` response, plus the `tool` trace when
   `chat_history.persist_tool_calls` is on — **never** `system` or `tool_result`. A
   response containing the turn's skip marker (`__SKIP__`) is not persisted
8. Return the response text

An ephemeral turn persists nothing. The gateway's ephemeral conversations
(`execute_injected`) run the same pipeline on a history sent by the client and never
touch `history.db`.

### `_tool_loop.run_tool_loop()`

Loops between LLM and tools until the LLM stops calling tools, the user stops the turn
(`/stop`), or `tool_call_max_iterations` (default 5) is exhausted.

- **Circuit breaker:** after `circuit_breaker_threshold` (default 2) non-retryable
  failures of the same tool, further calls to it are blocked for the rest of the turn
  (the model receives `CIRCUIT OPEN`); the loop itself goes on. A successful call resets
  the count.
- **In-flight injection:** new user messages are drained at three checkpoints — A before
  `llm.complete`, B after the tool_calls batch, C before closing the turn with a final
  response. A persisted turn reads them with
  `history_store.load_user_messages_since(cursor)`, a monotonic rowid cursor immune to
  the `max_messages` window; an ephemeral turn reads an in-memory queue. When messages
  are found, the iteration counter resets to 0 — at most `_MAX_INFLIGHT_ITER_RESETS` (3)
  times per turn; past that cap the message is still incorporated but the counter keeps
  running.
- Rows still waiting (`delivery = 'encolado'`) are drained wherever the cursor is, and marked
  read in the same transaction; the sink is told which ones (`messages_taken`).
- Without a drain source (neither `inflight` nor `history_store` + `scope`) injection is
  disabled.

> The invariants this loop must not break (drain at checkpoint C, never reset the
> counter without a ceiling, never replace the tool set mid-turn) are listed in
> `CLAUDE.md` and written up in [`migraciones.md`](migraciones.md) →
> `in-flight-message-injection`.

### `ProcessPhotoUseCase`

The channel downloads the image and hands the bytes to `execute(image_bytes, ...)`; the
use case never talks to a transport.

1. `IVisionPort.detect_and_embed()` → list of `FaceDetection`
2. For each face: `IFaceRegistryPort.find_matches()` by cosine similarity → a `FaceMatch`
   with status MATCHED / AMBIGUOUS / UNKNOWN (`MatchStatus`)
3. In a private chat with unknown or ambiguous faces, no caption and
   `photos.faces.enrollment_chats: private`: `IPhotoAnnotator.draw_numbered()` →
   annotated image to ask who they are
4. `ISceneDescriberPort.describe_image()` → text description of the scene (degrades
   gracefully without a describer)
5. Build the text context (recognized faces + scene description)
6. If faces were found, persist their metadata in `IMessageFaceMetadataRepo` (side-table
   in `history.db`, keyed by the message's `history_id`)
7. Return a `ProcessPhotoResult`: the text context and the optional annotated image

→ [`face-recognition.md`](face-recognition.md)

---

## System Startup

### CLI Mode (`inaki [chat] [--agent id]`)

`inaki chat` does NOT assemble the process: it is an HTTP client of the running daemon
(`inaki/cli/chat.py`, `inaki/channels/cli/runner.py`).

```
inaki (inaki/cli/chat.py)
│
├── _common.resolve_dirs() → config_dir
│
├── _common.build_daemon_client(config_dir, remote_url, remote_key)
│   ├── load_global_config(config_dir) inside config_boundary  — only parses YAML
│   └── DaemonClient(admin_base_url, auth_key, chat_timeout)
│       (local daemon from admin.host/admin.port, or --remote/--remote-key)
│
├── _common.require_daemon(client)
│   └── client.health() fails → "El daemon no está corriendo…" and exit 1
│
├── --agent list → prints client.list_agents() and exits
│
├── agent_id = --agent or global_config.app.default_agent
│
└── run_chat(client, agent_id)
    └── run_cli(client, agent_id)      [inaki/channels/cli/runner.py]
        ├── session_id = uuid4() (in memory, one per process)
        └── loop: input → slash commands (/exit, /history, /clear, …) or a turn
            sent to the daemon with that session_id
```

`--task` (with optional `--channel`/`--chat-id`) uses `run_task` instead of `run_chat`:
a one-shot turn through the daemon, result to stdout, no history persisted.

### Daemon Mode (`inaki daemon`)

```
inaki daemon (inaki/cli/daemon.py)
│
├── no agents yet → run_first_run: browser setup, then the normal startup continues
│                                           [inaki/app/first_run.py]
├── bootstrap(config_dir, agents_dir)       [inaki/app/bootstrap.py]
│   ├── load_global_config + setup_logging (DEBUG with --debug / app.debug)
│   └── AgentRegistry(agents_dir, global_raw); no agents → exit EXIT_CONFIG
│
└── run_daemon_mode(config_dir, agents_dir, global_config, registry)
    ├── RuntimeOverrides() (process state, survives reloads) + backup jobs
    ├── assemble(global_config, registry, ...) → HarnessRuntime   [inaki/app/assembly.py]
    └── asyncio.run(run_daemon(bootstrap_fn, initial=(harness, registry), on_startup=...))
        │                                    [inaki/app/runner.py]
        ├── Register SIGTERM/SIGINT → shutdown_event.set()
        │
        ├── per iteration:
        │   ├── harness.startup()                [HarnessRuntime, inaki/app/runtime.py]
        │   │   ├── identity: retry pending relabels, warn if no active operator
        │   │   ├── ERROR per agent whose channels.cli.user is not a registered user
        │   │   ├── regenerate missing entity digests
        │   │   ├── if scheduler.enabled: reconcile builtins + scheduler.service.start()
        │   │   └── background_queue.start()
        │   │
        │   ├── _start_channels(harness): for each IChannel → await channel.start()
        │   │   (a channel that fails to start is reported and does not take down the rest)
        │   ├── on_startup hook (post_startup_warnings + background_warnings);
        │   │   a failing hook is logged and never stops the daemon
        │   └── _build_channel_tasks: the admin server task (uvicorn, create_admin_app);
        │       channels are not tasks, they run from start() to stop()
        │
        ├── asyncio.wait([*tasks, shutdown_task, reload_task], FIRST_COMPLETED)
        │
        └── On shutdown or reload: _stop_channels → stop uvicorn, cancel the other tasks
            → gather → harness.shutdown()
            (reload: forget_extension_modules(), then bootstrap_fn() re-reads config and
             assemble() runs again, then repeats; a failed re-bootstrap exits with 1 so
             systemd restarts from disk)
```

### One-shot Consolidation Mode (`inaki consolidate [--agent id]`)

Also a daemon client (`inaki/cli/admin.py`): consolidation runs INSIDE the daemon, which
owns the databases and the assembled agents. Without a running daemon the command fails.

```
inaki consolidate
│
├── _common.build_daemon_client(...) + _common.require_daemon(client)
│
└── client.consolidate(agent)  → daemon admin API → prints the JSON result
    │
    ├── With --agent X:
    │   └── consolidates only X (404 if unknown, 503 if its
    │       memories.consolidation.enabled is false)
    │
    └── Without --agent:
        └── harness.consolidate_all.execute()
            ├── iterates enabled_agents
            └── for each: uc.execute(), with asyncio.sleep(delay_seconds) between agents
```

---

## Dynamic Provider Discovery

### LLMProviderFactory (`inaki/llm/wiring.py`)

```
LLMProviderFactory.create(llm_cfg, providers)
│
├── verify()
│   ├── _load()  [first time only — cached in _registry]
│   │   ├── pkgutil.iter_modules("inaki/llm/")
│   │   ├── For each module (except "base"):
│   │   │   ├── importlib.import_module(...)
│   │   │   ├── read PROVIDER_NAME from the module (skip the module if it has none)
│   │   │   └── find the BaseLLMProvider subclass defined there → registry[PROVIDER_NAME]
│   │   └── log the available providers: anthropic, custom, deepseek, groq, ollama,
│   │       openai, openrouter
│   ├── adapter ← registry[providers[llm_cfg.provider].type or llm_cfg.provider]
│   └── ConfigError if it does not exist, or if it requires credentials and has none
│
└── return adapter(resolve(llm_cfg, providers))
    # E.g.: provider "openrouter" → OpenRouterProvider instance
```

Same mechanism for `EmbeddingProviderFactory` pointing to `inaki/embedding/`.

---

## Assembly (`inaki/app/assembly.py`)

`assemble(global_config, registry, config_dir, overrides, backup_jobs)` is the composition root: it decides
the ORDER and hands each module what it needs from another. It does not know how
anything is built — that lives in each module's `wiring.py` (`memory`, `knowledge`,
`tools`, `config`, `perception`, `scheduler`, `agents`, `channels/telegram`, `channels/gateway`) — it knows
when and with what. Five explicit passes:

```
0. shared state     tool config store, scope registry, tracer, reloader,
                    late-binding registries (agents, bots, outbounds)
1. per agent        _build_agent(cfg) → _Draft (private, mutable draft)
                    embedding + cache, llm, memory repo, history, skills, ToolRegistry,
                    builtin tools (knowledge, memory, files, config, backup),
                    extensions (tools + skills + knowledge sources),
                    voice (resolve_transcription: the `transcription` block decides), RunAgentUseCase,
                    RunAgentOneShotUseCase, ConversationHistory (record/get/clear without
                    a turn), memory jobs (consolidate / reconcile)
2. harness          ChannelRouter, LLMDispatcherAdapter, BackgroundDelegationQueue,
                    ConsolidateAllAgents, SchedulerBundle, photos singletons,
                    telegram file repo, identity (ONE identity.db, harness-global)
3. cross-wire       _wire_delegation, _wire_scheduler, _wire_broadcast, _wire_photos,
                    the tools of each ACTIVE channel (_PER_AGENT_CHANNELS: _wire_telegram_tools,
                    _wire_gateway), _wire_send_file, _wire_memory_sub_agents and
                    _wire_identity (`users` tool and relabeler per agent) — register tools
                    on the draft's objects; the runtime never sees the mutation
4. channels         TelegramBot + TelegramChannel per agent with channels.telegram.enabled;
                    a configured but disabled channel is logged as startup.resource/skip
5. freeze           AgentRuntime per agent (_freeze), then the global channels
                    (_GLOBAL_CHANNELS: the gateway, built once after the agents are
                    frozen, only if some agent has channels.gateway.enabled), then HarnessRuntime — immutable dataclasses
```

Late binding: the router, the dispatcher and the Telegram tools must resolve an
agent or a bot AT RUNTIME, before the runtimes exist. They receive an empty dict
that pass 5 fills (`_Registries`): same object, content arrives at the end.

**Note:** use cases never receive `AgentConfig` — each one declares its parameters
as a frozen settings VO (`inaki/kernel/domain/agent_settings.py`); the
config→VO mapping lives in `inaki/app/settings.py` and in each module's `wiring.py`.

**Note:** the `delegate` tool is registered in pass 3, once ALL agents exist. It only
enqueues; for each delegation the background queue builds an **ephemeral one-shot child resolved against the caller**
(`inaki.agents.wiring.build_ephemeral_child`: inherits the caller's `llm` by default
via the `inherit` primitive, operates with the caller's tools/resources, and narrows the
visible subset with the sub's own `tools.allowed`). The queue gets it from
`one_shot_resolver(caller_id, target_id)` (`child_resolver` in `inaki/app/assembly.py`).
See [`arquitectura.md`](arquitectura.md) → delegación con herencia.

**Note:** the background queue is durable. `start()` opens `background_tasks.db`, closes the
orphans left by a crash (`queued`/`running` → `interrupted`, `delivering` → `delivery_failed`),
prunes by age/count (`awaiting_input` only by age, outside the "last 20" ranking), sweeps
unreferenced `dwss/*` workdirs and rehydrates the pending tasks: `delivery_failed`,
`interrupted` ones not yet announced, and `awaiting_input` (with their pending question).
`stop()` marks the live tasks `interrupted` without dispatching and leaves `awaiting_input`
untouched. The bootstrap `on_startup` hook (`background_warnings`, composed with
`compose_on_startup`) only *schedules* one grouped notice per conversation (interrupted
tasks, failed deliveries and still-unannounced pending questions together), so channel
startup is never blocked by it.

**Note:** delivering a result runs a full parent turn, up to 3 attempts. An attempt that will be
repeated removes its `[bg-N]` row from the history (`discard_input_on_failure`), so at most one copy
remains. If all fail, the task is `delivery_failed` and the user gets a fixed notice on the original
channel, without the LLM; `notified` is set only once that notice is out.

**Pausing and resuming a background child** (`delegation-resume`). A background child is not
stateless end to end: it can pause, once per run segment, with a question.

```
background child closes with {"status":"needs_input","question":"..."}
  └─ queue: store.full_snapshot (restores the rows the 12450-char cap truncated, current segment)
     └─ _transition(awaiting_input)   result = "[bg-N] needs_input: <q>", finished_at = pause time
        └─ dispatch to the parent     (notified=True only if the task is STILL in that pause)

parent / user answers → delegate(resume="bg-N", task=<answer>)
  └─ queue.resume: SYNCHRONOUS reservation on the in-memory dict (not_awaiting / already_resuming /
     transcript_incomplete / resume_limit_reached / no_progress / target_* / unknown_target)
     └─ await store.reopen_transcript   (checks seq, endpoints and original_chars)
        └─ synchronous re-check → _transition(queued, notified=True) → put_nowait
           └─ segment 2: RunAgentOneShotUseCase.execute(task=<answer>,
              previous_history=<transcript>, max_iterations = the task's whole budget, reopened recorder)
              └─ closes with success/failed/needs_input → delivers [bg-N] or pauses again
```

There is NO pause if the snapshot fails, the store is degraded (`bg-m*`), the recorder is
incomplete or the transition to `awaiting_input` could not be
written: the task ends `delivered` with a `[bg-N] needs_input (NOT resumable)` that suggests
delegating again with the answer included. A restart with the task in `awaiting_input` keeps
and rehydrates it; a restart with segment 2 `queued`/`running` leaves it `interrupted` (the
answer only lived in memory). The result of segment 2 goes out through the original
`channel/chat_id`.

**Resuming a child that was cut off** (`reanudar-delegacion-cortada`). A `timeout` or
`max_iterations` failure takes the same path: the queue first adds a result to every tool call left
without one, takes the snapshot and marks `failure.resumable`. The task stays `delivered` and
`resume` loads it from the store. After 7 resumes, or 2 in a row without progress, it needs
`force_resume=true`: the executor accepts it only in an operator turn and the tool loop only once
per message the operator writes.

---

## History Format in SQLite

**Database:** `<home>/data/history.db` by default (`chat_history.db_filename`), separate from
the long-term memory database, `inaki.db`, which uses sqlite-vec

**`history` table:**

```sql
CREATE TABLE history (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id          TEXT    NOT NULL,
    role              TEXT    NOT NULL,            -- "user" | "assistant" | "tool"
    content           TEXT    NOT NULL,
    created_at        TEXT    NOT NULL,            -- ISO8601 UTC: "2026-04-09T15:30:00+00:00"
    infused           INTEGER NOT NULL DEFAULT 0,  -- 0=pending extraction, 1=already processed
    channel           TEXT    NOT NULL DEFAULT '',
    chat_id           TEXT    NOT NULL DEFAULT '',
    tool_calls        TEXT,                        -- NULL except in the tool-call trace
    tool_call_id      TEXT,
    full_ref          TEXT,                        -- reference of a truncated tool result
    full_content      TEXT,                        -- its complete output
    origin            TEXT,                        -- NULL = written by the person (see MessageOrigin)
    client_message_id TEXT,                        -- id given by the client; NULL = none sent
    tool_ok           INTEGER,                     -- 0/1 on `tool` rows; NULL = unknown
    delivery          TEXT                         -- "encolado" | "depositado" on an unread `user` row; NULL = read
);
```

Indexes: `idx_history_agent_channel (agent_id, channel, chat_id, id)`,
`idx_history_uninfused (agent_id, infused)`, `idx_history_channel_chat (channel, chat_id)`
and two partial ones: `idx_history_full_ref (agent_id, full_ref) WHERE full_ref IS NOT NULL` and
the unique `idx_history_client_message (agent_id, channel, chat_id, client_message_id)
WHERE client_message_id IS NOT NULL`.
The same file holds `agent_state` (sticky conversational state per agent/channel/chat),
`conversation_identity` (identity of a conversation, once per conversation) and
`conversation_instructions` (instructions set by a person for that conversation, added to the
system prompt of its turns).

`user` and `assistant` rows are persisted on every non-ephemeral turn; the one exception is a
`__SKIP__` response, which is not stored. `tool` rows (the assistant+tool_calls
↔ tool result trace) are persisted only when `chat_history.persist_tool_calls` is on — see
`persist-tool-calls` and `incremental-persist` in [`migraciones.md`](migraciones.md). For conversational turns
(those that can never end in `__SKIP__`) the trace is written **incrementally**, message by
message as it is produced, so a daemon crash mid-turn does not lose work already narrated;
skip-capable turns (autonomous groups, scheduler, bg-results) keep the post-loop batch. The
`full_ref`/`full_content` keep the COMPLETE output of a tool result that was persisted
truncated; they live and die with the row, so `trim`/`clear` purge them with no extra task.

**Note on `infused`:** gate against reprocessing. A message with
`infused=0` is pending extraction by `ConsolidateMemoryUseCase`;
with `infused=1` it was already processed in a previous run. The UC filters by
`infused=0` (`load_uninfused_by_identity`) when loading, and marks each processed batch
as `infused=1` by row id (`mark_infused_ids`) after persisting its memories. Messages that survive the trim
(`keep_last`) end up with `infused=1`, preventing duplicates in the next
consolidation.

**Trim (after successful consolidation):**
```sql
-- cut = id of the keep_last-th most recent CONVERSATIONAL message of each scope
-- (role user/assistant, tool_calls IS NULL), partitioned by (channel, chat_id)
DELETE FROM history
WHERE agent_id = ?
  AND id < (SELECT cut FROM cuts c WHERE c.channel = history.channel AND c.chat_id = history.chat_id);
```
Counts conversational messages, NOT rows: the tool-call trace never spends the budget (a scope with
less conversation than the budget has no cut and nothing is deleted). Preserves the last N conversational messages per scope (N = resolved `memories.consolidation.keep_last_messages`,
with sentinel `0 → 84`). Transactional: only runs after successful
extraction + persistence.

**Clear (the `/clear` command and conversation deletion — not used by trim):**
```sql
DELETE FROM history WHERE agent_id = ?;
DELETE FROM agent_state WHERE agent_id = ?;
```
Full wipe for the agent (history + its conversational state); with `channel`/`chat_id` it is scoped.

---

## Available CLI Commands

The commands related to these flows; `inaki --help` lists all of them.

| Command | Action |
|---------|--------|
| `inaki` | CLI chat with the default agent |
| `inaki chat --agent dev` | CLI chat with the 'dev' agent |
| `inaki chat --agent list` | Lists the agents of the daemon |
| `inaki daemon` | Service mode (all channels + scheduler) |
| `inaki consolidate` | Consolidates all enabled agents with delay and exits |
| `inaki consolidate --agent dev` | Consolidates only that agent; fails if its consolidation is disabled |
| `inaki inspect "msg"` | Inspects the prompt pipeline (routing + memory) without calling the LLM |
| `inaki reload` | Hot-reload the daemon |
| `/consolidate` (in chat) | Extracts memories and trims the current agent's history |
| `/history` (in chat) | Shows the current history |
| `/clear` (in chat) | Clears the agent's history without extracting memories |
| `/agents` (in chat) | Lists available agents |
| `/inspect <message>` (in chat) | Same as `inaki inspect` |
| `/help` (in chat) | Shows help |
| `/exit` or `/quit` | Exits |

---

## Memory Consolidation Flow

Long-term memory is fed in two ways: manual (`/consolidate` in
chat or `inaki consolidate` via CLI) and automatic (a scheduled task, nightly by default).
Both paths end up invoking the same per-agent use case.

### Builtin Task Reconciliation at Startup

```
HarnessRuntime.startup()
│
└── reconcile_builtins(...)            [scheduler/wiring.py] — consolidate_memory (id 1)
    │
    ├── target_schedule ← global_config.memories.consolidation.schedule
    ├── existing ← repo.get_task(CONSOLIDATE_MEMORY_TASK_ID)  # id=1
    │
    ├── If existing is None:
    │   ├── task ← build_consolidate_memory_task(target_schedule)
    │   └── repo.seed_builtin(task)
    │       └── seed_builtin computes next_run if it comes as None
    │
    └── If existing exists:
        ├── If existing.schedule != target_schedule:
        │   ├── new_schedule ← target_schedule
        │   ├── new_next_run ← next_cron_occurrence(new_schedule, tz, after=now)
        │   │   # tz = user.timezone
        │   └── needs_save = True
        │
        ├── If existing.status == FAILED:
        │   ├── new_status ← PENDING
        │   ├── new_retry_count ← 0
        │   ├── If new_next_run is None or in the past:
        │   │   └── new_next_run ← next_cron_occurrence(...)
        │   └── needs_save = True
        │
        ├── If existing.next_run is None:
        │   ├── new_next_run ← next_cron_occurrence(...)
        │   └── needs_save = True
        │
        └── If needs_save:
            └── repo.save_task(existing.model_copy(update={...}))
```

### Automatic Trigger (nightly)

```
SchedulerService._loop()  [running since startup()]
│
├── next_task ← repo.get_next_due()
│   └── SELECT * WHERE enabled=1 AND status='pending' AND next_run IS NOT NULL
│       ORDER BY next_run ASC LIMIT 1
│
├── If next_task.next_run > now:
│   └── await wake_event.wait(timeout=min(wait_secs, 60))
│
└── If it's time: _execute_task(next_task)
    │
    └── _dispatch_trigger(task)
        │
        └── isinstance(payload, ConsolidateMemoryPayload):
            │
            └── return await dispatch.consolidator.consolidate_all()
                │
                └── ConsolidateAllAgentsUseCase.execute()
                    │
                    ├── For each agent_id in enabled_agents:
                    │   ├── logger.info("Consolidando memoria de '%s'...", agent_id)
                    │   ├── try:
                    │   │   └── await uc.execute()  ← ConsolidateMemoryUseCase
                    │   ├── except ConsolidationError:
                    │   │   └── result.failed[agent_id] = str(exc)
                    │   ├── except Exception:
                    │   │   └── result.failed[agent_id] = "error inesperado: ..."
                    │   └── If not the last: await asyncio.sleep(delay_seconds)
                    │
                    └── return result.format()  ← message with ✓/✗ per agent
```

### Per-agent: `ConsolidateMemoryUseCase.execute()`

```
ConsolidateMemoryUseCase.execute(conversation=None)
│
├── batches ← history.load_uninfused_by_identity(agent_id, ...)
│   # pending rows (infused = 0) grouped by IDENTITY: the stored identity of the
│   # conversation or, without one, the conversation itself (channel, chat_id)
│   └── If empty: return "No hay mensajes nuevos para consolidar."
│       (NO-OP IDEMPOTENT — nothing is touched)
│
├── For each batch (one LLM extraction per identity — unrelated contexts never mix):
│   ├── history_text ← "role [ts]: content" for its user/assistant messages
│   ├── raw_json ← extractor (the sub-agent named in memories.consolidation.agent_id,
│   │   or llm.complete with `_EXTRACTOR_INSTRUCTIONS`)
│   │   └── except → raise ConsolidationError (batch NOT marked, NO trim)
│   ├── facts ← _parse_facts(raw_json), filtered by min_relevance_score
│   ├── For each fact:
│   │   ├── embedding ← embedder.embed_passage(fact.content)
│   │   ├── entry ← MemoryEntry(..., agent_id, channel/chat_id of the IDENTITY)
│   │   └── memory.store(entry)
│   ├── digest.write(channel, chat_id)   ← DigestWriter, shared with the `memory` tool
│   ├── history.mark_infused_ids(agent_id, batch.ids)   ← GATE, inside the loop
│   │   # By row id, not by scope: a message that arrives during the extraction is
│   │   # not among the ids read, so it stays pending instead of being lost.
│   └── sleep(delay_seconds) before the next batch (not after the last)
│
├── If `conversation` was passed (consolidate ONE conversation):
│   └── return — NO trim (the trim is global per agent)
│
└── Otherwise, only if EVERY batch succeeded:
    ├── keep_last ← resolved keep_last_messages
    ├── history.trim(agent_id, keep_last=keep_last)
    │   # counts CONVERSATION (user/assistant), not rows — see "trim" above
    └── return the summary (memories stored, history trimmed)
```

**Transactionality:** if the extraction or the persistence of ONE batch fails, the run
aborts with `ConsolidationError`: earlier batches stay marked (`infused=1`) with their
memories stored; the failed batch and the following ones keep `infused=0` and are retried
on the next run. `history.trim` is NOT called.

**Reprocessing gate:** each batch is marked right after it is processed, BEFORE the
trim. After the trim, the survivors are `infused=1` and the next consolidation ignores
them, processing only NEW messages.

**Idempotency:** running the UC twice in a row is safe — the second run finds no
pending batches and returns without touching anything.

---

## Memory Reconciliation Flow

Memory reconciliation is independent of consolidation and runs as a scheduled builtin task per agent (`reconcile_memory_{agent_id}`, cron from `memories.reconciliation.schedule`, by default weekly: Mondays at 04:00). It requires `memories.reconciliation.enabled: true` in the agent's YAML.

### Builtin Task Reconciliation at Startup

Mirrors the `consolidate_memory` pattern:

```
HarnessRuntime.startup()
│
└── reconcile_builtins(...)            [scheduler/wiring.py] — reconcile_memory (ids 10+)
    │
    ├── Existing builtin reconcile_memory rows are matched to their agent by payload.agent_id
    │   └── Row of an agent that no longer reconciles (or a duplicate) → delete_task
    │
    └── For each agent with memories.reconciliation.enabled = true:
        ├── task_id ← the id of its existing row, else the lowest free id from 10
        ├── target_schedule ← agent_config.memories.reconciliation.schedule
        │
        ├── If the row does not exist:
        │   └── repo.seed_builtin(build_reconcile_memory_task(...))
        │
        └── If it exists → same check pattern as consolidate_memory:
            schedule changed, FAILED status, NULL next_run → save if needed
```

The same call seeds `face_dedup_nightly` (id 2) when photos dedup is configured.

### Automatic Trigger (weekly by default)

```
SchedulerService._loop()
│
└── _dispatch_trigger(task)
    │
    └── isinstance(payload, ReconcileMemoryPayload):
        │
        └── return await dispatch.reconciler.reconcile(payload.agent_id)
            │
            └── ReconcileMemoryUseCase.execute()
```

### Per-agent: `ReconcileMemoryUseCase.execute()`

```
ReconcileMemoryUseCase.execute()
│
├── seeds ← memory.load_unreconciled(agent_id)
│   # SELECT WHERE agent_id = ? AND reconciled = 0 AND deleted = 0, oldest first
│   └── If empty: return "No hay recuerdos nuevos para reconciliar."  (idempotent no-op)
│
├── For each seed not already processed in this run (SEED-BASED mode, best-effort):
│   │
│   ├── neighbors ← memory.search_with_scores(seed.embedding, top_k=top_k,
│   │                 agent_id=agent, channel=seed.channel, chat_id=seed.chat_id)
│   │   # exact distance over the rows that match the filters; (MemoryEntry, score)
│   │
│   ├── Filter: score < similarity_threshold → discard
│   ├── Filter: the seed itself and already processed ids → discard
│   ├── Filter: agent, channel or chat_id ≠ seed's → discard
│   │   (repeated in Python: covers a "global" seed, whose None means "no filter")
│   │
│   ├── cluster = [seed] + filtered neighbors
│   │   └── If there are no neighbors: mark the seed reconciled, continue (no LLM call)
│   │
│   ├── LLM call (llm.complete, or the sub-agent named in
│   │   memories.reconciliation.agent_id) → JSON array of actions:
│   │       [{"action": "merge",      "target_ids": [...], "new_content": "...",
│   │                                 "new_relevance": 0.8, "new_tags": [...]},
│   │        {"action": "supersede",  "target_ids": [...]},
│   │        {"action": "downweight", "target_ids": [...], "new_relevance": 0.3},
│   │        {"action": "keep"}]
│   │   ├── Invalid JSON → no actions
│   │   └── The call raises → log WARNING, mark the seed reconciled, continue
│   │
│   ├── Apply actions (a failing action is logged and the rest still run):
│   │   ├── merge:      memory.store(new entry with reconciled=True)
│   │   │               memory.delete(id) for each target  ← soft-delete
│   │   ├── supersede:  memory.delete(id) for each target  ← soft-delete
│   │   ├── downweight: memory.update(id, relevance=new_relevance)
│   │   └── keep:       no-op
│   │
│   └── memory.mark_reconciled(cluster ids that were not deleted)
│       # NEVER global — only the memories handled in this run
│
└── return a summary: clusters processed, merges, supersedes, downweights
```

**Anti-loop:** entries created by `merge` are born with `reconciled=True`, so they are never
seeds. A later memory with `reconciled=0` can still pull them in as neighbors.

**Best-effort:** unlike consolidation (which is transactional), a cluster failure does not abort
the rest. The seed of a failed cluster is marked reconciled, so it is not retried as a seed;
its neighbors keep their previous state.

**Scope filtering:** `search_with_scores` filters by agent and by the seed's `(channel, chat_id)` before the `top_k` cut, so neighbors from other agents or conversations never take the slots. The use case repeats the filter in Python for the "global" seed (`channel`/`chat_id` = `None`, which the search reads as "no filter").
