# Scheduler — Technical Specification

## Table of Contents

1. [Purpose and architecture](#1-purpose-and-architecture)
2. [Use cases](#2-use-cases)
3. [Execution flow](#3-execution-flow)
4. [CLI commands](#4-cli-commands)
5. [Trigger types](#5-trigger-types)
6. [Action types (TaskKind)](#6-action-types-taskkind)
7. [Domain models](#7-domain-models)
8. [Configuration](#8-configuration)
9. [Builtin tasks](#9-builtin-tasks)
10. [Error handling](#10-error-handling)
11. [SQLite schema](#11-sqlite-schema)
12. [Layer architecture](#12-layer-architecture)

---

## 1. Purpose and architecture

The scheduler is a background task execution engine that runs continuously within the daemon's lifecycle. It provides:

- **Agent dispatching** with custom prompts and tools at defined schedules
- **Message sending** to channels (Telegram, etc.) on a programmed basis
- **Shell command execution** with timeout and environment control
- **HTTP webhooks** against external URLs, with configurable method, headers, body and success codes
- **Memory consolidation** for all enabled agents periodically
- **Memory reconciliation** — per-agent periodic task (weekly by default) that resolves contradictions and redundancies in long-term memory
- **Flexible scheduling**: cron expressions for recurring tasks, ISO datetime for one-shot tasks
- **Execution tracking**: logs with status, output, errors, and retry counter
- **Task lifecycle**: `PENDING → RUNNING → COMPLETED | FAILED` (recurring tasks go back to `PENDING`; a one-shot whose time passed while the daemon was stopped goes from `PENDING` to `MISSED`)

### Architecture

```
┌─────────────────────────────────────────────────────────┐
│                   Daemon / HarnessRuntime               │
│                                                         │
│  ┌──────────────┐    ┌─────────────────────────────┐    │
│  │  CLI (Typer) │    │      SchedulerService       │    │
│  │  list/show/  │    │   (async event loop)        │    │
│  │  edit/enable │    │                             │    │
│  └──────┬───────┘    └──────────────┬──────────────┘    │
│         │                           │                   │
│  ┌──────▼───────────────────────────▼───────────────┐   │
│  │           ScheduleTaskUseCase                    │   │
│  │     (CRUD + on_mutation → invalidate)            │   │
│  └──────────────────────┬───────────────────────────┘   │
│                         │                               │
│  ┌──────────────────────▼───────────────────────────┐   │
│  │           SQLiteSchedulerRepo                    │   │
│  │        data/scheduler.db                         │   │
│  └──────────────────────────────────────────────────┘   │
│                                                         │
│  SchedulerDispatchPorts:                                │
│    ChannelRouter → owner agent's IChannelOutbound       │
│    LLMDispatcherAdapter  →  AgentRuntime.run_agent      │
│    ConsolidationDispatchAdapter → ConsolidateAllAgentsUC│
└─────────────────────────────────────────────────────────┘
```

The CLI is drawn inside the box for brevity: it runs as a separate process that works on the same
database and then notifies the daemon (see §4).

---

## 2. Use cases

The YAML blocks below show task fields; they are not configuration files. Tasks are created with
the `scheduler` tool (see §4).

### 2.1 Daily memory consolidation

Builtin case. The scheduler runs memory consolidation for all enabled agents according to the cron configured in `memories.consolidation.schedule` (default: `0 3 * * *` = 3 AM user-local every day).

**Trigger**: `consolidate_memory`  
**Frequency**: recurring, configurable cron  
**Protection**: Fixed ID `1`, cannot be deleted or accidentally overwritten

### 2.2 Periodic report to Telegram

Send a daily/weekly message to a Telegram channel. Example: agent activity summary, reminder, status notification.

```yaml
trigger_type: channel_send
trigger_payload:
  type: channel_send
  target: "telegram:123456789"
  text: "Buenos días. Este es el resumen del día."
schedule: "0 9 * * 1-5"   # Monday to Friday 9 AM (user-local)
task_kind: recurrent
```

### 2.3 Shell script execution

Run a Python or bash script on a schedule. The scheduler captures stdout and stores it in the logs.

```yaml
trigger_type: shell_exec
trigger_payload:
  type: shell_exec
  command: "python scripts/cleanup.py"
  working_dir: "/home/user/project"
  timeout: 120
task_kind: recurrent
schedule: "0 2 * * 0"   # Sundays 2 AM
```

### 2.4 Scheduled agent dispatch

Launch an agent with a specific prompt on a schedule. The result can be sent to a channel or stored in the logs.

The turn runs inside the conversation of `output_channel` (by default, the conversation the
task was scheduled from). Files the agent sends during the turn (`send_file`,
`send_artifact`, `backup` with `send`) go to that conversation. Without `output_channel` the
turn has no conversation and those tools fail as in any turn without one.

```yaml
trigger_type: agent_send
trigger_payload:
  type: agent_send
  agent_id: "analyst"
  task: "Genera el reporte semanal de actividad."
  output_channel: "telegram:987654321"
task_kind: recurrent
schedule: "0 8 * * 1"   # Monday 8 AM
```

### 2.5 Scheduled one-shot task

Execute a task exactly once at a specific date/time. Afterwards it transitions to `COMPLETED`.

```yaml
task_kind: oneshot
schedule: "2025-12-31T23:59:00+00:00"
trigger_type: channel_send
trigger_payload:
  type: channel_send
  target: "telegram:123456789"
  text: "¡Feliz año nuevo!"
```

### 2.6 Recurring task with execution limit

Execute N times and then automatically complete.

```yaml
task_kind: recurrent
schedule: "0 10 * * *"
executions_remaining: 5    # runs 5 times, then COMPLETED
trigger_type: agent_send
trigger_payload:
  type: agent_send
  agent_id: "onboarding-bot"
  task: "Continúa el onboarding del usuario."
```

---

## 3. Execution flow

### 3.1 Main loop (`SchedulerService._loop()`)

```
while running:
    now = utcnow()
    task = repo.get_next_due()
               └─ earliest PENDING + enabled task (next_run IS NOT NULL)

    if task is None:
        wait 60s  ──or──  until invalidate() event fires
        continue

    if task.next_run > now:
        wait = min((next_run - now).total_seconds(), 60)
        wait ──or──  until invalidate() event fires
        continue

    _execute_task(task)
```

**`invalidate()`** is called by `ScheduleTaskUseCase` every time a CRUD operation occurs (create, update, delete, enable, disable). This wakes the loop immediately to re-evaluate without waiting for the 60s timeout.

### 3.2 Task execution (`_execute_task()`)

```
task.status → RUNNING

for attempt in range(0, max_retries + 1):
    try:
        output = _dispatch_trigger(task)
        _finalize_task(task, output)
        break

    except Exception as e:
        log warning (attempt N)
        task.retry_count = attempt + 1
        if log_enabled:
            save TaskLog(status="failed", error=str(e))
        if attempt < max_retries:
            sleep(retry_backoff_seconds * (attempt + 1))   # linear backoff between attempts

else:
    # all retries exhausted
    if ONESHOT:
        task.status → FAILED                            # terminal
    else:  # RECURRENT
        # The failure of ONE occurrence does not kill the recurrence: advance
        # to the next cron slot and go back to PENDING. The failed attempts
        # stay in task_logs.
        next_run = next_cron_occurrence(schedule, user_tz)
        repo.update_after_execution(next_run=next_run, retry_count=0, last_run=None)
```

### 3.3 Dispatch by trigger type

| Trigger | Action |
|---------|--------|
| `channel_send` | `channel_router.send_message(target, text)` → `DispatchResult(original_target, resolved_target)` — the router applies a fallback cascade (the channel of the target → `channel_fallback.overrides` → `channel_fallback.default` → the `scheduler.fallback_log_filename` file, by default `<home>/data/scheduler-fallback.log`). See [`flujo_ejecucion.md`](flujo_ejecucion.md). The `{original_target, resolved_target}` pair is persisted in `task_logs.metadata` (JSON) for traceability. **If the `resolved_target` is a live conversational channel** (`telegram`, `gateway`; not `file` or `null`) **and there is an owner agent**, the sent text is also persisted as a `Role.ASSISTANT` message in that agent's history (`history.db`), in the conversation of the destination. The owner is `payload.agent_id or task.created_by`: by default whoever scheduled the task (`created_by`), or an explicit agent via `agent_id` to publish **on its behalf** (e.g. a chronicler that sends as `assistant` so that the conversational agent keeps the context). This way the agent keeps in its conversation what it sent (parity with `agent_send`). Nothing is persisted in history if the message fell back to the file, if there is no owner agent (empty `created_by` and no `agent_id`), or on a manual run (`run_task_now`). |
| `agent_send` | `llm_dispatcher.dispatch(agent_id, prompt, tools)` → str result; if `output_channel` is defined, sends the result to the channel. The agent can answer with the `__SKIP__` marker to stay silent: nothing is sent and the log metadata records `"skipped": true`. The turn is persisted in the history scope the destination channel reports (`IChannelSender.history_scope` → `IChannelOutbound.history_chat_id`): for most channels the target's own `chat_id`; for `gateway` (`"<user>/<session>"`, `"<user>"` or a bare session id) the session the delivery lands in. So the final send (`record_history=False`) finds the turn's row |
| `shell_exec` | `ShellExecAdapter` (port `IShellExecutor`): subprocess with command/working_dir/env_vars/timeout → stdout with stderr merged into it; `RuntimeError` if exit code != 0 (the error records only the exit code, not the output). On timeout the process is **killed** (no orphans). |
| `consolidate_memory` | `consolidator.consolidate_all()` → str result |
| `reconcile_memory` | `reconciler.reconcile(agent_id)` → str result. Runs `ReconcileMemoryUseCase` for the specified agent. |
| `webhook` | `http_caller.call(payload)` (port `IHttpCaller`, adapter `HttpCallerAdapter`): HTTP request with `method`/`url`/`headers`/`body`/`timeout` → response body as text. `RuntimeError` on timeout, connection failure, or a status not in `success_codes`. |

### 3.4 Finalization (`_finalize_task()`)

```
output = truncate(output, config.output_truncation_size)   # default 65536 characters

if log_enabled:
    save TaskLog(status="success", output=output)

if task_kind == ONESHOT:
    task.status → COMPLETED

else:  # RECURRENT
    if executions_remaining is not None:
        remaining = executions_remaining - 1
    else:
        remaining = None

    if remaining == 0:
        task.status → COMPLETED
    else:
        next_run = next_cron_occurrence(schedule, user_tz)   # ALWAYS in the user's tz
        repo.update_after_execution(
            next_run=next_run,
            executions_remaining=remaining,
            retry_count=0,         ← reset
            last_run=now           ← only written when something actually ran
        )
        task.status remains PENDING
```

> **Timezone**: every cron evaluation (repo, service, builtin reconcilers) goes
> through `inaki/scheduler/domain/cron.py::next_cron_occurrence()`, which
> interprets the expression in the user's timezone (`user.timezone`) and
> returns UTC. Evaluating cron in more than one place with different timezones
> caused a historical double-execution bug, the two runs separated by the DST
> offset (6:00 local + 6:00 UTC).

### 3.5 Startup recovery (`_recover_on_startup()`)

On service startup, two situations are repaired:

**1. Tasks stuck in RUNNING** (the daemon died mid-execution):

```
for task in repo.list_running():
    if log_enabled:
        save TaskLog(status="failed", error="Daemon restarted while task was running")
    if ONESHOT:
        task.status → FAILED
    else:  # RECURRENT
        next_run = next_cron_occurrence(schedule, user_tz)   # back to PENDING
```

**2. Tasks that should have run while the daemon was stopped:**

```
tasks = repo.list_due_pending(now)
         └─ PENDING + enabled + next_run <= now

for task in tasks:
    save TaskLog(status="missed", error="Task was not running when...")
    if ONESHOT:
        task.status → MISSED
    else:  # RECURRENT
        # Skip the missed execution, recalculate next date.
        # last_run is NOT touched — nothing actually ran.
        next_run = next_cron_occurrence(schedule, user_tz)
        repo.update_after_execution(next_run=next_run, last_run=None)
```

Skipped occurrences (oneshot **and** recurrent) always leave a `"missed"`
entry in `task_logs` (respecting `log_enabled`), so "why didn't yesterday's
6 AM summary arrive?" is answerable from the logs.

Missed recurring tasks **are not re-executed**; they advance to the next cron slot. Missed one-shot tasks remain as `MISSED`.

---

## 4. CLI commands

All commands are under the `inaki scheduler` subcommand. They act on the local instance and
reject `--remote`; to reach another machine use `inaki --remote <url> tool scheduler`. After
`edit`, `enable`, `disable` or `rm` the CLI calls `POST /scheduler/reload` so a running daemon
re-reads the schedule at once. There is no CLI command to create tasks or read their logs: use the
`scheduler` tool. On Telegram, operators also have `/scheduler list|show|enable|disable|run`.

### `inaki scheduler list`

Lists all tasks in a formatted table (`No hay tareas programadas.` when there are none).

```
inaki scheduler list [--json] [--enabled-only]
```

| Option | Description |
|--------|-------------|
| `--json` | JSON output with all fields (`[]` when there are no tasks) |
| `--enabled-only` | Filters only enabled tasks (`enabled = true`) |

**Columns** (in Spanish): ID, Nombre, Tipo, Trigger, Activa, Próxima

---

### `inaki scheduler show <ID>`

Shows full detail of a task.

```
inaki scheduler show <ID> [--json]
```

| Option | Description |
|--------|-------------|
| `--json` | Full JSON output (model dump) |

Without `--json` it shows YAML with all fields: id, name, description, task_kind, trigger_type, trigger_payload, schedule, enabled, executions_remaining, status, created_by, retry_count, log_enabled, created_at, last_run, next_run.

---

### `inaki scheduler run <ID>`

Fires a task **now**, out of band — a non-destructive test run.

```
inaki scheduler run <ID>
```

Intended for **testing** a task without waiting for (or disturbing) its schedule.
The trigger is dispatched **once** (no retry machinery) and the scheduling state
is left **untouched**: `status`, `next_run` and `executions_remaining` do not
change. A one-shot is **not** marked `COMPLETED`; a recurrent task is **not**
decremented and its `next_run` does not advance — the task keeps its agenda
intact.

If `log_enabled = true`, the run leaves a `TaskLog` tagged with
`metadata = {"trigger": "manual"}`, so a manual fire is distinguishable from a
scheduled one in the logs.

**`agent_send` and `channel_send` run ephemeral on manual runs.** A manually-run
`agent_send` without `output_channel` dispatches with `ephemeral=True`: the agent loads
the conversation history for context but the turn is **not persisted** and the sticky
state is left untouched — testing a task does not pollute the real conversation. An
`agent_send` **with** `output_channel` always persists, manual run or not: the
destination receives a real message (notification, unread count), and without a row
in its history that message would be announced but impossible to read. Likewise, a
manually-run `channel_send` still sends the message but does **not** persist it to
history (see the dispatch table for when a scheduled `channel_send` persists). The
scheduled run (the normal loop) persists as before; the flag applies **only** to the
manual path. The remaining trigger types (`shell_exec`, `consolidate_memory`,
`reconcile_memory`, `webhook`) ignore it.

> **Side effects still happen.** Ephemeral only suppresses history persistence.
> A `channel_send` (or an `agent_send` with `output_channel`) **still sends a real
> message** to its target on a manual run. `run` is a test of the *trigger*, not a
> dry run with zero side effects.

> **Requires the daemon running.** Unlike the other CLI commands (which run on a
> lightweight bootstrap over the repo), `run` dispatches through the daemon:
> `agent_send` and `channel_send` triggers need the full daemon wiring and live
> channel connections. It calls the admin endpoint `POST /scheduler/run`; if the
> daemon is down it exits with an error telling you to start it.

**Outcomes**:

| Result | Behavior |
|--------|----------|
| Task not found | Exits non-zero (`404` from the daemon) |
| Trigger ran OK | Prints the trigger output (if any) + `"Tarea <ID> ejecutada; su agenda no cambió."` |
| Trigger ran but failed | Prints the error to stderr and exits non-zero (the schedule is still left untouched) |

**Same capability, four surfaces.** The non-destructive manual run lives once in
`SchedulerService.run_task_now` (exposed via the `IManualTaskRunner` inbound port) and is
reached from four places: the CLI (`inaki scheduler run <ID>`), the admin endpoint
(`POST /scheduler/run`), the Telegram command `/scheduler run <id>`, and the **LLM tool**
(`scheduler` op `run`, requires `task_id`).
The tool path lets the user ask in natural language — e.g. *"run task 107 now"* — and the
agent fires it on demand. A failed trigger is returned to the LLM as **data**
(`trigger_success: false` + `error` in the result, with the tool call itself reported as
successful), not as a tool error — so the agent can report the failure instead of blindly
retrying. Only a missing/invalid `task_id` or a non-existent task is a tool-level error.

---

### `inaki scheduler edit <ID>`

Interactive editing in `$EDITOR` via YAML round-trip.

```
inaki scheduler edit <ID>
```

- Opens the editor with **editable fields** in YAML
- Validates the Pydantic schema on save; up to 3 attempts
- Prints `"Tarea <ID> actualizada."` on confirmation, or `"Sin cambios."` if nothing changed
- Only the fields whose value changed are saved. Changing `schedule`, `trigger_payload`, `task_kind`,
  `trigger_type` or `executions_remaining` re-arms the task: `status` → `PENDING` (if enabled),
  `retry_count` → 0 and `next_run` is recomputed. Changing any other field leaves the state alone
- A `COMPLETED` one-shot is re-armed only by a new date or by turning it into a recurring task, so
  editing its text does not run it again. The command says so. The same rule applies to the
  `update` operation of the `scheduler` tool
- Builtin tasks are rejected when saving

**Editable fields**:
```
name, description, task_kind, trigger_type, trigger_payload,
schedule, enabled, executions_remaining, log_enabled
```

**Non-editable fields** (managed by the runtime):
```
id, status, next_run, last_run, created_at, created_by, retry_count
```

> **Important**: when changing `trigger_type`, also replace `trigger_payload` with one of the
> new type (matching `type` **and** the fields that type requires) — it is a discriminated union.
> This is no longer a convention you have to remember: `ScheduledTask` rejects the mismatch on
> save, so the editor will bounce you back with the validation error.

---

### `inaki scheduler enable <ID>`

Sets `enabled = true`. If the task was `FAILED`/`MISSED`, it is also re-armed
(status → `PENDING`, retry_count → 0, next_run recomputed). A re-armed one-shot keeps its original
date, so if that date has passed it fires right away. A `COMPLETED` task is not re-armed.

```
inaki scheduler enable <ID>
```

---

### `inaki scheduler disable <ID>`

Sets `enabled = false` without touching runtime status. The loop skips it.

```
inaki scheduler disable <ID>
```

---

### `inaki scheduler rm <ID>`

Deletes a task from the database.

```
inaki scheduler rm <ID>
```

> **Protection**: tasks with `id < 100` are builtin and can be neither deleted nor edited (`enable` and `disable` do work on them). Raises `BuiltinTaskProtectedError`.

### The `scheduler` LLM tool

The same capabilities reach the LLM through one tool with an `operation` discriminator
(`inaki/scheduler/tools/scheduler_tool.py`, one class per operation in `tools/operations/`):

| Operation | What it does |
|-----------|--------------|
| `create` | Create a task |
| `list`, `get` | List the tasks / detail of one |
| `update` | Change fields of a task (including its trigger type) |
| `delete` | Delete a task (builtins are protected) |
| `enable`, `disable` | Toggle a task |
| `run` | Fire a task now without touching its schedule (see above) |
| `logs`, `log_get` | List execution logs (newest first; 10 by default, 50 at most; output and error cut to 1000 characters) / one log in full |

- `task_kind` is `one_shot` / `recurring` in the tool schema; the domain values are
  `oneshot` / `recurrent`.
- Only `channel_send`, `agent_send` and `shell_exec` are exposed as trigger types
  (`ALLOWED_TRIGGER_TYPES` in `tools/_params.py`). `webhook`, `consolidate_memory` and
  `reconcile_memory` are not available to the LLM.
- A one-shot schedule accepts ISO 8601 or a relative offset (`+2h`, `+1d30m`), converted
  to an absolute UTC datetime.
- `create`, `update`, `delete`, `enable`, `disable` and `run` are declared in
  `trace_operations`: they leave a trace outside the conversation, so an ephemeral turn
  rejects them. `list`, `get`, `logs` and `log_get` are always allowed.

---

## 5. Trigger types

Trigger types determine what the scheduler does when a task fires.

### `channel_send`

Sends a text message to a channel.

```python
class ChannelSendPayload(BaseModel):
    type: Literal["channel_send"] = "channel_send"
    target: str                  # format: "channel:destination", e.g. "telegram:-1001234567890"
    text: str                    # message text
    user_id: str | None = None   # set by the tool when it builds target from a user_id; ignored at dispatch
    agent_id: str | None = None  # optional: agent whose history owns the message; None → task.created_by
```

`agent_id` controls **in which agent's history** the message is persisted (see the
`channel_send` row of the dispatch table, §3.3). If omitted, it falls back to
`task.created_by` (the agent that scheduled the task). An explicit `agent_id` lets an
agent publish **on behalf of another**: for instance, a dedicated "chronicler" agent
(with no channels) that pre-generates and schedules messages so that they land in the
history of the conversational agent, which then keeps the context when replying. It does
not change `created_by` (bookkeeping of who scheduled it, always injected by the system).

**Example** (plain send to a conversation):
```json
{
  "type": "channel_send",
  "target": "telegram:123456789",
  "text": "Recordatorio: reunión en 30 minutos."
}
```

**Example** (a chronicler publishing on behalf of the `assistant` agent):
```json
{
  "type": "channel_send",
  "target": "telegram:-1001234567890",
  "text": "Crónica de la semana: ...",
  "agent_id": "assistant"
}
```

---

### `agent_send`

Dispatches an agent with a prompt and optional tools. The result can be redirected to a channel.

```python
class AgentSendPayload(BaseModel):
    type: Literal["agent_send"] = "agent_send"
    agent_id: str                           # ID of the agent to dispatch
    task: str                               # Message/task to send to the agent
    tools_override: list[dict] | None = None  # Tool schemas to force; None = normal per-turn tool selection
    output_channel: str | None = None       # If defined, sends result to the channel
```

**Example**:
```json
{
  "type": "agent_send",
  "agent_id": "analyst",
  "task": "Genera el reporte semanal.",
  "output_channel": "telegram:123456789"
}
```

---

### `shell_exec`

Executes a shell command. Captures stdout and stderr together. Fails if exit code != 0.

```python
class ShellExecPayload(BaseModel):
    type: Literal["shell_exec"] = "shell_exec"
    command: str                     # Command to execute
    working_dir: str | None = None   # Working directory; None = current cwd
    env_vars: dict[str, str] = {}    # Additional environment variables
    timeout: int | None = None       # Timeout in seconds; None = 300
```

**Example**:
```json
{
  "type": "shell_exec",
  "command": "python scripts/cleanup.py --dry-run",
  "working_dir": "/home/user/project",
  "env_vars": {"ENV": "production"},
  "timeout": 120
}
```

---

### `webhook`

Performs an HTTP request. Succeeds if the response status is in `success_codes`; otherwise (or on timeout / connection error) the execution fails.

```python
class WebhookPayload(BaseModel):
    type: Literal["webhook"] = "webhook"
    url: str
    method: str = "POST"
    headers: dict[str, str] = {}
    body: str | None = None          # Raw request body
    timeout: int = 30                # Seconds
    success_codes: list[int] = [200, 201, 202, 204]
```

**Example**:
```json
{
  "type": "webhook",
  "url": "https://example.com/hook",
  "method": "POST",
  "headers": {"Content-Type": "application/json"},
  "body": "{\"ping\": true}"
}
```

The response body is stored as the execution `output`.

---

### `consolidate_memory`

Runs memory consolidation for all enabled agents. Requires no parameters.

```python
class ConsolidateMemoryPayload(BaseModel):
    type: Literal["consolidate_memory"] = "consolidate_memory"
    # No fields — the consolidator reads the registry at runtime
```

**Example**:
```json
{
  "type": "consolidate_memory"
}
```

---

### `reconcile_memory`

Runs memory reconciliation for a specific agent. Created automatically as one builtin task per agent with `memories.reconciliation.enabled: true`.

```python
class ReconcileMemoryPayload(BaseModel):
    type: Literal["reconcile_memory"] = "reconcile_memory"
    agent_id: str   # Agent whose memories are reconciled
```

**Example**:
```json
{
  "type": "reconcile_memory",
  "agent_id": "general"
}
```

---

## 6. Action types (TaskKind)

### `recurrent`

The task repeats according to a cron expression. After each execution, the next `next_run` is recalculated.

- `schedule`: standard cron expression (5 fields) — **evaluated in the user's
  timezone** (`user.timezone`, with DST), not UTC. `0 6 * * *` means 06:00
  local time every day, year-round.
- `executions_remaining`: `null` = infinite; `N` = execute N times then transition to `COMPLETED`
  (failed occurrences do not consume the countdown)

**Cron examples**:

| Expression | Meaning |
|-----------|---------|
| `0 3 * * *` | Every day at 3:00 AM (user-local) |
| `0 9 * * 1-5` | Monday to Friday, 9:00 AM (user-local) |
| `*/15 * * * *` | Every 15 minutes |
| `0 0 1 * *` | First day of each month, midnight (user-local) |

---

### `oneshot`

The task executes exactly once at a specific date/time, then transitions to `COMPLETED`.

- `schedule`: ISO datetime with timezone (e.g. `"2025-06-01T10:00:00+00:00"`)
- If the daemon was not running at the scheduled time, the task remains as `MISSED`

---

## 7. Domain models

### `ScheduledTask`

Main entity. File: [inaki/scheduler/domain/task.py](../inaki/scheduler/domain/task.py)

```python
class ScheduledTask(BaseModel):
    id: int = 0                              # 0 = unassigned; repo assigns on save; id<100 = builtin
    name: str                                # Descriptive name
    description: str = ""                   # Optional description
    task_kind: TaskKind                      # RECURRENT | ONESHOT
    trigger_type: TriggerType                # Trigger type
    trigger_payload: TriggerPayload          # Payload (discriminated union by "type")
    schedule: str                            # Cron or ISO datetime
    enabled: bool = True                     # False = skipped by the loop
    executions_remaining: int | None = None  # RECURRENT only: None=∞, N=countdown
    status: TaskStatus = PENDING
    created_by: str = ""                     # agent_id that created the task; "" = CLI/unknown origin
    retry_count: int = 0                     # Retry counter for the current attempt
    log_enabled: bool = True                 # If True, saves TaskLog per execution
    created_at: datetime                     # UTC
    last_run: datetime | None = None         # Last successful execution
    next_run: datetime | None = None         # Next scheduled execution (UTC)
```

---

### `TaskStatus`

```python
class TaskStatus(str, Enum):
    """Runtime execution state. Orthogonal to the `enabled` flag (user intent).
    The loop filters by `enabled=1 AND status='pending'`: both are required."""
    PENDING   = "pending"    # Waiting for next execution
    RUNNING   = "running"    # Currently executing
    COMPLETED = "completed"  # Finished (oneshot completed or countdown=0)
    FAILED    = "failed"     # ONESHOT only: exhausted retries (recurrent tasks advance instead)
    MISSED    = "missed"     # Oneshot that did not execute (daemon was stopped)
```

> **Note**: the `disabled` value was removed because it mixed two orthogonal
> dimensions (user intent + runtime state). The intent of "I don't want this
> to run" is modeled solely via `ScheduledTask.enabled=False`.

---

### `TaskLog`

One record per execution attempt (and per missed occurrence). File: [inaki/scheduler/domain/task_log.py](../inaki/scheduler/domain/task_log.py)

```python
class TaskLog(BaseModel):
    id: int = 0
    task_id: int                     # FK → scheduled_tasks.id
    started_at: datetime
    finished_at: datetime | None = None
    status: str                      # "success" | "failed" | "missed"
    output: str | None = None        # trigger output (truncated to output_truncation_size)
    error: str | None = None         # Exception message if failed
    metadata: dict | None = None     # JSON in the DB; e.g. {original_target, resolved_target} for channel_send
```

---

## 8. Configuration

Global configuration file: `~/.inaki/config/global.yaml`

### `scheduler` block

```yaml
scheduler:
  enabled: true                    # Enable/disable the scheduler on startup
  db_filename: "scheduler.db"      # SQLite file relative to app.data_dir (or absolute)
  max_retries: 3                   # Maximum retries per failed task
  retry_backoff_seconds: 10.0      # Linear wait between retries (1x, 2x, 3x...)
  max_tasks_per_agent: 20          # Active (pending/running) tasks an agent may own
  output_truncation_size: 65536    # Maximum characters to store in task_logs.output
  fallback_log_filename: "data/scheduler-fallback.log"  # Last-resort sink of the dispatch cascade (relative to the home)
  channel_fallback:                # Where a task's output goes when its channel has no live sink
    default: null                  # Target for channels without sink or override (null → fallback log)
    overrides: {}                  # channel_type → target, evaluated before `default`
```

Cron expressions are evaluated in `user.timezone` (empty or invalid → the host timezone, or UTC if it cannot be detected).

### `memories` block (affects builtin task)

```yaml
memories:
  consolidation:
    schedule: "0 3 * * *"  # Cron for the builtin consolidate_memory task
    delay_seconds: 2        # Pause between agents (and between an agent's LLM calls) during consolidation
```

If `memories.consolidation.schedule` changes, the scheduler detects the change on startup and automatically updates the builtin task (ID 1).

---

## 9. Builtin tasks

Builtin tasks have `id < 100` and are **protected**: they cannot be deleted or overwritten via normal CRUD
(they can be enabled and disabled). They are only seeded and reconciled when `scheduler.enabled` is true.

### ID 1 — `consolidate_memory`

```
id:           1
name:         consolidate_memory
description:  Global memory consolidation (all enabled agents)
task_kind:    RECURRENT
trigger_type: consolidate_memory
schedule:     configurable via memories.consolidation.schedule (default: "0 3 * * *")
executions_remaining: null (infinite)
```

**Reconciliation on startup** (`HarnessRuntime.startup` → `scheduler.wiring.reconcile_builtins`):

1. Reads `memories.consolidation.schedule` from config
2. Queries the task in the DB
3. If it doesn't exist → creates it (`seed_builtin`)
4. If the schedule changed → updates + recalculates `next_run`
5. If `status == FAILED` → resets to `PENDING`
6. If `next_run == NULL` → recalculates

### ID 2 — `face_dedup_nightly`

Seeded when `photos.enabled` and `photos.dedup.enabled` are true (both are by default) and some agent
processes photos. Disabling either later does not delete the row. IDs 3-9 are reserved.

```
id:           2
name:         face_dedup_nightly
task_kind:    RECURRENT
trigger_type: agent_send
agent_id:     the first agent with photos enabled
schedule:     configurable via photos.dedup.schedule (default: "0 3 * * *")
executions_remaining: null (infinite)
```

The task asks the agent to run `find_duplicate_persons` and report the pairs it finds. It has no
`output_channel`, so the report is only stored in the task log.
Reconciled on startup by the same `reconcile_builtins`, with the same pattern as ID 1.

### IDs 10+ — `reconcile_memory_{agent_id}`

One builtin task is created per agent that has `memories.reconciliation.enabled: true`. IDs are
allocated from `_RECONCILE_MEMORY_BASE_ID = 10` and belong to the agent, not to its position in
the registry: an agent keeps the row it already has, and a new agent takes the lowest free ID.

```
id:           10+ (lowest free ID when the agent first enables reconciliation)
name:         reconcile_memory_{agent_id}
description:  Memory reconciliation for agent {agent_id}
task_kind:    RECURRENT
trigger_type: reconcile_memory
schedule:     configurable via memories.reconciliation.schedule (default: "0 4 * * 1")
executions_remaining: null (infinite)
```

**Reconciliation on startup** (same `reconcile_builtins`; the harness passes the `(agent_id, schedule)` pairs):

Same pattern as `consolidate_memory` (ID 1):

1. Reads the existing builtin `reconcile_memory` rows (IDs below 100) and matches each one to
   its agent by the `agent_id` of its payload
2. Deletes the rows that no longer apply: the agent disabled reconciliation or no longer
   exists, or it is a second row for the same agent
3. For each agent with `memories.reconciliation.enabled: true`: keeps its ID, or takes the
   lowest free one and creates the row (`seed_builtin`)
4. If the schedule changed → updates + recalculates `next_run`
5. If `status == FAILED` → resets to `PENDING`
6. If `next_run == NULL` → recalculates

Disabling reconciliation for an agent therefore removes its task on the next startup or reload;
enabling it again seeds a fresh one.

---

## 10. Error handling

File: [inaki/shared/errors.py](../inaki/shared/errors.py)

| Error | When raised |
|-------|-------------|
| `TaskNotFoundError` | `get_task(id)` with non-existent ID |
| `BuiltinTaskProtectedError` | Attempt to modify/delete a task with `id < USER_TASK_ID_START` (100) |
| `InvalidTriggerTypeError` | Payload with unknown trigger type in dispatch |
| `InvalidScheduleError` | Malformed cron expression or unparseable ISO datetime |
| `TooManyActiveTasksError` | Agent exceeded `scheduler.max_tasks_per_agent` |
| `SchedulerError` | Base for all scheduler errors |

### Retries

- Configurable: `scheduler.max_retries` (default: 3) with linear backoff
  between attempts (`scheduler.retry_backoff_seconds`, default 10s → 10/20/30s)
- For recurring tasks, `retry_count` resets to 0 after each execution
- ONESHOT with retries exhausted → status `FAILED`; reactivate with
  `inaki scheduler enable <ID>` (re-arms and recomputes next_run)
- RECURRENT with retries exhausted → advances to the next cron slot and stays
  `PENDING` — one failed occurrence does not kill the recurrence

---

## 11. SQLite schema

Database: `<app.data_dir>/scheduler.db` (`~/.inaki/data/scheduler.db` by default; or the path configured in `scheduler.db_filename`)

### `scheduled_tasks` table

```sql
CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id                    INTEGER PRIMARY KEY,
    name                  TEXT NOT NULL,
    description           TEXT NOT NULL DEFAULT '',
    task_kind             TEXT NOT NULL,           -- "recurrent" | "oneshot"
    trigger_type          TEXT NOT NULL,           -- see TriggerType enum
    trigger_payload       TEXT NOT NULL,           -- JSON with "type" discriminator field
    schedule              TEXT NOT NULL,           -- cron or ISO datetime
    next_run              REAL,                    -- UNIX timestamp (float UTC), NULL = never calculated
    status                TEXT NOT NULL DEFAULT 'pending',
    enabled               INTEGER NOT NULL DEFAULT 1,  -- 0=false, 1=true
    executions_remaining  INTEGER,                 -- NULL or countdown
    retry_count           INTEGER NOT NULL DEFAULT 0,
    log_enabled           INTEGER NOT NULL DEFAULT 1,
    created_at            TEXT NOT NULL,           -- ISO string UTC
    last_run              TEXT,                    -- ISO string UTC or NULL
    created_by            TEXT DEFAULT ''          -- agent_id that created the task
);

CREATE INDEX IF NOT EXISTS idx_tasks_due
    ON scheduled_tasks(enabled, status, next_run);
```

### `task_logs` table

```sql
CREATE TABLE IF NOT EXISTS task_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     INTEGER NOT NULL REFERENCES scheduled_tasks(id),
    started_at  TEXT NOT NULL,     -- ISO string UTC
    finished_at TEXT,              -- ISO string UTC or NULL
    status      TEXT NOT NULL,     -- "success" | "failed" | "missed"
    output      TEXT,              -- trigger output (truncated)
    error       TEXT,              -- exception message if failed
    metadata    TEXT               -- JSON (e.g. original_target/resolved_target) or NULL
);
```

> `next_run` is stored as a UNIX timestamp (`REAL`) to allow efficient comparisons with `WHERE next_run <= ?`. All other dates are stored as ISO strings.

---

## 12. Layer architecture

### Key files

| Component | File | Class/Function |
|-----------|------|----------------|
| CLI | [inaki/cli/scheduler.py](../inaki/cli/scheduler.py) | `scheduler_app` (Typer), commands: `list_cmd`, `show_cmd`, `edit_cmd`, `enable_cmd`, `disable_cmd`, `rm_cmd`, `run_cmd` |
| Use Case | [inaki/scheduler/use_cases/schedule_task.py](../inaki/scheduler/use_cases/schedule_task.py) | `ScheduleTaskUseCase` |
| Service | [inaki/scheduler/service.py](../inaki/scheduler/service.py) | `SchedulerService` (also `IManualTaskRunner`) |
| Reconciler | [inaki/scheduler/reconciler.py](../inaki/scheduler/reconciler.py) | `SchedulerReconciler` (builtins against the config) |
| Entities | [inaki/scheduler/domain/task.py](../inaki/scheduler/domain/task.py) | `ScheduledTask`, `TaskKind`, `TriggerType`, `TaskStatus`, payloads |
| Task logs | [inaki/scheduler/domain/task_log.py](../inaki/scheduler/domain/task_log.py) | `TaskLog` |
| Cron and dates | [inaki/scheduler/domain/cron.py](../inaki/scheduler/domain/cron.py), [time_parser.py](../inaki/scheduler/domain/time_parser.py) | `next_cron_occurrence()`, `parse_schedule()` |
| Use case port | [inaki/scheduler/ports/use_case.py](../inaki/scheduler/ports/use_case.py) | `ISchedulerUseCase`, `IManualTaskRunner` |
| Repository port | [inaki/scheduler/ports/repository.py](../inaki/scheduler/ports/repository.py) | `ISchedulerRepository` (Protocol) |
| Dispatch ports | [inaki/scheduler/ports/dispatch.py](../inaki/scheduler/ports/dispatch.py) | `SchedulerDispatchPorts`, `IConsolidator`, `IReconciler`, `IHttpCaller`, `IShellExecutor` (`IChannelSender` es del kernel: `inaki/kernel/ports/channel_port.py`) |
| Repository | [inaki/scheduler/adapters/sqlite_repo.py](../inaki/scheduler/adapters/sqlite_repo.py) | `SQLiteSchedulerRepo` |
| Dispatch adapters | [inaki/scheduler/adapters/dispatch.py](../inaki/scheduler/adapters/dispatch.py) | `ConsolidationDispatchAdapter`, `ReconcileDispatchAdapter`, `HttpCallerAdapter`, `ShellExecAdapter` (`LLMDispatcherAdapter` vive en `inaki/agents/dispatcher.py`) |
| LLM tool | [inaki/scheduler/tools/scheduler_tool.py](../inaki/scheduler/tools/scheduler_tool.py) | `SchedulerTool` (facade); one class per operation in `tools/operations/`, shared helpers in `tools/_params.py` |
| Egress | [inaki/kernel/domain/channel_router.py](../inaki/kernel/domain/channel_router.py) | `ChannelRouter`, `FileOutbound`, `NullOutbound` on the single port `inaki/kernel/ports/channel_port.py::IChannelOutbound` (each channel's outbound lives with its channel, e.g. `inaki/channels/telegram/outbound.py`) |
| Value objects | [inaki/kernel/domain/dispatch_result.py](../inaki/kernel/domain/dispatch_result.py) | `DispatchResult(original_target, resolved_target)` |
| Builtin tasks | [inaki/scheduler/adapters/builtin_tasks.py](../inaki/scheduler/adapters/builtin_tasks.py) | `build_consolidate_memory_task()`, `build_reconcile_memory_task()`, `build_face_dedup_task()`, `CONSOLIDATE_MEMORY_TASK_ID`, `FACE_DEDUP_TASK_ID` |
| Config | [inaki/config/schema/scheduler.py](../inaki/config/schema/scheduler.py) | `SchedulerConfig` |
| Wiring | [inaki/scheduler/wiring.py](../inaki/scheduler/wiring.py) | `build_scheduler`, `build_dispatch_ports`, `build_scheduler_tool`, `reconcile_builtins` |
| Assembly | [inaki/app/assembly.py](../inaki/app/assembly.py) | `assemble` (pass 2 builds the bundle; `HarnessRuntime.startup` seeds builtins and starts the loop) |
| Errors | [inaki/shared/errors.py](../inaki/shared/errors.py) | `SchedulerError`, `BuiltinTaskProtectedError`, `InvalidTriggerTypeError`, `InvalidScheduleError`, `TaskNotFoundError`, `TooManyActiveTasksError` |

### Dependency flow

```
CLI ──► ScheduleTaskUseCase ──► ISchedulerRepository
                │                      │
                │ on_mutation()         │ SQLiteSchedulerRepo
                ▼                      ▼
        SchedulerService          scheduler.db
                │
                ▼
        SchedulerDispatchPorts
         ├── ChannelRouter          → IChannelOutbound (Telegram, gateway, file, null)
         ├── LLMDispatcherAdapter   → AgentRuntime.run_agent
         └── ConsolidationDispatchAdapter → ConsolidateAllAgentsUseCase
```

In the daemon, `on_mutation` is `SchedulerService.invalidate`; the CLI process has no service and
calls `POST /scheduler/reload` instead.

### Wiring (`inaki/scheduler/wiring.py`)

```python
# The scheduler does not know the agents: it receives the dispatcher, the
# consolidator and the reconcilers through SchedulerDispatchPorts.
dispatch = build_dispatch_ports(
    channel_sender=router,            # ChannelRouter (kernel), shared with the bg queue
    llm_dispatcher=dispatcher,        # LLMDispatcherAdapter, ONE instance (locks per scope)
    consolidate_all=consolidate_all,  # ConsolidateAllAgentsUseCase
    reconcilers={agent_id: reconcile_uc, ...},
)
bundle = build_scheduler(global_cfg, dispatch=dispatch)
# bundle.repo / bundle.use_case (on_mutation=service.invalidate) / bundle.service / bundle.reconciler

# Per regular agent (pass 3 of the assembler):
tools.register(build_scheduler_tool(use_case=bundle.use_case, runner=bundle.service, ...))

# Lifecycle (HarnessRuntime):
await startup():  reconcile_builtins(bundle, ...) + bundle.service.start()
await shutdown(): bundle.service.stop()
```
