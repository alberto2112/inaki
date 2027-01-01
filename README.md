# Inaki

Personal AI assistant designed to run as a systemd service on a **Raspberry Pi 5 (4GB RAM, ARM64)**. Multi-agent, multi-channel, with long-term memory and a strict hexagonal architecture.

---

## Features

- **Multi-agent** — define multiple agents with independent configs, LLM providers, and personalities
- **Multi-channel** — CLI, Telegram bot, the gateway API for client apps (Android), and the admin REST API simultaneously on the same daemon
- **Long-term memory** — per-scope RAG (SQLite + sqlite-vec) with nightly LLM-powered consolidation and optional memory reconciliation (resolves contradictions and merges outdated facts automatically)
- **Semantic routing** — tools and skills are selected via embedding similarity, not hardcoded lists
- **Scheduler** — one-shot and recurring tasks (cron), managed from the LLM tool, the CLI, Telegram `/scheduler` and the admin API
- **Agent delegation** — agents can delegate to other agents synchronously or in the background
- **Face recognition** — optional InsightFace pipeline for photos sent over Telegram or the client apps (lazy-loaded)
- **Voice transcription** — optional Whisper transcription (OpenAI or Groq) of voice messages from Telegram and the client apps
- **Knowledge sources** — RAG over local documents (Markdown, PDF) with configurable chunking
- **Multi-Pi broadcast** — multiple Inaki instances on the same LAN can collaborate in a shared Telegram group via HMAC-signed TCP
- **Extensions** — drop a `manifest.py` in `~/.inaki/ext/` and the tools/skills are auto-discovered
- **Users and roles** — one identity per person across channels (`inaki users`), with operator and guest roles and a one-time registration token to link Telegram or pair the Android app
- **Instructions per conversation** — a Telegram chat, a group or an app session can carry its own instructions, on top of the agent's prompt
- **Backups** — export the instance, or some agents, to a ZIP from the CLI, the admin web page, the `backup` tool or the Android app; credentials only travel encrypted with a password you choose
- **Config in the browser** — the effective config, with the layer each value comes from, editable per layer (`inaki config web`, or `/admin/config/ui` on the daemon)

---

## Companion repositories

- [inaki-ext](https://github.com/alberto2112/inaki-ext) — extensions (tools and skills) for Inaki
- [inaki-clients](https://github.com/alberto2112/inaki-clients) — clients (Android, desktop in progress) for the gateway API

---

## Architecture

Inaki follows **strict hexagonal (Ports & Adapters)** architecture:

```
inaki/
  shared/       ← Domain primitives shared by every module (Message, attachments, errors)
  observability/← Logging, debug mode, turn traces
  config/       ← Schema (one section per area), 2-layer YAML loader, merge engine
  channels/     ← One package per channel: telegram (bot, outbound, broadcast, files), gateway (the `/v1` API for client apps), rest (admin API), cli (chat)
  cli/          ← Entry points (one module per command)
  app/          ← Assembly (the five passes), runtimes, bootstrap, daemon runner, reloader
  llm/          ← LLM providers (OpenAI-compatible family, Anthropic, Ollama, Responses)
  tools/        ← ToolRegistry with semantic routing, builtin tools, tool-config store
  extensions/   ← Discovery of user extensions (`<home>/ext/*/manifest.py`)
  scheduler/    ← Scheduled tasks: domain, ports, service, SQLite repo, the `scheduler` tool (one object per operation)
  agents/       ← Delegation (`delegate` tool, background queue), per-scope dispatcher, scope registry, agent avatars
  identity/     ← Users, roles, registration tokens and channel links (harness-global)
  backup/       ← Export planner, ZIP writer, jobs and the `backup` tool
  embedding/ memory/ knowledge/ skills/ perception/ ← Feature modules (each with its adapters, use cases and tools)
  kernel/       ← The turn: RunAgentUseCase, tool loop, the ports it consumes, the channel contract
```

A modular monolith under a single namespace: kernel + feature modules + channels + composition root (`inaki/app`, `inaki/cli`). Dependency rules are enforced by `lint-imports` (see `[tool.importlinter]` in `pyproject.toml`).

**Dependency direction is inviolable:** `composition root → modules → kernel`. The kernel never imports a feature module; modules only know the kernel, `inaki/shared` and what their contract allows (a module's `wiring.py` is the only file allowed to read the config). `inaki/app/assembly.py` calls each module's `wiring.py` in five explicit passes and hands back immutable, typed runtimes.

---

## Requirements

- Python 3.11+ and git
- An LLM provider: an API key (Anthropic, OpenAI, OpenRouter, Groq, DeepSeek or an OpenAI-compatible endpoint) or a local Ollama server
- Raspberry Pi 5 recommended (works on any ARM64 or x86-64 Linux machine)
- For embeddings: ONNX model files (`intfloat/multilingual-e5-small`) in `~/.inaki/models/e5-small/` — `inaki init` downloads them
- For face recognition: InsightFace (~400MB RAM when loaded, lazy-loaded on first photo)

---

## Installation

Inaki is a regular Python package with an `inaki` console script. On the Pi (or anywhere), install it isolated with [pipx](https://pipx.pypa.io/) and let the wizard do the rest:

```bash
pipx install "git+https://github.com/alberto2112/inaki"   # add [faces] for face recognition
inaki init                                                  # provider, first agent, Telegram, embeddings model
inaki service install                                       # systemd unit (prints the sudo steps)
```

`inaki init` asks a handful of sequential questions, writes `~/.inaki/config/global.yaml` and the first agent YAML through the same config use cases every other editor uses, validates the result with the **same loader the daemon boots with**, and offers to download the local embeddings model (`intfloat/multilingual-e5-small`, ~470 MB) into `~/.inaki/models/e5-small/`. When you configure Telegram it also offers to create your operator user (see [Registering an operator](#registering-an-operator)). Re-running it is safe: it asks before replacing a credential or creating another agent.

**Prefer a browser?** Skip `inaki init`: start `inaki daemon` (or install the service) on an instance with no agents and it serves a first-run page instead of exiting. The terminal (or `journalctl -u inaki`, or the container log) prints the address and a one-time access code:

```
Inaki sin configurar. Abre en tu navegador:

  http://<pi-address>:6497/setup

Código de acceso: 482 913
```

The page asks for the AI provider and its key (with a real test call), the assistant's name and tone and your name (which becomes the operator user), downloads the embeddings model in the background (a collapsed "Embeddings" option points embeddings at an inference server instead — provider, base URL, API key — and skips the 470 MB download), and ends with a QR to pair the Android app — the QR carries this machine's address, so there is nothing to type on the phone. So that the phone can reach it, this route enables the gateway channel for the new agent and sets `listeners.gateway.host: 0.0.0.0` (LAN). When it finishes, the daemon carries on with its normal start in the same process. The page listens on every interface over plain HTTP on `admin.port` and shows nothing until the code is entered; five wrong attempts rotate the code. It exists only while the instance has no agents.

Face recognition (`photos.enabled`) needs `insightface`, which compiles on ARM, so it is an **optional extra**: `pipx install "inaki[faces] @ git+https://github.com/alberto2112/inaki"`. With photos enabled and the extra missing, the daemon starts without photos and logs an `ERROR` saying so.

> **Requirements for the pipx route**: Python **3.11+** and a modern pipx (1.1+). The pipx shipped by Debian 10/11 runs on the system Python 3.7/3.9 and cannot even parse the `[faces]` extra — it creates a venv literally named `.[faces]`. On an old OS, either upgrade it (Debian 12 ships Python 3.11) or use the clone route below with a Python you install yourself (for example `uv venv --python 3.12 .venv`).

### From a clone (a Pi you update with `git pull`)

If the repo lives on the machine, skip pipx and use an **editable venv inside the repo**: `git pull` updates the code in place, and the systemd unit points at that venv's interpreter.

```bash
git clone https://github.com/alberto2112/inaki.git ~/python/inaki
cd ~/python/inaki
python3 -m venv .venv && .venv/bin/pip install --upgrade pip
.venv/bin/pip install -e ".[faces]"      # drop [faces] without face recognition; add ,dev for development
.venv/bin/inaki init
.venv/bin/inaki service install          # the unit's ExecStart is this venv's inaki, absolute path
ln -sfn ~/python/inaki/.venv/bin/inaki ~/.local/bin/inaki   # for your shell; the daemon never needs PATH
```

After a `git pull`, code changes are live on the next restart. When `pyproject.toml` changes its dependencies, run `.venv/bin/pip install -e ".[faces]"` again (with pipx: `pipx reinstall inaki`). For development, add the `dev` extra: `pip install -e ".[dev]"`.

### Registering an operator

Who may talk to the bot is not declared in any YAML: it comes from the users in `~/.inaki/data/identity.db`. Until a user is linked, the bot answers private messages only with "No te conozco" and runs no turn. An **operator** is a linked user with the `operator` role (the other role is `guest`); in a private chat it can use the operator-only tools and slash commands. Groups never have an operator.

`inaki init` offers to create your operator when it configures Telegram. To do it by hand (no daemon needed, it writes `identity.db` directly):

```bash
inaki users add alice --operator               # optional: --nombre "Alice", --agents general,dev, --qr
```

It prints a one-time **registration token** (`XXXX-XXXX`). Link your account by sending it to the bot in a private chat, or open `https://t.me/<your_bot>?start=<token>`. The bot deletes the message with the token and, from then on, recognizes you as that user.

- The token lasts 24 hours (`identity.token_ttl_invitacion_hours`) and works once. Issuing a new one invalidates the pending one: `inaki users token alice`.
- For the Android app (gateway channel), add `--qr`: it also draws the pairing QR with the server fingerprint (see [`docs/canal-gateway.md`](docs/canal-gateway.md)).
- Promote or demote an existing user with `inaki users role <id> operator|guest`; `inaki users revoke <id>` cuts its access, `inaki users remove <id>` deletes it with its tokens and links (history and memories stay).
- `inaki users list` shows every user with its role and allowed agents.

### First chat

The terminal chat, and the `reload`, `consolidate`, `inspect`, `tool` and `send` commands, talk to the running daemon through the admin API, which rejects them until `admin.auth_key` is set. Neither `inaki init` nor the first-run page sets it. Add one to `~/.inaki/config/global.yaml`:

```yaml
admin:
  auth_key: "<long-random-string>"   # e.g. python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Then (re)start the daemon (`sudo systemctl restart inaki`, or run `inaki daemon` in another terminal if you have not installed the service) and run `inaki` to chat with the default agent. On Telegram, once your account is linked, just write to the bot.

## Configuration

All user data lives in **`~/.inaki/`** (never inside the repo). On first run, the directory and a starter config are bootstrapped automatically.

```
~/.inaki/
├── config/
│   ├── global.yaml              # Global defaults (LLM, memory, embedding…) + API keys
│   │                            # mode 600 — never commit this
│   └── tool_config.yaml         # Tool credentials (daemon-owned)
├── secret.key                   # Key that encrypts those credentials — back it up
├── agents/
│   ├── main/
│   │   └── general/             # One folder per agent; the folder name is the agent id
│   │       │                    #   also people/, groups/ and channels/: what it knows per person or chat
│   │       │                    #   (hot memory, digests, instructions — docs/contexto-por-entidad.md)
│   │       ├── SOUL.md          # System prompt (+ optional name/description frontmatter)
│   │       ├── config.yaml      # Optional overrides + its tokens — mode 600, never commit
│   │       └── ext/             # Optional extensions private to this agent
│   └── sub/                     # Sub-agents (same shape; no ext/)
├── data/                        # app.data_dir
│   ├── inaki.db                 # Long-term memory (SQLite + sqlite-vec)
│   ├── history.db               # Conversation history
│   ├── identity.db              # Users, roles, tokens and channel links
│   ├── scheduler.db             # Scheduled tasks
│   ├── gateway.db               # Android app: devices, sessions, files
│   ├── background_tasks.db      # Background delegations
│   ├── telegram_files.db        # Files received over Telegram
│   ├── faces.db                 # Face recognition DB (created on first photo)
│   ├── embedding_cache.db       # Embedding cache
│   └── gateway_tls/             # TLS certificate of the gateway listener
├── knowledge/                   # Indexes of the knowledge sources
├── models/
│   └── e5-small/                # ONNX embedding model
│       ├── model.onnx
│       └── tokenizer.json
├── backups/                     # Export ZIPs made by the daemon (deleted after backup.retention_days)
└── ext/                         # User extensions (app.ext_dirs)
```

### Config merging

Config is resolved via a **2-layer YAML merge** (each layer overrides only what it defines):

```
global.yaml  →  agents/main/<id>/config.yaml
```

Credentials (provider `api_key`s, Telegram tokens, `admin.auth_key`) live in those same two files, which are created with mode `600` — **neither is committable**. "Secret" is a mark in the Pydantic schema, not a separate file: it is what makes `inaki config show` redact the field. The old `*.secrets.yaml` sidecars are no longer read or migrated (see [`migraciones-retiradas`](docs/migraciones.md#migraciones-retiradas)).

`tool_config.yaml` is **not part of this merge** — it is daemon-owned (written at runtime when tools store credentials) and read directly by the `YamlToolConfigStore`. Sensitive fields are stored with Fernet encryption (`enc:` prefix) using `~/.inaki/secret.key`.

See [`config/global.example.yaml`](config/global.example.yaml) for the full annotated reference — every parameter is documented there.

### Minimal config example

`~/.inaki/config/global.yaml`:
```yaml
app:
  default_agent: general

admin:
  auth_key: "<long-random-string>"   # needed by the CLI chat and the admin API

providers:
  openrouter:
    api_key: "sk-or-..."   # credential — this file is never committed

llm:
  provider: openrouter
  model: anthropic/claude-haiku-5.5
  temperature: 0.7
  max_tokens: 2048

embedding:
  provider: e5_onnx
  model_dirname: models/e5-small
  dimension: 384
```

`~/.inaki/agents/main/general/SOUL.md` (required — the body is the system prompt; the folder name is the agent id):
```markdown
---
name: Inaki
description: Personal general-purpose assistant
---
You are Inaki, a personal AI assistant.
```

`~/.inaki/agents/main/general/config.yaml` (optional — only what differs from `global.yaml`):
```yaml
llm:
  temperature: 0.3
```

---

## Usage

```bash
inaki                            # Interactive CLI (default agent)
inaki chat --agent dev           # Interactive CLI with a specific agent
inaki chat --agent list          # List all configured agents
inaki daemon                     # Run the daemon in the foreground: all agents and channels
inaki reload                     # Hot-reload daemon (closes channels, reloads config, restarts)
inaki consolidate                # Run memory consolidation for all agents
inaki consolidate --agent dev    # Consolidate a single agent
inaki inspect "query"            # Inspect RAG pipeline for a message (no LLM call)
inaki scheduler list             # List scheduled tasks
inaki knowledge list             # List configured knowledge sources
inaki users add alberto --operator   # Create a user (no daemon needed); prints the registration token
inaki users list                 # Users; also: token, show, links, unlink, role, agents, rename, revoke
inaki agents avatar set dev photo.png  # Agent picture, stored in its folder (no daemon needed); `rm dev` removes it
inaki config show --origin       # Effective config with the layer each value comes from
inaki config web                 # Same view, editable per layer, in the browser (no daemon needed; loopback, no auth)
inaki config web --host 0.0.0.0  # Reachable from the LAN: requires admin.auth_key (same key as the admin API)
inaki config get llm.model       # A single effective value
inaki status                     # Service, daemon, channels, next tasks, disk and memory
inaki logs --since "1 hour ago"  # Service log
inaki history search "text"      # Stored conversations, read-only; also: last, export
inaki memory list --user alice   # What the agents remember; also: search, show, delete
inaki sessions list --unread     # Gateway sessions; also: create, find, show, mark
inaki sessions instructions telegram:<chat_id> --set "Answer in English"  # Instructions for one conversation
inaki backup inspect             # What can be exported: sizes, rows per agent, dependencies
inaki backup export              # The whole instance to a ZIP (or --agent X…); see docs/backup.md
inaki tool <name> --json '{...}' # Run any tool on the daemon, exactly as the LLM would
inaki send telegram:<chat_id> --text "hi"  # Send a message through a channel (also --photo, --file…)
inaki gateway fingerprint        # The gateway TLS certificate fingerprint, to check a pairing
```

### Remote mode

To manage a Pi from your laptop, let the daemon listen on the LAN (`admin.host: 0.0.0.0` plus `admin.auth_key` in `global.yaml`, then restart) and open `http://<pi>:6497/admin/config/ui`; the page asks for the key once. The CLI reaches the same daemon with `--remote`:

```bash
inaki --remote http://raspi.local:6497 chat
inaki --remote http://raspi.local:6497 --remote-key MY_KEY chat
```

`--remote` works with `chat`, `--task`, `inspect`, `reload`, `consolidate`, `tool` and `send`. The commands that act on the local instance (`config`, `users`, `scheduler`, `backup`…) fail with `--remote` instead of ignoring it.

Set `INAKI_REMOTE` to avoid typing the flag every time; unset it to use the local commands.

---

## Channels

Each agent can expose multiple inbound channels simultaneously. Channels are configured per-agent in `agents/main/<id>/config.yaml` under the `channels:` key. A channel is active only when its effective `enabled` is `true` (default `false`): a `channels:` block in `global.yaml` can hold shared defaults without turning anything on, and each agent enables the channels it needs. Details: [`docs/configuracion.md`](docs/configuracion.md#activar-un-canal).

### Telegram

```yaml
# agents/main/general/config.yaml  (mode 600 — never commit it, the token lives here)
channels:
  telegram:
    enabled: true                     # Off by default. The agent value overrides global.yaml
    token: "7xxxxxxx:AAF..."          # Bot token from BotFather (required when enabled)
                                      # Who may talk in private is decided by user identity, not by this file:
                                      #   inaki users add alice --operator   # prints a one-time registration token
                                      # then send the token to the bot in a private chat (or open t.me/<bot>?start=<token>).
                                      # Unlinked senders only get "No te conozco". Operators are linked users with the operator role.
    allowed_chat_ids: []              # Allowed group chat IDs (negative numbers).
                                      # Empty list = bot does NOT respond in groups.
    reactions: true
```

Voice notes are transcribed only when the agent has `transcription.enabled: true` (off by
default); the provider can be declared once in the global `transcription:` block.

### Gateway (client apps)

The `gateway` channel serves the client apps (today, the Android and desktop apps) through its own `/v1` API (REST + SSE): persistent sessions, an inbox for proactive messages, ephemeral chats whose context lives only on the device, media, and device tools, which each client declares itself (for example `notify`, `get_location` or `run_on_user_computer`).

```yaml
# agents/main/general/config.yaml — `enabled` makes the agent reachable from the app
channels:
  gateway:
    enabled: true

# global.yaml — optional; one listener per process (defaults shown)
listeners:
  gateway:
    host: 127.0.0.1
    port: 6510
```

The app lists only the agents that have the channel enabled, and the listener opens when at least one does; `listeners.gateway` configures the server and has no switch of its own. Setting `channels.gateway.enabled: true` in `global.yaml` exposes every main agent.

The listener serves HTTPS with a self-signed certificate, never mounts `/admin` and is meant to sit behind a tunnel (e.g. Cloudflare Tunnel). Devices pair by redeeming a registration token: `inaki users add <id> --qr` prints the pairing QR with the server fingerprint. Full reference: [`docs/canal-gateway.md`](docs/canal-gateway.md).

### REST API

Everything under `/admin` lives on the admin server (single port, routed by `agent_id`, auth via `X-Admin-Key`); the gateway serves `/v1` on its own listener (see above):

`POST /admin/chat/turn` — send a message and get a response.  
`GET /admin/agents` — registered agent ids · `GET /admin/agent/info` — agent metadata.  
`GET /admin/chat/history` — conversation history.

See [`docs/admin-api.md`](docs/admin-api.md) for the rest of the endpoints.

### Multi-Pi broadcast

Multiple Inaki instances on the same LAN can share a Telegram group conversation via a HMAC-signed TCP side-channel (the Bot API does not deliver messages from other bots). One instance acts as the server (`broadcast.server`), the others as clients (`broadcast.client`). See [`docs/broadcast-smoke.md`](docs/broadcast-smoke.md).

---

## Extensions

Drop a folder in `~/.inaki/ext/` (`app.ext_dirs`) with a `manifest.py` and your tools/skills are auto-discovered at startup. No registration needed.

```
~/.inaki/ext/
├── my_extension/
│   ├── manifest.py       # Declares TOOLS, SKILLS and KNOWLEDGE_SOURCES (all optional)
│   ├── my_tool.py        # Implements ITool
│   └── my_skill.yaml     # Skill instructions injected in system prompt
```

To keep an extension private to one agent, put it in `~/.inaki/agents/main/<id>/ext/` instead. It is loaded after the shared directories, and an extension name may not repeat between them (startup error).

### Tool Config Protocol

Tools that need user-configured credentials (API keys, passwords, etc.) can opt into the Tool Config Protocol by declaring a `config_namespace` class attribute. The tools module's wiring injects a `config_store: IToolConfigStore` so the tool can persist and retrieve its settings conversationally:

```python
class MyTool(ITool):
    config_namespace = "my_tool"   # namespace in tool_config.yaml

    def __init__(self, config_store: IToolConfigStore):
        self._store = config_store

    async def execute(self, ...):
        cfg = self._store.get(self.config_namespace)
        # cfg["api_key"] etc.
```

A tool that also exposes a `configure` operation lets the agent set its credentials at runtime ("set my_tool api_key to …"). They persist in `~/.inaki/config/tool_config.yaml` across daemon restarts, and the fields the tool marks as sensitive are encrypted at rest. No separate YAML file or `CryptoService` needed.

See [`docs/tools_y_skills.md`](docs/tools_y_skills.md) for conventions.

---

## Deployment on Raspberry Pi 5

```bash
inaki service install          # generates the unit; without root it prints the exact sudo steps
sudo systemctl status inaki
journalctl -u inaki -f
inaki service uninstall
```

`inaki service install` renders `/etc/systemd/system/inaki.service` from a template shipped **inside the package**, with the absolute path of the `inaki` executable that ran the command (a repo venv or a pipx venv alike), the invoking user and group, and `Environment=INAKI_HOME=<home>` so the daemon runs the same instance your shell sees. It never depends on `PATH`: systemd does not read `.bashrc` or `.profile`. Run without root it writes the unit to `~/.inaki/inaki.service` and prints the three `sudo` commands; run with `sudo` (use the full path to the executable, e.g. `sudo "$(command -v inaki)" service install`) it installs, enables and restarts the service itself.

`--print` only shows the rendered unit. `--link-cli` additionally symlinks the CLI to `/usr/local/bin/inaki`. That is opt-in on purpose: `/usr/local/bin` is in systemd's minimal `PATH`, so the link makes the whole harness (`inaki scheduler`, `inaki knowledge`, `inaki tool`, …) reachable from the agent's `shell_exec` tool. Prefer capabilities as tools; `shell_exec` reaching for the CLI is usually a smell. Your login shell already finds `inaki` through pipx's `~/.local/bin` (or the venv), no link needed.

Running a second, isolated instance: install the unit under another name with its own home (`inaki --home /srv/inaki-b service install --print > inaki-b.service`, then edit `admin.port`, `listeners.gateway.port` and `broadcast.server.port` in that home's YAML so they do not collide).

---

## Development

```bash
pip install -e ".[dev]"

ruff check .          # Lint
ruff format .         # Format (line-length 100)
mypy .                # Type check
lint-imports          # Dependency rules between layers

pytest                        # All tests
pytest tests/kernel/          # One area (tests mirror the package layout)
pytest tests/integration/     # Integration tests (real SQLite)
pytest -k test_name           # Single test
```

`pytest-asyncio` is configured in `auto` mode — no `@pytest.mark.asyncio` decorator needed.

Shared fixtures in [`tests/conftest.py`](tests/conftest.py): `agent_config`, `mock_llm`, `mock_memory`, `mock_embedder`, `mock_skills`, `mock_history`, `mock_tools`.

---

## Documentation

The documents under `docs/` are mostly in Spanish.

| Doc | What it covers |
|-----|---------------|
| [`docs/arquitectura.md`](docs/arquitectura.md) | Structural rules: layers, thin channel, resource tiers, wiring |
| [`docs/flujo_ejecucion.md`](docs/flujo_ejecucion.md) | A turn end to end, plus startup and bootstrap |
| [`docs/configuracion.md`](docs/configuracion.md) | Config — index and entry point |
| [`docs/config-reference.md`](docs/config-reference.md) | Config — every field (autogenerated) |
| [`docs/canal-gateway.md`](docs/canal-gateway.md) | Gateway channel: `/v1` API, pairing, SSE contract |
| [`docs/scheduler-spec.md`](docs/scheduler-spec.md) | Scheduler design |
| [`docs/face-recognition.md`](docs/face-recognition.md) | Face recognition pipeline |
| [`docs/backup.md`](docs/backup.md) | Backups: the ZIP format, what travels and what does not |
| [`docs/broadcast-smoke.md`](docs/broadcast-smoke.md) | Multi-Pi broadcast smoke test |
| [`docs/diagnostico-cli.md`](docs/diagnostico-cli.md) | Diagnostics from the terminal |
| [`docs/contexto-por-entidad.md`](docs/contexto-por-entidad.md) | Channel instructions, conversation instructions and hot memory |
| [`docs/migraciones.md`](docs/migraciones.md) | Breaking changes and operator actions, by date |
| [`CHANGELOG.md`](CHANGELOG.md) | What changed in each version |

---

## License

Copyright 2026 © Alberto Hernández.

[Polyform Noncommercial License 1.0.0](LICENSE) — free to use, clone, and modify for any non-commercial purpose. Commercial use is not permitted.
