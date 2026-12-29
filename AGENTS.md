# AGENTS.md — Inaki

Multi-agent AI assistant with hexagonal architecture, RAG memory, scheduling, and agent delegation.

> `CLAUDE.md` is the canonical guidance file and carries the full rule set. This file is
> the condensed version for other agents. When they disagree, `CLAUDE.md` wins.

## Developer Commands

```
pip install -e ".[dev]"          # install + dev deps
ruff check .                     # lint
ruff format .                    # format (line-length 100)
mypy .                           # type check
pytest                           # all tests
pytest -k test_name              # single test
lint-imports                     # dependency law between packages (import-linter)
inaki gen-docs                   # regenerate config-reference.md + global.example.yaml from the schema
```

No Makefile, Taskfile, or CI. All commands are direct.

## Architecture — a modular monolith under `inaki/`

```
inaki/
  shared/         ← Domain primitives every module may use: Message/Role, attachment grammar,
                    ChannelContext, errors, skip marker. Imports NOTHING from the project.
  kernel/         ← The turn: RunAgentUseCase, tool loop, ConversationHistory, the ports it
                    consumes. Three flat levels: domain/ (entities, VOs, services), ports/,
                    and the turn itself at the package root. Never imports a feature module.
  observability/  ← Logging, debug mode, turn traces (ITurnTracer), startup events
  config/         ← Schema (one section per area), 2-layer YAML loader, merge
                    engine, instance home, effective-config use cases, `config` tool, web UI
                    backend (wiring.py), error boundary
  llm/            ← LLM providers (PROVIDER_NAME discovery) + wiring.py
  embedding/      ← e5_onnx / openai providers, cache, model download + wiring.py
  memory/         ← history store, semantic memory, consolidation, reconciliation, tools + wiring.py
  knowledge/      ← RAG over documents: sources, orchestrator, tools + wiring.py
  skills/         ← YAML skills repo + wiring.py
  tools/          ← ITool/ToolResult, ToolRegistry with semantic routing, builtin tools,
                    tool-config store + wiring.py
  extensions/     ← Discovery of user extensions (`<home>/ext/*/manifest.py`)
  scheduler/      ← Harness-global tier: domain (cron), ports, service, SQLite repo, dispatch
                    adapters, the `scheduler` tool split per operation + wiring.py
  agents/         ← Delegation (`delegate` tool, background queue), scope dispatcher,
                    scope registry, ephemeral child, agent avatars + wiring.py
  perception/     ← Photos, faces, scene description, transcription (channel-independent) + wiring.py
  identity/       ← Harness-global tier: users, roles, registration tokens, channel links,
                    the `users` tool + wiring.py
  backup/         ← Export planner, ZIP writer, jobs, the `backup` tool + wiring.py
  channels/       ← One package per channel, each implementing IChannel + IChannelOutbound:
    telegram/     ← bot (composed collaborators), outbound (the transport EDGE), broadcast, files, config
    rest/         ← Admin API (FastAPI) + the config web UI page
    gateway/      ← The `/v1` API for client apps (Android): pairing, sessions, SSE, files,
                    the operator slash panel
    cli/          ← Interactive chat runner (an HTTP client of the daemon)
  app/            ← Composition root: assembly.py (five explicit passes → immutable
                    AgentRuntime/HarnessRuntime), settings.py (config → Settings VOs),
                    bootstrap, runner, reloader, first run, extensions registration,
                    backup catalog/plan/service
  cli/            ← Entry points, one module per command (init, service, chat, daemon,
                    admin, tool, send, scheduler, knowledge, users, agents, gateway,
                    sessions, history, memory, status, logs, backup, config_web)
                    + `_common` and `client` (the daemon HTTP client)
```

**Dependency direction**: `composition root (inaki/app, inaki/cli) → modules → kernel`. Never reversed.

The law between packages is `[tool.importlinter]` in `pyproject.toml`, verified by
`lint-imports` (19 contracts). In words:

- `kernel` knows only `shared` (plus the third-party allowlist `pydantic`, `croniter`, `numpy`,
  guarded as a ratchet by `tests/kernel/test_kernel_third_parties.py` — `KERNEL_THIRD_PARTY_DEBT` stays empty).
- `shared` and `extensions` know nobody in the project.
- Feature modules know the kernel and `shared`; `memory`, `knowledge`, `skills` and `tools`
  may also know `embedding`. `memory`/`knowledge`/`skills` are independent of each other.
  `backup` is stricter: its core knows only `shared`.
- A module's `wiring.py` is the ONLY file in that module allowed to import `inaki.config`
  (declared as `ignore_imports` in its contract) and to call another module's `wiring.py`.
- A channel never imports `inaki.app`, `inaki.cli`, `inaki.identity` or `inaki.backup`; channels are
  independent of each other.
- `inaki/app` and `inaki/cli` may import everything — assembling is their job.

Never fix a violation with `ignore_imports`: use a Settings VO, a structural Protocol, or move
the wiring to the composition root.

**Three structural rules** — read `docs/arquitectura.md` before adding a channel or a stateful resource:

1. **Thin channel** — a capability is implemented ONCE (use case in its module) and exposed via
   an LLM tool plus the single admin tool endpoint (`POST /admin/tool/invoke`, client `inaki tool`).
   A channel only translates its native I/O into a turn. Never re-implement a capability per
   channel. `docs/arquitectura.md` has the step-by-step "how to add a channel". A channel is
   active only when `channels.<name>.enabled` is `true` after the merge
   (`AgentConfig.is_channel_active`); the mere presence of its block never activates it.
2. **Resource tiers** — harness-global singletons (`knowledge`, `scheduler`, `identity`, `faces`/`photos`) live in
   `GlobalConfig` and the `HarnessRuntime`; per-agent resources (`memory`, `history`,
   `channels`, `llm`, `embedding`) live in `AgentConfig` and each `AgentRuntime`. Never a third
   ad-hoc pattern. Isolation of a global resource = another harness process with its own `--home`.
3. **Wiring** — each module assembles itself in its `wiring.py`; use cases receive Settings VOs
   (`inaki/kernel/domain/agent_settings.py`, mapped in `inaki/app/settings.py`),
   never `AgentConfig`. Provider modules own their `Resolved*Config` DTOs.

## Configuration System

Config lives in `~/.inaki/` (the instance home; `--home DIR` / `INAKI_HOME` relocates it whole).
`inaki init` writes it; commands that load the config create `global.yaml` from the schema
defaults if it is missing.

**2-layer merge** (each layer completes or overrides only what it declares):
1. `~/.inaki/config/global.yaml`
2. `~/.inaki/agents/main/<id>/config.yaml` (optional; sub-agents in `agents/sub/<id>/`).
   Each agent is a folder named after its id: `SOUL.md` (required; body = system prompt,
   frontmatter = `name` / `description`) plus the optional `config.yaml` delta and, for main
   agents, an optional private `ext/`.

Credentials live in those same files (mode `600`, gitignored). A field is secret by its mark in
the schema (`secret: True`), not by the file it is written in. `config/tool_config.yaml` is
daemon-owned and does not take part in the merge. Unknown keys abort startup: never remove or
rename a schema field without a migration.

Inspect and edit: `inaki config show --origin` (effective config with the layer each value comes
from) and `inaki config web` (same view, editable per layer, validated with the startup loader;
also served by the daemon at `/admin/config/ui`).

## LLM, Embedding & Transcription Providers

All three are auto-discovered by scanning a package for a module-level `PROVIDER_NAME`
constant. The three registries are **independent** — being available as an LLM does not make a
vendor available for transcription.

- **LLM** (`inaki/llm/`): `anthropic`, `custom`, `deepseek`, `groq`, `ollama`, `openai`,
  `openrouter`. `openai` speaks the Responses API (`/responses`), not `/chat/completions`; the
  `/chat/completions`-dialect ones (`custom`, `deepseek`, `groq`, `openrouter`) share
  `OpenAICompatibleProvider`. One `providers.openai` entry feeds the LLM, embedding,
  transcription and photo-scene `openai` adapters alike.
- **Embedding** (`inaki/embedding/`): `e5_onnx` (local ONNX, downloaded by `inaki init`) and
  `openai`. Dimension is 384 — changing it requires dropping and recreating the memory DB.
- **Transcription** (`inaki/perception/adapters/transcription/`): `groq`, `openai`.

Add a provider by dropping a module in the right package with `PROVIDER_NAME = "{name}"`.

## Memory & History

SQLite databases, by default in `~/.inaki/data/`. A relative `db_filename` hangs from `app.data_dir`
(`DataPath`); the embedding cache path (`embedding.cache_filename`) is anchored to the instance home
instead.

- `inaki.db` — long-term memory with `sqlite-vec` embeddings
- `history.db` — chat history, `agent_state`, conversation identity and instructions, and the face
  metadata side-table
- `scheduler.db` — scheduled tasks and run logs
- `faces.db` — face embeddings FLOAT[512] (created on first use)
- `embedding_cache.db` — embedding cache
- `identity.db` — users, roles, registration tokens and channel links
- `gateway.db` — the Android app: devices, sessions, stored files
- `background_tasks.db` — background delegations
- `telegram_files.db` — files received over Telegram

Consolidation extracts memories from chat history via LLM, embeds them, stores them in the
vector DB, then writes a markdown digest per agent and identity
(`agents/main/<id>/people/<slug>/digest.md`, paths from `inaki/kernel/domain/entity_paths.py`).

## Agent Delegation

`inaki/app/assembly.py` builds every agent draft in pass 1 and wires delegation (the `delegate`
tool) in pass 3, once ALL agents exist. Each delegation builds an **ephemeral one-shot child
resolved against the CALLER** (`inaki.agents.wiring.build_ephemeral_child`): the child inherits the
caller's `llm` by default and operates with the caller's tools/resources, narrowing the visible
subset via `tools.allowed`. `delegate` is async by default (`wait=false`): it queues and returns
`bg-N` immediately. Only sub-agents (`agents/sub/`) can be delegation targets. Recursion
prevention is structural: `delegate` (and `background_tasks`) are filtered from sub-agent schemas.

## Extensions

User extensions live in `<home>/ext/` (`app.ext_dirs`). Each extension needs a `manifest.py`
exposing `TOOLS` (list of classes), `SKILLS` (list of relative file paths) and, optionally,
`KNOWLEDGE_SOURCES`; the contract is
`from inaki.tools import ITool, ToolResult, IToolConfigStore`. Registration happens in
`inaki/app/extensions.py`. A main agent can also carry private extensions in
`<home>/agents/main/<id>/ext/` (loaded after the shared dirs; an extension name may not repeat).

## Testing

- `pytest-asyncio` mode is `"auto"` — no `@pytest.mark.asyncio` needed
- Fixtures in `tests/conftest.py`: `agent_config`, `mock_llm`, `mock_memory`, `mock_embedder`,
  `mock_skills`, `mock_history`, `mock_tools`; `tests/app/conftest.py` has the assembler fakes
- Golden-path tests in `tests/integration/golden/` patch the provider factories
  (`inaki.llm.wiring.LLMProviderFactory.create`, `inaki.embedding.wiring.EmbeddingProviderFactory.create`)
- `tests/config/test_config_docs_drift.py` fails if the generated config docs drift from the schema

## Code Conventions

Identifiers (variables, functions, methods, classes, parameters, attributes, constants and
modules) are **in English**. Comments and docstrings may be in Spanish; user-facing and error
messages stay in Spanish. Persisted or exposed names (DB columns, stored enum values, config
keys, API JSON fields, CLI flags, tool parameters) are not renamed without a migration. Tool `description`
fields are in English (LLM comprehension); `routing_keywords` are multilingual es/en/fr.
Tool results are always `ToolResult` objects. Message roles use the `Role` enum.
Config parameters are documented ONLY in their schema docstring (the docs are generated from it).

## Git Workflow

- Never create a branch without asking for the name first.
- Never commit without showing the commit message for approval.
- Always ask before running `git merge` or `git push`.
- Preferred branch prefixes: `feature/`, `fix/`, `refactor/`, `experiment/`.

## Production Target

Raspberry Pi 5 (4GB RAM, ARM64) via systemd. Install with `pipx install "git+https://github.com/alberto2112/inaki"`,
then `inaki init` and `inaki service install` (the unit is generated from the package;
`MemoryMax=2G`). Config and data under the instance home (`~/.inaki/` by default).

RAM footprint, ARM64 and token cost are first-class constraints — not afterthoughts.

## Technology Stack

| Component | Technology |
|---|---|
| Language | Python 3.11+ |
| Deployment | systemd service (`inaki service install`), pipx |
| LLM providers | OpenRouter, OpenAI, Groq, Ollama, DeepSeek, Anthropic, custom (dynamic discovery) |
| Embeddings | `multilingual-e5-small` (ONNX, 384 dim) · OpenAI (alternative) |
| Vector store | `sqlite-vec` + SQLite3 |
| History | SQLite3 (`aiosqlite`) |
| Config | YAML · 2-layer merge · `pydantic` v2 · `ruamel.yaml` for round-trip edits |
| Config UI | `inaki config web` — one vanilla HTML page served by FastAPI, no build step |
| Tests | `pytest` + `pytest-asyncio` (`auto` mode) · `import-linter` |
| CLI | `typer` + `rich` |
| Inbound Telegram | `python-telegram-bot` v21+ (async) |
| Inbound REST | `FastAPI` + `uvicorn` |
| HTTP client | `httpx` (async) |
| Face recognition | `InsightFace` (optional extra `faces`, lazy-loaded, ~400 MB RAM) |
| Scheduler | `croniter` |
| Voice transcription | Whisper via Groq or OpenAI |

Exact versions and extras live in `pyproject.toml` — that is the source of truth.

---

## References

Full index in `CLAUDE.md` → "Referencias". The essentials:

- **Architecture rules**: `docs/arquitectura.md` — layers, the law, thin channel, resource tiers, wiring, how to add a channel
- **Per-subsystem conventions**: `docs/convenciones.md`
- **Migration history / breaking changes**: `docs/migraciones.md` (`refactor-modular` links every phase of the 2026-09 refactor)
- **Data Model**: `docs/modelo_de_datos.md` — entities, value objects, errors, ports
- **Execution Flow**: `docs/flujo_ejecucion.md` — a turn end to end, plus startup
- **Config**: `docs/configuracion.md` (index) and `docs/config-reference.md` (autogenerated)
- **Scheduler Spec**: `docs/scheduler-spec.md`
- **GitHub**: https://github.com/alberto2112/inaki
