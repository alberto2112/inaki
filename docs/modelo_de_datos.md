# Data Model — Inaki

Domain entities are **Pydantic BaseModel**. Most live in `inaki/kernel/domain/`; the exceptions
are `Message`/`Role`/`MessageOrigin`/`MessageDelivery` (`inaki/shared/message.py`, shared with the channels),
`ScheduledTask` and its payloads (`inaki/scheduler/domain/task.py`, owned by the scheduler
module) and `ToolResult` (`inaki/kernel/ports/tool_port.py`, next to the port that returns it).
The kernel never imports a feature module of `inaki/`, the composition root, or infrastructure libraries.

---

## Entities

### `Message` — `inaki/shared/message.py`

Conversation unit. History is a `list[Message]`.

```python
class Role(str, Enum):
    USER      = "user"
    ASSISTANT = "assistant"
    SYSTEM    = "system"
    TOOL      = "tool"
    TOOL_RESULT = "tool_result"

class MessageOrigin(str, Enum):
    SCHEDULER  = "scheduler"    # prompt of an `agent_send` scheduled task
    BACKGROUND = "background"   # `[bg-N]` result of a background delegation

class MessageDelivery(str, Enum):   # a stored `user` message the agent has not read yet
    QUEUED    = "encolado"      # waits for the live turn to drain it; can be withdrawn
    DEPOSITED = "depositado"    # stored without a turn; the next turn reads it

class Message(BaseModel):
    role: Role
    content: str
    timestamp: datetime | None = None   # UTC; assigned by SQLiteHistoryStore in append()
    # Tool-call protocol — only in the tool loop's working_messages:
    tool_calls: list[dict] | None = None     # assistant message with tool calls
    tool_call_id: str | None = None          # tool result linked to a tool call
    thinking: str | None = None              # LLM reasoning chain; never persisted
    provider_content: dict | None = None     # opaque raw assistant content (e.g. Anthropic
                                             # thinking blocks + signature); never persisted
    # Scope when the message comes from history:
    channel: str | None = None
    chat_id: str | None = None
    origin: MessageOrigin | None = None      # None = the person wrote it
    client_message_id: str | None = None     # id the client gave it before sending (gateway)
    tool_ok: bool | None = None              # whether the tool succeeded (`tool` rows); None = unknown
    delivery: MessageDelivery | None = None  # None = already read
    row_id: int | None = None                # only on what the drain / take_waiting return
```

> **Critical rule:** the history persisted in SQLite holds `USER`, `ASSISTANT` and `TOOL`
> (`_PERSISTED_ROLES` in `SQLiteHistoryStore`); `SYSTEM` and `TOOL_RESULT` never touch the DB.
> `TOOL` rows (the assistant+tool_calls ↔ tool result trace) are persisted only with
> `chat_history.persist_tool_calls`. `thinking` and `provider_content` live only during the
> tool loop and are discarded at its end. `origin` is persisted: it marks the `user` rows the
> person did not write (scheduler prompt, `[bg-N]`); the kernel only records it and each channel
> decides what to show, while the LLM still sees them as context.
> `timestamp` is mutated in `append()` if `None`, assigning `datetime.now(UTC)`. It flows through to `MemoryEntry.created_at` during consolidation.

#### History SQLite schema

`data/history.db`, `inaki/memory/adapters/sqlite_history_store.py`:
```sql
CREATE TABLE history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id     TEXT    NOT NULL,
    role         TEXT    NOT NULL,             -- "user" | "assistant" | "tool"
    content      TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,             -- ISO8601 UTC
    infused      INTEGER NOT NULL DEFAULT 0,   -- 0=pending consolidation, 1=already processed
    channel      TEXT    NOT NULL DEFAULT '',  -- channel type ("telegram", "cli", ...)
    chat_id      TEXT    NOT NULL DEFAULT '',  -- channel-specific conversation id
    tool_calls   TEXT,                         -- NULL except in the tool-call trace
    tool_call_id TEXT,
    full_ref     TEXT,                         -- full output of a truncated tool result
    full_content TEXT,
    origin       TEXT,                         -- MessageOrigin; NULL = written by the person
    client_message_id TEXT,                    -- id given by the client; NULL = none sent
    tool_ok      INTEGER,                      -- 0/1 on `tool` rows; NULL = unknown (older rows)
    delivery     TEXT                          -- "encolado" | "depositado"; NULL = already read
);
CREATE INDEX idx_history_agent_channel ON history(agent_id, channel, chat_id, id);
CREATE INDEX idx_history_uninfused     ON history(agent_id, infused);
CREATE INDEX idx_history_channel_chat  ON history(channel, chat_id);
CREATE INDEX idx_history_full_ref      ON history(agent_id, full_ref) WHERE full_ref IS NOT NULL;
CREATE UNIQUE INDEX idx_history_client_message
    ON history(agent_id, channel, chat_id, client_message_id) WHERE client_message_id IS NOT NULL;
```

The same file holds three tables with PK `(agent_id, channel, chat_id)`: `agent_state` (sticky
conversational state), `conversation_identity` (identity of a conversation, stored once per
conversation, not per row) and `conversation_instructions` (instructions a person set for that
conversation). `clear()` keeps the last two.

History is **scoped by `(agent_id, channel, chat_id)`** — Telegram groups, private chats and CLI are completely isolated. `clear()` performs a hard-delete for the scope. `trim()` (post-consolidation) keeps the last N CONVERSATIONAL messages per scope (the tool-call trace does not spend the budget). `infused` gates re-extraction in consolidation. `load()` skips rows still queued (`delivery = 'encolado'`). Separate database from `data/inaki.db` to avoid interfering with the `sqlite-vec` extension.

---

### `MemoryEntry` — `inaki/kernel/domain/memory.py`

Long-term memory entry extracted by `ConsolidateMemoryUseCase`.

```python
class MemoryEntry(BaseModel):
    id: str               # Auto-generated UUID
    content: str          # Memory text ("Likes Python")
    embedding: list[float] # 384d vector generated with embed_passage()
    relevance: float      # 0.0–1.0, estimated by the LLM extractor
    tags: list[str] = []  # Semantic tags ["tech", "preferences"]
    created_at: datetime  # UTC — comes from the original message timestamp, not from when consolidation ran
    agent_id: str | None = None   # Scoped per agent
    channel: str | None = None    # Scope: channel of origin (e.g. "telegram", "cli")
    chat_id: str | None = None    # Scope: chat_id of origin; NULL = pre-migration global
    deleted: bool = False         # Soft-delete (reversible); stored as INTEGER 0/1
    reconciled: bool = False      # Already went through reconciliation; stored as INTEGER 0/1
```

> Memory is **scoped** by `(agent_id, channel, chat_id)`. `get_recent()` and `search_with_scores()` take those three as optional filters (`None` = no filter on that field); the similarity search applies them before the `top_k` cut. Entries with `channel=NULL, chat_id=NULL` are globals: a read without identity (scheduler, `[bg-N]`) sees them along with the rest of the agent. `get_recent()` and `search_with_scores()` always filter `deleted=0`. `reconciled=false` (column `0`) marks entries pending reconciliation; entries created by a `merge` action are born with `reconciled=1` to prevent re-processing until new neighbors appear.
> `created_at` reflects when the fact occurred in conversation — the LLM extractor includes it in the JSON as a `timestamp` field.

#### Memory SQLite schema

`data/inaki.db`, `inaki/memory/adapters/sqlite_memory_repo.py`:
```sql
CREATE TABLE memories (
    id         TEXT PRIMARY KEY,
    content    TEXT NOT NULL,
    relevance  REAL NOT NULL,
    tags       TEXT NOT NULL,     -- Serialized JSON array
    created_at TEXT NOT NULL,     -- ISO 8601
    agent_id   TEXT,              -- Scoped per agent
    channel    TEXT,              -- Scope: channel of origin; NULL = pre-migration global
    chat_id    TEXT,              -- Scope: chat_id of origin; NULL = pre-migration global
    deleted    INTEGER NOT NULL DEFAULT 0,  -- Soft-delete: 0=active, 1=deleted (bool in the entity)
    reconciled INTEGER NOT NULL DEFAULT 0   -- 0=pending reconciliation, 1=already processed (bool in the entity)
);

CREATE INDEX idx_memories_scope
    ON memories(agent_id, channel, chat_id, created_at DESC)
    WHERE deleted = 0;  -- partial index over active entries only

CREATE INDEX idx_memories_unreconciled
    ON memories(agent_id, channel, chat_id, created_at ASC)
    WHERE reconciled = 0 AND deleted = 0;  -- partial index for reconciliation seed lookup

CREATE VIRTUAL TABLE memory_embeddings USING vec0(
    id        TEXT PRIMARY KEY,
    embedding FLOAT[384]          -- sqlite-vec KNN
);
```

---

### `Skill` — `inaki/kernel/domain/skill.py`

Specialized capability or knowledge loaded from a YAML file declared by an extension.

```python
class Skill(BaseModel):
    id: str
    name: str
    description: str
    instructions: str = ""   # Detailed instructions for the LLM
    tags: list[str] = []

class SkillResult(BaseModel):
    skill_id: str
    applied: bool
    notes: str = ""
```

There is no core `skills/*.yaml` directory: skills come from extension manifests. A
`manifest.py` lists the YAML paths (relative to the extension folder) in its `SKILLS` list;
`inaki/extensions/loader.py` resolves them and skips (with a warning) any file that does not
exist. A skill file carries the fields of `Skill`:
```yaml
id: "web_search"
name: "Búsqueda Web"
description: "Busca información actualizada en internet"
instructions: |
  Cuando el usuario pregunte sobre eventos actuales...
tags:
  - "búsqueda"
  - "internet"
```

---

### `BackgroundTask` — `inaki/kernel/domain/background_task.py`

A `delegate` delegation. Its id is `bg-{rowid}`, starting at `bg-1000`; `bg-m{N}`
marks one that was not persisted (the store was down) and lives only in the process.

It has nine statuses:

- **Live:** `queued`, `running`, `delivering`, `delivery_failed` (the result is kept and the task
  can be cancelled) and `awaiting_input` (the child **paused** with a `needs_input` question; it
  survives a restart and is resumed on the same row with `delegate(resume="bg-N")`).
- **Finished:** `delivered`, `cancelled`, `dismissed` and `interrupted` (cut off by a restart;
  still shown until the agent has been told).

The entity keeps `result`, `result_status`, `result_parse_error`, `failure` (`DelegationFailure`,
whose kind is `timeout` / `max_iterations` / `exception` / `unknown_target` / `interrupted`, with
the last step, the unpaired tool call and `resumable`), `iterations_used`, `resume_count`,
`forced_resumes`, `stalled_resumes`, `notified`, `transcript_incomplete`,
`workdir` (absolute path; `None` only in rows older than 2027-01-02), `input_files` (basenames) and
`grant_parent_workspace` (the parent lent its workspace to the child's file tools). `question` is the pending
question; it lives only in memory (not a column) and is recovered from the last transcript message
on rehydration.

Supporting models:

| Model | Role |
|-------|------|
| `BackgroundTaskView` | What goes into the prompt; adds `question_preview` (≤ 120 chars) and `resumable`, both only for `awaiting_input` |
| `EnqueuedTask` | Returned by `enqueue`: `task_id`, `workdir`, `input_files` |
| `ChildReach` | What the child's file tools reach: its `workdir` and, if lent, the parent's workspace |
| `CancelOutcome` | Returned by `cancel` |
| `ResumeOutcome` | Returned by `IBackgroundDelegationQueue.resume`: an `outcome` (`resumed`, `not_found`, `not_awaiting`, `already_resuming`, `transcript_incomplete`, `resume_limit_reached`, `no_progress`, `target_mismatch`, `target_not_allowed`, `unknown_target`, `unavailable`) plus `task_id`, `status`, `target_agent_id`, `iterations` (budget of the new run) and `detail` |
| `TaskInspection` | Returned by `inspect`, including `persisted` |
| `TranscriptEntry` | One step of the child |
| `WorkdirState` / `WorkdirEntry` | Shallow listing of the workdir, capped at 20 entries |
| `InputFilesRejected` | Exception raised when `enqueue` rejects `input_files` (7 reasons) |
| `WorkdirUnavailable` | Exception raised when the working directory cannot be created; nothing is queued |

`DelegationResult` (`delegation_result.py`, the JSON block that closes the child) has
`question: str | None`, and its `status` accepts `needs_input` besides `success`/`failed`.
Persistence is `background_tasks.db` (tables `bg_tasks`, `bg_task_messages`), harness-global tier.
See `bg-delegation-transcript` in [`migraciones.md`](migraciones.md).

### `ScheduledTask` — `inaki/scheduler/domain/task.py`

Task scheduled for future or periodic execution. What it does when it fires lives in a
typed `trigger_payload`, not in a free `prompt`.

```python
class TaskKind(str, Enum):
    RECURRENT = "recurrent"   # cron expression
    ONESHOT   = "oneshot"     # ISO datetime

class TriggerType(str, Enum):
    CHANNEL_SEND, AGENT_SEND, SHELL_EXEC, CONSOLIDATE_MEMORY, RECONCILE_MEMORY, WEBHOOK

class TaskStatus(str, Enum):   # runtime state; orthogonal to `enabled` (user intent)
    PENDING, RUNNING, COMPLETED, FAILED, MISSED

class ScheduledTask(BaseModel):
    id: int = 0                       # 0 = unassigned; the repo assigns it on save
                                      # (ids < USER_TASK_ID_START=100 are protected builtins)
    name: str
    description: str = ""
    task_kind: TaskKind
    trigger_type: TriggerType
    trigger_payload: TriggerPayload   # discriminated union by `type`, one payload per TriggerType
    schedule: str                     # cron expr if recurrent, ISO datetime if oneshot
    enabled: bool = True
    executions_remaining: int | None = None   # recurrent only: None = infinite
    status: TaskStatus = PENDING
    created_by: str = ""              # agent_id that created it; "" = CLI/unknown
    retry_count: int = 0
    log_enabled: bool = True
    created_at: datetime
    last_run: datetime | None = None
    next_run: datetime | None = None
```

`trigger_type` and `trigger_payload.type` are the same datum: a validator rejects the entity
if they diverge. The payloads are `ChannelSendPayload`, `AgentSendPayload`, `ShellExecPayload`,
`ConsolidateMemoryPayload`, `ReconcileMemoryPayload` and `WebhookPayload`. `next_run` is always
computed through `inaki/scheduler/domain/cron.py::next_cron_occurrence()`. The full contract is in
[`scheduler-spec.md`](scheduler-spec.md).

---

## Value Objects (`inaki/kernel/domain/`)

### `Embedding` — `embedding.py`

```python
class Embedding(BaseModel):
    vector: list[float]   # 384 dimensions for e5-small
    model: str            # "e5_onnx" or another provider
```

---

### `AgentContext` — `agent_context.py`

Per-turn context state. Not persisted — built fresh on each `execute()`.

```python
class AgentContext(BaseModel):
    agent_id: str
    user_context: str = ""          # Per-entity context (hot memory, channel instructions)
    memory_digest: str = ""         # Memory digest; brings its own "# Recuerdos sobre el usuario" header
    skills: list[Skill] = []        # Retrieved via cosine similarity
    timezone: str | None = None
    workspace_root: str | None = None          # {{WORKSPACE}}
    channel: str | None = None                 # {{CHANNEL.NAME}}
    chat_id: str | None = None                 # {{CHANNEL.CHATID}}
    context_id: str | None = None              # {{CHANNEL.CONTEXTID}}
    hot_file: str | None = None                # {{MEMORY.HOT_FILE}}
    sender_name: str | None = None             # {{CHANNEL.SENDER}} and the username /
    sender_username: str | None = None         #   first_name / last_name variants
    sender_first_name: str | None = None
    sender_last_name: str | None = None
    knowledge_chunks: list[KnowledgeChunk] = []   # Retrieved by KnowledgeOrchestrator

    def build_system_prompt(self, base_prompt: str, extra_sections: list[str] | None = None) -> str: ...
```

`build_system_prompt` concatenates, in this order: `base_prompt`, `user_context`, `memory_digest`,
`## Skills disponibles:` (one `### <name>` block per skill with description and instructions),
`## Relevant Knowledge` (chunks grouped by `source_id`, each as `- [score] content`) and the
`extra_sections`; then it resolves the `{{...}}` variables (`WORKSPACE`, `TIMEZONE`, `DATETIME`,
`DATE`, `TIME`, `WEEKDAY[_NUMBER]`, `CHANNEL.*`, `MEMORY.HOT_FILE`). A variable whose value is
unknown stays literal. See [`prompt_builder.md`](prompt_builder.md).

---

## Error Hierarchy (`inaki/shared/errors.py`)

```
InakiError
├── AgentNotFoundError, AgentAlreadyExistsError, InvalidReferenceError
├── ConfigError                      # invalid config; carries an actionable message
├── LLMError, EmbeddingError, ToolError, HistoryError
├── ConsolidationError               # history guaranteed intact
├── ToolLoopMaxIterationsError       # carries the last response
├── TranscriptionError               # + TranscriptionFileTooLargeError, UnknownTranscriptionProviderError
├── KnowledgeConfigError, KnowledgeError
├── SchedulerError                   # BuiltinTaskProtectedError, InvalidTriggerTypeError,
│                                    # InvalidScheduleError, TaskNotFoundError, TooManyActiveTasksError
├── VisionError                      # UnknownVisionProviderError
├── SceneDescriptionError            # UnknownSceneProviderError
├── FaceRegistryError                # EmbeddingDimensionMismatchError
├── DaemonError                      # DaemonNotRunningError, DaemonTimeoutError, DaemonClientError
│                                    #   (UnknownAgentError, DaemonAuthError)
├── IdentityError                    # InvalidTokenError, RedemptionsExhaustedError,
│                                    # UserAlreadyExistsError, UserNotFoundError
├── BackupError                      # BackupInProgressError, BackupCancelledError
└── AvatarError                      # InvalidAvatarImageError, AvatarTooLargeError
```

This is the map of families, not an inventory: `inaki/shared/errors.py` is the source.

---

## Ports (`inaki/kernel/ports/`)

Ports are contracts that the kernel defines and adapters implement: abstract base classes, or
structural `Protocol`s for `IEmbeddingProvider` and `IMemoryRepository`.

> **The authoritative list is the directory itself** — `inaki/kernel/ports/` (one file per port:
> `llm_port`, `memory_port`, `embedding_port`, `embedding_cache_port`, `tool_port`, `skill_port`,
> `history_port`, `scope_registry_port`, `knowledge_port`, `channel_port`, `identity_port`,
> `tool_config_port`, `turn_tracer_port`, `llm_dispatcher_port`, `background_delegation_port`,
> `delegation_transcript_port`, `agent_avatar_port`), each with its docstrings.
> Ports that belong to a feature module live in that module's `ports/` (scheduler, perception).
> The table below is an orientation map of the ones you meet first, not an inventory: a
> hand-maintained copy of every signature rots, and this one did.

### Outbound (what the application needs from the outside)

| Port | File | Main Methods |
|------|------|--------------|
| `ILLMProvider` | `llm_port.py` | `complete(messages, system_prompt, tools?)`, `stream(messages, system_prompt)` |
| `IMemoryRepository` | `memory_port.py` | `store`, `search_with_scores`, `get_recent`, `delete`, `update`, `load_unreconciled`, `mark_reconciled`, `get_by_id`, `list_scopes`, `relabel_scope` |
| `IEmbeddingProvider` | `embedding_port.py` | `embed_query(text)`, `embed_passage(text)` |
| `ITool` / `IToolExecutor` | `tool_port.py` | `ITool.execute(**kwargs) -> ToolResult`; `IToolExecutor.execute(tool_name, args, *, operator) -> ToolResult` (the executor enforces `requires_operator`), `get_schemas_relevant(...)`, `unavailable_names()`, `resolve_name(tool_name)` (alias → real name) |
| `ISkillRepository` | `skill_port.py` | `list_all`, `retrieve`, `retrieve_with_scores` |
| `IHistoryStore` | `history_port.py` | Scoped by `(agent_id, channel, chat_id)`: `append`, `load`, `load_full`, `clear`, `trim`, `search`, `update_content`, `retention_horizon`, `load_uninfused_by_identity`, `count_uninfused`, `mark_infused_ids`, `load_state`, `save_state` — plus the in-flight drainage pair `last_row_id` / `load_user_messages_since`, and `get_tool_output` (full output of a truncated tool result, archived via `append(..., full_output=ToolOutputArchive)`), `find_client_message` (row of a message the client already sent) and the delivery queue (`take_waiting`, `withdraw_queued`, `enrich_queued`, `last_queued_id`) |
| `IScopeRegistry` | `scope_registry_port.py` | `try_mark_busy`, `mark_idle`, `request_cancel`, `is_cancel_requested`, `wait_cancel` |
| `IVisionPort` | `inaki/perception/ports/vision.py` | `detect_and_embed(image_bytes) -> list[FaceDetection]` |

`Scope = tuple[str, str, str]` — `(agent_id, channel, chat_id)`. `IScopeRegistry` is
implemented with `asyncio.Lock` in `InMemoryScopeRegistryAdapter` (`inaki/agents/scope_registry.py`); a single instance
is shared across all agents (scopes are disjoint by `agent_id`).

`IVisionPort` is implemented by `InsightFaceVisionAdapter` (`inaki/perception/adapters/vision/insightface_adapter.py`); the model is **lazily** loaded
on the first call and uses ~400 MB of RAM.

### Inbound (what a module exposes to the outside)

The kernel has no inbound-port directory: a channel drives a turn through the use cases of
`inaki/kernel/` (`RunAgentUseCase`, `RunAgentOneShotUseCase`) built in `inaki/app/assembly.py`.
The ports a feature module exposes live in that module:

| Port | File | Methods |
|------|------|---------|
| `ISchedulerUseCase` | `inaki/scheduler/ports/use_case.py` | Task CRUD: `create_task`, `get_task`, `list_tasks`, `update_task`, `delete_task`, `enable_task`, `disable_task`, `list_logs`, `get_log` |
| `IManualTaskRunner` | `inaki/scheduler/ports/use_case.py` | `run_task_now(task_id) -> ManualRunResult` — segregated from the CRUD (ISP): running a task needs the dispatch engine, implemented by `SchedulerService` |

---

## `ToolResult` — tool execution result (`inaki/kernel/ports/tool_port.py`)

```python
class ToolResult(BaseModel):
    tool_name: str
    output: str      # Verbatim output from the tool
    success: bool
    error: str | None = None
    retryable: bool = True   # False = retrying the same call cannot succeed
```

---

## Relationships Between Models

```
AgentConfig ──────────────────► AgentRuntime (built by inaki/app/assembly.py)
    │                               │
    ├── LLMConfig ──────────────► ILLMProvider
    ├── EmbeddingConfig ─────────► IEmbeddingProvider
    ├── MemoriesConfig ──────────► IMemoryRepository
    ├── ChatHistoryConfig ───────► IHistoryStore
    ├── ToolsConfig ─────────────► IToolExecutor
    ├── SkillsConfig ────────────► ISkillRepository
    └── channels: dict ──────────► IChannel, only if `enabled` (is_channel_active)

AgentRuntime
    ├── history: ConversationHistory (record/get/clear without running a turn)
    ├── run_agent: RunAgentUseCase
    │       └── produce AgentContext (ephemeral, per-turn)
    │               └── build_system_prompt(base) → str
    └── consolidate_memory: ConsolidateMemoryUseCase
            └── produce MemoryEntry[] → stored in IMemoryRepository
```
