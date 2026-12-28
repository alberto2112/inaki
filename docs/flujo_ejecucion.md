# Execution Flow — Inaki v2

## A Conversation Turn, End to End

`RunAgentUseCase` orchestrates a full turn. The phases live as free functions in
`_turn_pipeline.py` (same contract as `_tool_loop.py`: explicit dependencies, no
`self`) and `_execute_turn` chains them:

1. Load history scoped by `(agent_id, channel, chat_id)`
2. `run_semantic_routing()` — if active: embed the input, filter relevant
   tools/skills by cosine similarity, apply sticky TTL (with short-input bypass).
   → [`semantic-routing.md`](semantic-routing.md)
3. `prefetch_knowledge()` — retrieve knowledge chunks reusing the query embedding
   (shared with `inspect()`). → [`knowledge.md`](knowledge.md)
4. Build `AgentContext` and the dynamic system prompt (base + memory digest +
   skills). → [`prompt_builder.md`](prompt_builder.md)
5. `assemble_turn_messages()` — direct `user_input` vs. history-derived coalesced batch
6. Call the LLM via `run_tool_loop()` (below)
7. Persist `user` / `assistant` messages in history, plus the `tool` trace when
   `chat_history.persist_tool_calls` is on — **never** `system` or `tool_result`
8. Return `ChatTurnResult`

### `_tool_loop.run_tool_loop()`

Loops between LLM and tools until `tool_call_max_iterations` (default 5) is
exhausted or the LLM stops calling tools.

- **Circuit breaker:** if the same tool fails `circuit_breaker_threshold`
  consecutive times, the loop is cut.
- **In-flight injection:** between iterations (checkpoint A: before
  `llm.complete`; checkpoint B: after the tool_calls batch) new user messages are
  drained via `history_store.load_user_messages_since(cursor)` — a monotonic rowid
  cursor, immune to the `max_messages` window. When messages are found, the
  iteration counter resets to 0 — at most `_MAX_INFLIGHT_ITER_RESETS` (3) times per turn;
  past that cap the message is still incorporated but the counter keeps running.
- Rows still waiting (`delivery = 'encolado'`) are drained wherever the cursor is, and marked
  read in the same transaction; the sink is told which ones (`messages_taken`).
- Without an in-flight source (`inflight=None`) injection is disabled.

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
3. In a private chat with unknown or ambiguous faces and no caption:
   `IPhotoAnnotator.draw_numbered()` → annotated image to ask who they are
4. `ISceneDescriberPort.describe_image()` → text description of the scene (degrades
   gracefully without a describer)
5. Persist metadata in `IMessageFaceMetadataRepo` (side-table in `history.db`,
   `ON DELETE CASCADE`)
7. Return the combined response (recognitions + description)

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
        │   └── _build_channel_tasks: admin server (uvicorn, create_admin_app) and the
        │       channels' long-running tasks
        │
        ├── asyncio.wait([*tasks, shutdown_task, reload_task], FIRST_COMPLETED)
        │
        └── On shutdown or reload: _stop_channels → harness.shutdown() → cancel tasks → gather
            (reload: bootstrap_fn() re-reads config and assemble() runs again, then repeats;
             a failed re-bootstrap exits with 1 so systemd restarts from disk)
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
    │   └── consolidates only X (ignores memories.consolidation.enabled)
    │
    └── Without --agent:
        └── harness.consolidate_all.execute()
            ├── iterates enabled_agents
            └── for each: uc.execute() + asyncio.sleep(delay_seconds)
```

---

## Dynamic Provider Discovery

### LLMProviderFactory (`inaki/llm/wiring.py`)

```
LLMProviderFactory.create(agent_cfg)
│
├── _load()  [first time only — cached in _registry]
│   ├── pkgutil.iter_modules("inaki/llm/")
│   ├── For each module (except "base"):
│   │   ├── importlib.import_module(...)
│   │   ├── read PROVIDER_NAME from the module
│   │   └── find class inheriting BaseLLMProvider → registry[PROVIDER_NAME] = class
│   └── log "providers disponibles: [anthropic, custom, deepseek, groq, ollama, openai, openrouter]"
│
└── return registry[cfg.llm.provider](cfg.llm)
    # E.g.: registry["openrouter"](llm_config) → OpenRouterProvider instance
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
                    voice (resolve_transcription: the CHANNEL decides), RunAgentUseCase,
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

**Note:** the `delegate` tool is registered in pass 3, once ALL agents exist. On each
delegation it builds an **ephemeral one-shot child resolved against the caller**
(`inaki.agents.wiring.build_ephemeral_child`: inherits the caller's `llm` by default
via the `inherit` primitive, operates with the caller's tools/resources, and narrows the
visible subset with the sub's own `tools.allowed`). The async path resolves the same
way via `one_shot_resolver(caller_id, target_id)`.
See [`arquitectura.md`](arquitectura.md) → delegación con herencia.

**Note:** the background queue is durable. `start()` opens `background_tasks.db`, closes the
orphans left by a crash (`running` → `interrupted`), prunes by age/count (`awaiting_input` only
by age, outside the "last 20" ranking), rehydrates the `delivery_failed` and `awaiting_input` ones
(the latter with their pending question) and sweeps unreferenced `dwss/*` workdirs; `stop()` marks
the live tasks `interrupted` without dispatching and leaves `awaiting_input` untouched. The
bootstrap `on_startup` hook (`background_warnings`, composed with `compose_on_startup`) only
*schedules* one grouped notice per conversation (interrupted tasks and still-unannounced pending
questions together), so channel startup is never blocked by it.

**Note:** delivering a result runs a full parent turn, up to 3 attempts. An attempt that will be
repeated removes its `[bg-N]` row from the history (`discard_input_on_failure`), so at most one copy
remains. If all fail, the task is `delivery_failed` and the user gets a fixed notice on the original
channel, without the LLM; `notified` is set only once that notice is out.

**Pausa y reanudación de un hijo background** (`delegation-resume`). El hijo ya no es
"stateless" de punta a punta: puede pausar UNA vez por tramo con una pregunta.

```
hijo background cierra con {"status":"needs_input","question":"..."}
  └─ cola: snapshot_completo (repara las filas que el cap de 12450 chars acotó, tramo actual)
     └─ _transicionar(awaiting_input)   result = "[bg-N] needs_input: <q>", finished_at = pausa
        └─ dispatch al padre            (notified=True solo si la task SIGUE en esa pausa)

padre / usuario responde → delegate(resume="bg-N", task=<respuesta>)
  └─ queue.resume: reserva SÍNCRONA sobre el dict (not_awaiting / already_resuming /
     transcript_incomplete / no_iterations_left / target_* / unknown_target)
     └─ await store.reabrir_transcript   (verifica seq, extremos y original_chars)
        └─ re-chequeo síncrono → _transicionar(queued, notified=True) → put_nowait
           └─ tramo 2: RunAgentOneShotUseCase.execute(task=<respuesta>,
              historial_previo=<transcript>, max_iterations = fila − usadas, recorder reabierto)
              └─ cierra con success/failed/needs_input → entrega [bg-N] o vuelve a awaiting_input
```

Si el snapshot falla, el store está degradado (`bg-m*`), el recorder quedó incompleto, no queda
presupuesto o la propia transición a `awaiting_input` no se pudo escribir, NO hay pausa: la task termina `delivered` con un `[bg-N] needs_input (NOT resumable)`
que sugiere delegar de nuevo con la respuesta incluida. Un restart con la task en `awaiting_input`
la conserva y rehidrata; un restart con el tramo 2 en `queued`/`running` la deja `interrupted`
(la respuesta viajaba en memoria). El resultado del tramo 2 sale por el `channel/chat_id` originales.

---

## History Format in SQLite

**Database:** `data/history.db` (separate from `data/inaki.db` which uses sqlite-vec)

**`history` table:**

```sql
CREATE TABLE history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id   TEXT    NOT NULL,
    role         TEXT    NOT NULL,     -- "user" | "assistant" | "tool"
    content      TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,     -- ISO8601 UTC: "2026-04-09T15:30:00+00:00"
    infused      INTEGER NOT NULL DEFAULT 0,  -- 0=pending extraction, 1=already processed
    channel      TEXT    NOT NULL DEFAULT '',
    chat_id      TEXT    NOT NULL DEFAULT '',
    tool_calls   TEXT,                 -- NULL except in the tool-call trace
    tool_call_id TEXT,
    full_ref     TEXT,                 -- full output of a truncated tool result
    full_content TEXT,
    origin       TEXT,                 -- NULL = written by the person (see MessageOrigin)
    client_message_id TEXT,            -- id given by the client; NULL = none sent
    tool_ok      INTEGER,              -- 0/1 on `tool` rows; NULL = unknown
    delivery     TEXT                  -- "encolado" | "depositado" on an unread `user` row; NULL = read
);
```

Indexes: `idx_history_agent_channel (agent_id, channel, chat_id, id)`,
`idx_history_uninfused (agent_id, infused)`, `idx_history_channel_chat (channel, chat_id)`
and the partial `idx_history_full_ref (agent_id, full_ref) WHERE full_ref IS NOT NULL`.
The same file holds `agent_state` (sticky conversational state per agent/channel/chat),
`conversation_identity` (identity of a conversation, once per conversation) and
`conversation_instructions` (instructions set by a person for that conversation, added to the
system prompt of its turns).

`user` and `assistant` rows are always persisted. `tool` rows (the assistant+tool_calls
↔ tool result trace) are persisted only when `chat_history.persist_tool_calls` is on — see
`persist-tool-calls` and `incremental-persist` in CLAUDE.md. For conversational turns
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

**Clear (slash `/clear` and `ConsolidateAllAgentsUseCase` — NOT used by trim):**
```sql
DELETE FROM history WHERE agent_id = ?;
DELETE FROM agent_state WHERE agent_id = ?;
```
Full wipe for the agent (history + its conversational state); with `channel`/`chat_id` it is scoped.

---

## Available CLI Commands

| Command | Action |
|---------|--------|
| `inaki` | CLI chat with the default agent |
| `inaki chat --agent dev` | CLI chat with the 'dev' agent |
| `inaki chat --agent list` | Lists all agents |
| `inaki daemon` | Service mode (all channels + scheduler) |
| `inaki consolidate` | Consolidates all enabled agents with delay and exits |
| `inaki consolidate --agent dev` | Consolidates only the specified agent and exits |
| `inaki inspect "msg"` | Inspects the prompt pipeline (routing + memory) without calling the LLM |
| `inaki reload` | Hot-reload the daemon |
| `/consolidate` (in chat) | Extracts memories and archives the current agent's history |
| `/history` (in chat) | Shows the current history |
| `/clear` (in chat) | Clears history without archiving |
| `/agents` (in chat) | Lists available agents |
| `/help` (in chat) | Shows help |
| `/exit` or `/quit` | Exits |

---

## Memory Consolidation Flow

Long-term memory is fed in two ways: manual (`/consolidate` in
chat or `inaki consolidate` via CLI) and automatic (nightly scheduled task).
Both paths end up invoking the same per-agent use case.

### Builtin Task Reconciliation at Startup

```
HarnessRuntime.startup()
│
└── reconcile_builtins(...)            [scheduler/wiring.py] — consolidate_memory (id 1)
    │
    ├── target_schedule ← global_config.memories.consolidation.schedule
    ├── existing ← scheduler_repo.get_task(CONSOLIDATE_MEMORY_TASK_ID)  # id=1
    │
    ├── If existing is None:
    │   ├── task ← build_consolidate_memory_task(target_schedule)
    │   └── scheduler_repo.seed_builtin(task)
    │       └── seed_builtin computes next_run with croniter if it comes as None
    │
    └── If existing exists:
        ├── If existing.schedule != target_schedule:
        │   ├── new_schedule ← target_schedule
        │   ├── new_next_run ← croniter(target_schedule, now).get_next()
        │   └── needs_save = True
        │
        ├── If existing.status == FAILED:
        │   ├── new_status ← PENDING
        │   ├── new_retry_count ← 0
        │   ├── If new_next_run is None or in the past:
        │   │   └── new_next_run ← croniter(new_schedule, now).get_next()
        │   └── needs_save = True
        │
        ├── If existing.next_run is None:
        │   ├── new_next_run ← croniter(new_schedule, now).get_next()
        │   └── needs_save = True
        │
        └── If needs_save:
            └── scheduler_repo.save_task(existing.model_copy(update={...}))
```

### Automatic Trigger (nightly)

```
SchedulerService._loop()  [running since startup()]
│
├── next_task ← repo.get_next_due()
│   └── SELECT * WHERE enabled=1 AND status='pending' ORDER BY next_run ASC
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
                    │   ├── logger.info("Consolidating '%s'...", agent_id)
                    │   ├── try:
                    │   │   └── await uc.execute()  ← ConsolidateMemoryUseCase
                    │   ├── except ConsolidationError:
                    │   │   └── result.failed[agent_id] = str(exc)
                    │   ├── except Exception:
                    │   │   └── result.failed[agent_id] = "unexpected error: ..."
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
│   ├── raw_json ← extractor (the `memory_extractor` sub-agent, or llm.complete with
│   │   `_EXTRACTOR_INSTRUCTIONS`)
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

Memory reconciliation is independent of consolidation and runs as a nightly scheduled builtin task per agent (`reconcile_memory_{agent_id}`, cron from `memories.reconciliation.schedule`). It requires `memories.reconciliation.enabled: true` in the agent's YAML.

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
        │   └── scheduler_repo.seed_builtin(build_reconcile_memory_task(...))
        │
        └── If it exists → same check pattern as consolidate_memory:
            schedule changed, FAILED status, NULL next_run → save if needed
```

The same call seeds `face_dedup_nightly` (id 2) when photos dedup is configured.

### Automatic Trigger (nightly)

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
│   # SELECT WHERE agent_id = ? AND reconciled = 0 AND deleted = 0
│   └── If empty: return "No memories pending reconciliation."  (idempotent no-op)
│
├── For each seed (SEED-BASED mode, best-effort):
│   │
│   ├── neighbors ← memory.search_with_scores(seed.embedding, top_k=top_k,
│   │                 agent_id=agent, channel=seed.channel, chat_id=seed.chat_id)
│   │   # exact distance over the rows that match the filters; (MemoryEntry, score)
│   │
│   ├── Filter: score < similarity_threshold → discard
│   ├── Filter: agent, channel or chat_id ≠ seed's → discard
│   │   (repeated in Python: covers a "global" seed, whose None means "no filter")
│   │
│   ├── cluster ← [seed] + filtered_neighbors
│   │   └── If cluster size == 1: mark seed reconciled, continue (no LLM call needed)
│   │
│   ├── llm.complete(cluster_prompt)
│   │   └── Returns JSON array of actions:
│   │       [{"action": "merge",      "ids": [...], "new_content": "..."},
│   │        {"action": "supersede",  "ids": [...], "winner_id": "..."},
│   │        {"action": "downweight", "id":  "...", "new_relevance": 0.3},
│   │        {"action": "keep",       "id":  "..."}]
│   │
│   ├── Apply actions:
│   │   ├── merge:      memory.store(new_entry, reconciled=True)
│   │   │               memory.delete(old_ids)  ← soft-delete
│   │   ├── supersede:  memory.delete(loser_ids)  ← soft-delete
│   │   ├── downweight: memory.update(id, relevance=new_relevance)
│   │   └── keep:       no-op
│   │
│   ├── memory.mark_reconciled([seed.id, *neighbor_ids])
│   │   # UPDATE SET reconciled = 1 WHERE id IN (...)
│   │   # NEVER global — only the seeds processed in this run
│   │
│   └── except Exception:
│       └── log WARNING and continue to next seed (best-effort per cluster)
│
└── return f"✓ {processed} cluster(s) reconciled."
```

**Anti-loop:** entries created by `merge` are born with `reconciled=True`. They won't appear as seeds in future runs until a new consolidation introduces a neighboring memory with `reconciled=0` — at that point the new entry is the seed, and the merged memory may surface as a neighbor again.

**Best-effort:** unlike consolidation (which is transactional), a cluster failure does not abort the rest. Seeds from a failed cluster remain `reconciled=0` and are retried in the next scheduled run.

**Scope filtering:** `search_with_scores` filters by agent and by the seed's `(channel, chat_id)` before the `top_k` cut, so neighbors from other agents or conversations never take the slots. The use case repeats the filter in Python for the "global" seed (`channel`/`chat_id` = `None`, which the search reads as "no filter").
