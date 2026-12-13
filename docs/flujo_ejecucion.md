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
7. Persist `user` / `assistant` messages in history — **never** `tool` or `tool_result`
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
  iteration counter resets to 0.
- Backward-compatible: `history_store=None` disables injection (legacy mode).

> The invariants this loop must not break (drain at checkpoint C, never reset the
> counter without a ceiling, never replace the tool set mid-turn) are listed in
> `CLAUDE.md` and written up in [`migraciones.md`](migraciones.md) →
> `in-flight-message-injection`.

### `ProcessPhotoUseCase`

1. Download the image from Telegram via `IFileDownloader`
2. `IVisionPort.detect_and_embed()` → list of `FaceDetection`
3. For each face: search `IFaceRegistry` by cosine similarity
4. On the result (MATCHED / AMBIGUOUS / UNKNOWN / IGNORED): enroll, ignore, or ask
   for confirmation
5. `ISceneDescriber.describe()` → text description of the scene
6. Persist metadata in `IMessageFaceMetadataRepo` (side-table in `history.db`,
   `ON DELETE CASCADE`)
7. Return the combined response (recognitions + description)

→ [`face-recognition.md`](face-recognition.md)

---

## System Startup

### CLI Mode (`inaki [chat] [--agent id]`)

```
inaki (cli.py → app)
│
├── _resolve_dirs() → ensure_user_config(config_dir, agents_dir)
│   └── bootstrap + one-shot migrations (idempotent): tool_config → own file,
│       telegram group fields, *.secrets.yaml folded into their main layer
│
├── _bootstrap(config_dir, agents_dir)
│   ├── load_global_config(config_dir)
│   │   ├── _load_yaml_safe("~/.inaki/config/global.yaml")  — credentials included
│   │   └── return GlobalConfig, global_raw
│   │
│   ├── setup_logging(log_level)
│   │
│   └── AgentRegistry(agents_dir, global_raw)
│       ├── scan "~/.inaki/agents/main/*/" and "~/.inaki/agents/sub/*/" — the folder name is the id;
│       │   an id in both, or a leftover agents/*.yaml / agents/sub-agents/, aborts with ConfigError
│       ├── For each agent:
│       │   ├── load_agent_config(id, agents_dir, global_raw)
│       │   │   ├── leer_delta_de_agente: SOUL.md (frontmatter + body = system_prompt)
│       │   │   │   + optional config.yaml
│       │   │   ├── _deep_merge(global_raw, agent_raw)
│       │   │   └── return resolved AgentConfig (2 layers merged)
│       │   └── registry[id] = AgentConfig
│       └── log "N agent(s) loaded"
│
├── ensamblar(global_config, registry) → HarnessRuntime      [inaki/app/assembly.py]
│   ├── 0. shared state: tool config store, scope registry (ONE for all agents), tracer, reloader
│   ├── 1. per agent → _Borrador: llm, embedding + cache, memory, history, skills, tools
│   │       (each module's wiring.py builds its own), knowledge, extensions, voice,
│   │       RunAgentUseCase, RunAgentOneShotUseCase, memory jobs
│   ├── 2. harness: ChannelRouter, LLMDispatcherAdapter (ONE, lock-per-scope),
│   │       BackgroundDelegationQueue, ConsolidateAllAgents, SchedulerBundle,
│   │       photos singletons, telegram file repo
│   ├── 3. cross-wire, with every agent built: delegate (ephemeral child resolved
│   │       against the CALLER), scheduler tool, photos, telegram tools + broadcast,
│   │       memory sub-agents
│   ├── 4. channels: TelegramBot + TelegramChannel per agent with a token
│   └── 5. freeze: AgentRuntime per agent, HarnessRuntime
│
└── cli_runner.run(global_config, registry, agent_id)
    └── asyncio.run(run_cli(app, agent_id))
```

### Daemon Mode (`inaki daemon`)

```
inaki daemon
│
├── _bootstrap(config_dir, agents_dir)      [same as CLI]
│
├── ensamblar(global_config, registry) → HarnessRuntime   [same as CLI]
│
└── asyncio.run(run_daemon(harness, registry))
    │
    ├── harness.startup()
    │   ├── reconciliar_builtins(...)   [see section below; scheduler/wiring.py]
    │   └── scheduler_service.start()
    │       ├── repo.ensure_schema()
    │       ├── _handle_missed_on_startup()
    │       └── create_task(_loop())  ← scheduler main loop
    │
    ├── Register SIGTERM/SIGINT → shutdown_event.set()
    │
    ├── Admin server (única superficie HTTP, ruteo por agent_id):
    │   └── asyncio.create_task(_run_admin_server(harness, admin_cfg))
    │       └── uvicorn.Server(create_admin_app(harness, auth_key, config_web), host, port).serve()
    │
    ├── _start_channels(harness): for each IChannel in harness.channels → await canal.start()
    │   └── TelegramChannel.start(): broadcast bind → Application.initialize/start →
    │       comandos, bot_username, trigger de broadcast, aviso "online" → start_polling
    │       (un canal que falla al arrancar se reporta y no tumba a los demás)
    │
    ├── asyncio.wait([*tasks, shutdown_task, reload_task], FIRST_COMPLETED)
    │
    └── On shutdown or reload: _stop_channels → harness.shutdown() → cancel tasks → gather → log
        (reload: bootstrap_fn() re-reads config and ensamblar() again, then repeats)
```

### One-shot Consolidation Mode (`inaki consolidate [--agent id]`)

```
inaki consolidate
│
├── _bootstrap(config_dir, agents_dir)
├── ensamblar(global_config, registry)     ← does NOT start scheduler or channels
│
└── _run_consolidate(global_config, registry, agent)
    │
    ├── With --agent X:
    │   ├── runtime = harness.get_agent("X")
    │   ├── await runtime.consolidate_memory.execute()
    │   │   └── consolidates only X (ignores memories.consolidation.enabled)
    │   └── print(f"X: {result}")
    │
    └── Without --agent:
        └── await harness.consolidate_all.execute()
            ├── iterates enabled_agents
            ├── for each: await uc.execute() + asyncio.sleep(delay_seconds)
            └── print(summary with ✓/✗ per agent)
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
│   └── log "available providers: [openrouter, ollama, openai, groq]"
│
└── return registry[cfg.llm.provider](cfg.llm)
    # E.g.: registry["openrouter"](llm_config) → OpenRouterProvider instance
```

Same mechanism for `EmbeddingProviderFactory` pointing to `inaki/embedding/`.

---

## Assembly (`inaki/app/assembly.py`)

`ensamblar(global_config, registry, config_dir)` is the composition root: it decides
the ORDER and hands each module what it needs from another. It does not know how
anything is built — that lives in each module's `wiring.py` (`memory`, `knowledge`,
`tools`, `config`, `perception`, `scheduler`, `agents`, `channels/telegram`) — it knows
when and with what. Five explicit passes:

```
0. shared state     tool config store, scope registry, tracer, reloader,
                    late-binding registries (agents, bots, outbounds)
1. per agent        _construir_agente(cfg) → _Borrador (private, mutable draft)
                    embedding + cache, llm, memory repo, history, skills, ToolRegistry,
                    builtin tools (knowledge, memory, files/web, config),
                    extensions (tools + skills + knowledge sources),
                    voice (resolver_transcripcion: the CHANNEL decides), RunAgentUseCase,
                    RunAgentOneShotUseCase, ConversationHistory (record/get/clear without
                    a turn), memory jobs (consolidate / reconcile)
2. harness          ChannelRouter, LLMDispatcherAdapter, BackgroundDelegationQueue,
                    ConsolidateAllAgents, SchedulerBundle, photos singletons,
                    telegram file repo
3. cross-wire       _wire_delegation, _wire_scheduler, _wire_broadcast, _wire_photos,
                    _wire_telegram_tools, _wire_memory_sub_agents — register tools on the
                    draft's objects; the runtime never sees the mutation
4. channels         TelegramBot + TelegramChannel per agent with a token
5. freeze           AgentRuntime per agent, HarnessRuntime — immutable dataclasses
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
    role       TEXT    NOT NULL,       -- "user" | "assistant"
    content    TEXT    NOT NULL,
    created_at TEXT    NOT NULL,       -- ISO8601 UTC: "2026-04-09T15:30:00+00:00"
    archived   INTEGER NOT NULL DEFAULT 0,  -- LEGACY, always 0 (see note)
    infused    INTEGER NOT NULL DEFAULT 0   -- 0=pending extraction, 1=already processed
);
```

`user` and `assistant` rows are always persisted. `tool` rows (the assistant+tool_calls
↔ tool result trace) are persisted only when `chat_history.persist_tool_calls` is on — see
`persist-tool-calls` and `incremental-persist` in CLAUDE.md. For conversational turns
(those that can never end in `__SKIP__`) the trace is written **incrementally**, message by
message as it is produced, so a daemon crash mid-turn does not lose work already narrated;
skip-capable turns (autonomous groups, scheduler, bg-results) keep the post-loop batch. The
schema also carries `channel`, `chat_id`, `tool_calls`, and `tool_call_id` columns not shown
in the simplified DDL above.

**Note on `archived`:** this column is legacy. In previous versions it was
used for a soft-delete (archive → clear). The new flow uses `trim` (pure DELETE
with `NOT IN (SELECT ... LIMIT N)`), so no query in
`SQLiteHistoryStore` reads or writes `archived` — it always stays at 0. The
column is kept in `CREATE TABLE IF NOT EXISTS` for compatibility with
existing DBs.

**Note on `infused`:** gate against reprocessing. A message with
`infused=0` is pending extraction by `ConsolidateMemoryUseCase`;
with `infused=1` it was already processed in a previous run. The UC filters by
`infused=0` (`load_uninfused`) when loading, and marks all as `infused=1`
after persisting memories. Messages that survive the trim
(`keep_last`) end up with `infused=1`, preventing duplicates in the next
consolidation. Pre-existing DBs are migrated automatically via `ALTER TABLE
ADD COLUMN` + `UPDATE ... SET infused = 1` on the first `_ensure_schema`.

**Trim (after successful consolidation):**
```sql
DELETE FROM history
WHERE agent_id = ?
  AND id NOT IN (
    SELECT id FROM history
    WHERE agent_id = ?
    ORDER BY id DESC
    LIMIT ?
  );
```
Preserves the last N messages for the agent (N = resolved `memories.consolidation.keep_last_messages`,
with sentinel `0 → 84`). Transactional: only runs after successful
extraction + persistence.

**Clear (slash `/clear` and `ConsolidateAllAgentsUseCase` — NOT used by trim):**
```sql
DELETE FROM history WHERE agent_id = ?;
```
Full wipe for the agent.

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
└── reconciliar_builtins(...)          [scheduler/wiring.py] — consolidate_memory (id 1)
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
├── next_task ← repo.get_next_due(now)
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
ConsolidateMemoryUseCase.execute()
│
├── messages ← history.load_uninfused(agent_id)
│   # SELECT WHERE agent_id = ? AND infused = 0 ORDER BY id ASC
│   └── If empty: return "No new messages to consolidate."
│       (NO-OP IDEMPOTENT — nothing is touched)
│
├── history_text ← "role [ts]: content" format for each message
├── prompt ← _EXTRACTOR_PROMPT_TEMPLATE.format(history=history_text)
│
├── raw_json ← llm.complete(messages=[], system_prompt=prompt)
│   └── except → raise ConsolidationError (NO mark, NO trim)
│
├── facts ← _parse_facts(raw_json)
│   └── except → raise ConsolidationError (NO mark, NO trim)
│
├── Filter by min_relevance_score:
│   └── facts ← [f for f in facts if f.relevance >= threshold]
│
├── For each filtered fact:
│   ├── embedding ← embedder.embed_passage(fact.content)
│   ├── entry ← MemoryEntry(..., agent_id=self._agent_id)  # attribution
│   ├── memory.store(entry)
│   └── except → raise ConsolidationError (NO mark, NO trim, partial rollback)
│
├── history.mark_infused(agent_id)   ← GATE
│   # UPDATE SET infused = 1 WHERE agent_id = ? AND infused = 0
│   # Closes the gate BEFORE the trim: messages that survive the trim
│   # (keep_last) end up marked, the next run won't reprocess them.
│   └── except → raise ConsolidationError (NO trim)
│
├── _write_digest()  ← best-effort, does not abort on failure
│   └── memory.get_recent(digest_size) → markdown → disk
│
└── If everything OK:
    ├── keep_last ← memory_cfg.resolved_keep_last_messages()  # 0 → 84
    ├── history.trim(agent_id, keep_last=keep_last)
    │   # DELETE WHERE id NOT IN (SELECT id ... LIMIT keep_last)
    │   # Preserves the last N messages (all with infused=1) as
    │   # immediate context for the next turn
    └── return f"✓ {stored} memory(ies) extracted. History trimmed (last {keep_last} messages preserved)."
```

**Transactionality:** if any step in the LLM call, parsing, embedding,
persistence, or `mark_infused` fails, `history.trim` is NOT called. The
history remains intact and the next run retries the same content.

**Reprocessing gate:** `mark_infused` is called BEFORE `trim` to
close the gate while the messages still exist. After the trim, the N
survivors end up as `infused=1` and the next consolidation ignores
them (via `load_uninfused`), processing only NEW messages added
between consolidation runs.

**Idempotency:** running the UC twice in a row is safe — the second
run sees `load_uninfused → []` and returns without touching anything.

---

## Memory Reconciliation Flow

Memory reconciliation is independent of consolidation and runs as a nightly scheduled builtin task per agent (`reconcile_memory_{agent_id}`, cron from `memories.reconciliation.schedule`). It requires `memories.reconciliation.enabled: true` in the agent's YAML.

### Builtin Task Reconciliation at Startup

Mirrors the `consolidate_memory` pattern:

```
HarnessRuntime.startup()
│
└── reconciliar_builtins(...)          [scheduler/wiring.py] — reconcile_memory (ids 10+)
    │
    ├── For each agent with memories.reconciliation.enabled = true:
    │   ├── target_schedule ← agent_config.memories.reconciliation.schedule
    │   ├── task_name ← f"reconcile_memory_{agent_id}"
    │   ├── existing ← scheduler_repo.get_task_by_name(task_name)
    │   │
    │   ├── If existing is None:
    │   │   └── scheduler_repo.seed_builtin(build_reconcile_memory_task(agent_id, target_schedule))
    │   │
    │   └── If existing exists → same check pattern as consolidate_memory:
    │       schedule changed, FAILED status, NULL next_run → save if needed
    │
    └── For each agent with memories.reconciliation.enabled = false:
        └── If task exists in DB → disable it (does NOT delete)
```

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
