# Tools and Skills — Structure and Conventions

This document covers the two agent extension mechanisms: **tools** (functions invocable by the LLM) and **skills** (instructions injected into the system prompt). They are distinct concepts with distinct lifecycles.

---

## Comparison Table

| Aspect | Tools | Skills |
|--------|-------|--------|
| Location | `inaki/tools/builtin/` (core) or `<home>/ext/<x>/` (extensions); a feature module's tools live in that module (e.g. `inaki/memory/tools/`, `inaki/knowledge/tools/`, `inaki/channels/telegram/tools/`) | `<home>/ext/<x>/` (a YAML file listed in the `SKILLS` of its `manifest.py`) |
| Base interface | `ITool` + `IToolExecutor` | `ISkillRepository` |
| Registration | Builtins: the owning module's `wiring.py` builds them and the composition root registers them. Extensions: the `TOOLS` list of their `manifest.py` | Declared in the `SKILLS` list of the extension's `manifest.py` (`inaki/extensions/loader.py`) |
| Invocable by the LLM | Yes (function calling) | No (text only in the prompt) |
| Semantic routing | Yes (cosine similarity) | Yes (cosine similarity) |
| Configuration | Class attributes, or the [Tool Config Protocol](tool-config-protocol.md) (`config_namespace` → `config/tool_config.yaml`) for extension tools | Routing settings under `skills:` in the YAML config |

---

## Tools

### Interface

```python
# inaki/kernel/ports/tool_port.py

class ITool(ABC):
    name: str              # snake_case, e.g.: "shell_exec"
    description: str       # What it does — read by the LLM
    parameters_schema: dict  # JSON Schema (OpenAI function calling format)
    routing_keywords: str = ""  # Multilingual triggers — ONLY for routing embedding, never sent to the LLM
    requires_operator: bool = False  # True → runs only in an operator turn (see below)
    unlocked_operations: frozenset[str] = frozenset()  # operations that run WITHOUT an operator even if the tool is requires_operator
    operation_param: str | None = None  # parameter that dispatches the operation (almost always "operation")
    config_namespace: str = ""  # Tool Config Protocol: `tool_config.<namespace>` block (see tool-config-protocol.md)
    trace_operations: frozenset[str] = frozenset()  # operations that leave a trace outside the conversation (an ephemeral turn rejects them)
    aliases: frozenset[str] = frozenset()  # names models invent for this tool, never sent to the LLM (see below)
    interruptible: bool = False  # True → /stop may cut it mid-run (see below)

    def operation_of(self, kwargs) -> str | None: ...  # the requested operation, normalized (dispatch and authorization)
    def leaves_trace(self, kwargs) -> bool: ...  # True if THIS call leaves a trace (by default, per `trace_operations`)
    def can_interrupt(self, kwargs) -> bool: ...  # True if /stop may cut THIS call (by default, `interruptible`)
    def available(self) -> bool: ...  # False → the kernel leaves it out of THIS turn's schemas (default True)

    async def execute(self, **kwargs) -> ToolResult: ...


class ToolResult(BaseModel):
    tool_name: str
    output: str
    success: bool
    error: str | None = None
    retryable: bool = True
```

### Privileged tools (`requires_operator`)

A tool that changes the state of the system and must run only when the operator asks for it
(the real case is the `set` operation of `config`) declares `requires_operator = True` on the class:

```python
class MyOperatorTool(ITool):
    name = "my_tool"
    requires_operator = True
    ...
```

The tool only DECLARES. The channel decides whether the turn is an operator turn (`is_operator`,
a flag passed through `RunAgentUseCase.execute`), and the executor
(`IToolExecutor.execute(name, args, *, operator)`) rejects the call with a
`ToolResult(success=False, retryable=False)` before running the tool when it is not. Every
caller passes `operator`, which has no default. Therefore:

- **Do not read `ChannelContext` or a `ContextVar` to decide whether to run.** Synchronous
  delegation runs inside the parent's turn and would inherit that context; the kernel already
  covers the case, and the scheduler, `agent_send`, delegation and one-shots are never operator
  turns. You may read the context for something else (which chat to notify), never to
  authorize yourself.
- Telegram: operator = private chat ∧ linked user ∧ `role == operator` ∧ not revoked
  (`IIdentityGate.resolver`, per message). There are no id lists in the channel config: who is
  speaking and who is in charge come from the user record (`inaki users add <id> --operator`).
  Gateway: the role of the user who owns the turn. REST/CLI: operator by admin key. Groups: never.
- `POST /admin/tool/invoke` does not go through the tool loop (there is no turn): it is
  authenticated by the admin key, so it passes `operator=True`. The slash commands of Telegram
  and the gateway pass the role of the user who sends them.
- An extension tool whose name collides with an already registered one is skipped with a WARNING
  (`register_extensions`, `inaki/app/extensions.py`): builtins win and a privileged one keeps
  its privilege. Only a direct `ToolRegistry.register` overwrites an existing tool; if the
  overwrite loses privilege, the registry logs a WARNING that says so.
- A privileged tool that, in addition, a delegation child must not see goes into
  `_TOOLS_EXCLUDED_FROM_CHILD` (`inaki/kernel/run_agent_one_shot.py`). This is unnecessary when
  the child may see the tool and it is enough for the kernel to reject the protected operation
  (the case of `config`: the child is never an operator turn, so `set` does not run, but
  `get`/`list` do).

#### Per-operation privilege (`unlocked_operations`)

A multi-operation tool often has harmless read operations and others that write. Protecting the
whole tool would force splitting it in two; instead, you declare which operations run WITHOUT an
operator and the rest stay protected. The real example is `config`
(`inaki/config/tools/config_tool.py`): `get` and `list` are open to any turn, `set` is
operator-only. Simplified:

```python
class ConfigTool(ITool):
    name = "config"
    requires_operator = True
    operation_param = "operation"            # the schema parameter that dispatches
    unlocked_operations = frozenset({"get", "list"})   # `set` stays protected
    parameters_schema = {
        "type": "object",
        "properties": {
            "operation": {"type": "string", "enum": ["get", "list", "set"]},
            # ...
        },
        "required": ["operation"],
    }

    async def execute(self, **kwargs) -> ToolResult:
        # Dispatch and authorization use the SAME function: they cannot diverge.
        operation = self.operation_of(kwargs)
        ...
```

Rules:

- **Dispatch with `self.operation_of(kwargs)`**, not with your own `kwargs.get("operation")`.
  `ToolRegistry.requires_operator(tool_name, kwargs)` authorizes with that function (`strip` +
  `lower`); if you dispatch with another one, a variant that one sees differently from the other
  is a hole.
- `None` (parameter missing or empty) is **never** unlocked: it fails closed. An empty
  `unlocked_operations` with `requires_operator = True` means the whole tool is protected.
- `ToolRegistry.register` validates the declaration and raises `ValueError` (with the tool name)
  if `unlocked_operations` is not empty and: `requires_operator` is `False`, `operation_param`
  is `None`, or some operation is not in the `enum` of
  `parameters_schema["properties"][operation_param]`.
- The three attributes can be set per INSTANCE in `__init__`. `config` does so: without the write
  dependencies (sub-agents, `inaki chat`) it is built read-only (enum `get`/`list`,
  `requires_operator = False`, no `unlocked_operations`), and the registry validates it all the same.
- The kernel's rejection names the operation (the message reads
  `la operación 'set' de la tool 'config'`), so the LLM knows which part of the tool it cannot ask for.
- The WARNING on overwrite by name (a direct `register` over an existing tool) also covers losing
  per-operation privilege: a tool that overwrites a privileged one and unlocks operations the
  previous one protected is logged.
- An extension tool with an inconsistent declaration does not break startup: `register_extensions`
  catches the `ValueError`, skips it with a WARNING and the daemon carries on (a tool that does
  not exist cannot run).

### Traces and availability

- **`trace_operations`** is the twin of `requires_operator` for ephemeral turns: it declares which
  operations leave a trace outside the conversation (writing memory, scheduling, delegating in the
  background). The channel decides whether the turn may leave a trace and the kernel enforces it in
  the tool loop. It requires `operation_param` and that each operation is in the parameter's `enum`
  (`ToolRegistry.register` validates it like the privilege). A missing operation counts as leaving
  a trace: it fails closed. `scheduler` declares it for
  `create`/`update`/`delete`/`enable`/`disable`/`run`.
- **`available()`** returns `False` when the tool cannot serve in THIS turn (for example a device
  tool with no device connected). The kernel asks once per turn
  (`IToolExecutor.unavailable_names()`) and leaves it out of the schemas: routing, pinned,
  override, page-in and sub-agents. **It is not access control**: page-in lets the model call any
  registered tool by name, so the tool must still reject the call when executed.

### Interruptible by stop (`interruptible`)

A tool that takes a while declares `interruptible = True` and `/stop` cuts it mid-run; if it only
tolerates that in some calls, override `can_interrupt(kwargs)`. Without declaring it, `/stop` waits
for it to finish.

- The cut arrives as a `CancelledError` at whatever `await` the tool is on. Do not catch it without
  re-raising, and release there whatever is still alive: a subprocess must be killed by hand (see
  `shell_exec` in [inaki-ext](https://github.com/alberto2112/inaki-ext)). It has 5 s; after that the
  turn closes without it.
- Work running in a thread (`asyncio.to_thread`) cannot be cut: it runs to the end.
- The LLM is told the tool may have partially run.

### Invented names (`aliases`)

Some models call a tool by the name it has in other agents (`bash`, `run_command`) instead of its
own. `aliases` lists those names, and the tool loop replaces them with `name`:

- **Before persisting the call**, so the invented name does not stay in the history for the model
  to copy in later turns. Privilege, traces and the circuit breaker only see the real name.
- **Only towards a tool within reach of the turn** (visible or available through page-in). A
  sub-agent without the tool in `tools.allowed` does not get it through an alias.
- A real name always wins over an alias. If two tools declare the same alias, the first one
  registered keeps it and the other logs a WARNING.
- Slash commands and `/admin/tool/invoke` do not resolve aliases: they take real names.

A model that knows the tool by another name may also bring other argument names. Reject the ones
you do not know instead of swallowing them in `**kwargs`.

### Naming Conventions

| Element | Convention | Example |
|---------|-----------|---------|
| File | `<name>.py` in `inaki/tools/builtin/` (or `tool.py` in an extension) | `read_file.py` |
| Class | `<Name>Tool` | `ReadFileTool` |
| `ITool.name` | snake_case | `"read_file"` |

### Minimal Example

```python
# <home>/ext/echo/tool.py  (a builtin imports exactly the same way)
from inaki.tools import ITool, ToolResult


class EchoTool(ITool):
    name = "echo"
    description = "Echo back the text it receives. Useful for debugging."
    parameters_schema = {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "The text to echo",
            },
        },
        "required": ["text"],
    }

    async def execute(self, text: str, **kwargs) -> ToolResult:
        return ToolResult(
            tool_name=self.name,
            output=text,
            success=True,
        )
```

Always accept `**kwargs` in `execute` to silently ignore unknown parameters without breaking.

### Registration

A builtin tool is built by the `wiring.py` of the module that owns it and registered by the composition root. For a generic tool, add it to the list in `inaki/tools/wiring.py`:

```python
# inaki/tools/wiring.py

def build_builtin_tools(cfg, *, workspace) -> list[ITool]:
    containment = cfg.workspace.containment
    return [
        ReadFileTool(workspace=workspace, containment=containment),
        WriteFileTool(workspace=workspace, containment=containment),
        PatchFileTool(workspace=workspace, containment=containment),
        EditFileTool(workspace=workspace, containment=containment),
    ]
```

A tool that belongs to a feature (memory, knowledge, perception, a channel) goes in that module's `wiring.py` instead. There is no automatic discovery for builtins. If it's not built by a wiring, it doesn't exist. Extensions are the exception: their `manifest.py` is auto-discovered.

### Packaging an extension

An extension is a directory with a `manifest.py` inside one of the `app.ext_dirs` (`<home>/ext` by default). The echo tool above and the [echo skill](#yaml-structure) below fit in one:

```
<home>/ext/echo/
├── manifest.py
├── tool.py
└── echo.yaml
```

```python
# <home>/ext/echo/manifest.py
from ext.echo.tool import EchoTool

TOOLS = [EchoTool]        # ITool classes, not instances
SKILLS = ["echo.yaml"]    # paths relative to the extension directory
```

The import is `ext.<name>` because the parent of the extensions directory is added to `sys.path`. Both lists are optional (a manifest may also declare `KNOWLEDGE_SOURCES`, see [`knowledge.md`](knowledge.md)). A manifest that fails to import is logged with a WARNING and skipped. A tool class is instantiated with no arguments, or with `config_store` if it declares `config_namespace`. Extensions are loaded when the agent is built, so a new one needs a reload or restart.

### Tool Semantic Routing

When the number of tools exceeds `tools.semantic_routing_min_tools` (config), the registry embeds each tool and uses cosine similarity to select the most relevant ones for the current query. At or below the threshold, all tools are sent. This is NOT RAG — it is dynamic capability selection; real RAG (external knowledge retrieval) lives under `knowledge:`. The full pipeline (pinned tools, sticky selection, page-in) is described in [`semantic-routing.md`](semantic-routing.md).

```yaml
# config/global.yaml
tools:
  semantic_routing_min_tools: 10   # Activates routing if there are more than N tools
  semantic_routing_top_k: 5        # How many tools to send to the LLM
  tool_call_max_iterations: 5
```

#### `routing_keywords` — improving cross-lingual retrieval

The text the registry embeds is **not** just `description`. It is `description` **concatenated with `routing_keywords`** (`inaki/tools/registry.py::_ensure_embeddings`). The distinction matters:

- **`description`** → sent to the LLM in the function-calling schema. Written in **English** for optimal LLM comprehension.
- **`routing_keywords`** → **never** reaches the LLM. Concatenated with `description` **only** to build the embedding used for cosine matching.

Why two fields? `multilingual-e5-small` matches a query against text far better **within the same language** than across languages. If your users speak Spanish but the `description` is in English, the cosine similarity suffers. `routing_keywords` lets you add multilingual triggers (es/en/fr) that mirror how a human actually phrases the intent — so the Spanish query "busca en internet" matches the `web_search` tool (an extension in [inaki-ext](https://github.com/alberto2112/inaki-ext)) even though its `description` is English.

```python
class WebSearchTool(ITool):
    name = "web_search"
    description = "Search the web for current information..."   # English → LLM reads this
    routing_keywords = (                                        # Multilingual → only embedded
        "busca en internet, googlea, últimas noticias, cotización, clima. "
        "search the web, look it up online, latest news, current price. "
        "cherche sur internet, dernières nouvelles, prix actuel."
    )
```

Conventions:

- **Default is `""`** → tools that don't define it embed only their `description` (100% backward-compatible). Use this for tools the LLM selects by **reasoning** (filesystem tools, `delegate`).
- **Define it** for tools users invoke with **natural language** (`scheduler`, `web_search`, `memory`, `knowledge_search`).
- The embedding **cache hash includes both fields** — changing `description` OR `routing_keywords` invalidates the cache and recomputes the embedding.

---

## Skills

Skills are instructions for the LLM, not functions. They are injected into the system prompt as text. The LLM reads them to know what tools it has available or how to behave in certain contexts.

### YAML Structure

```yaml
# <home>/ext/echo/echo.yaml
id: "echo"
name: "Debug echo"
description: "Echo back the received text to check that the pipeline works"
instructions: |
  When the user asks to check that the tools work,
  call the `echo` tool with their message and confirm the result.
tags:
  - "debugging"
  - "testing"
```

No field is strictly required by the loader: `id` and `name` default to the file name, `description` and `instructions` to an empty string and `tags` to an empty list. In practice set `id`, `name` and `description` — the routing embeds `name`, `description` and `tags`. `instructions` supports Markdown.

### Naming Conventions

| Element | Convention | Example |
|---------|-----------|---------|
| File | `<name>.yaml` | `echo.yaml` |
| `id` | snake_case | `"echo"` |

### Discovery

`YamlSkillRepository` loads via `add_file()` from the user extension `manifest.py` files (`app.ext_dirs`, `<home>/ext` by default, plus the private `<home>/agents/main/<id>/ext/` of each main agent, loaded after the shared ones; `inaki.extensions` discovers them and the composition root registers what they declare). The core does not define built-in skills: all domain knowledge lives in extensions.

### Skill Semantic Routing

Same mechanism as tools: when there are more skills than `skills.semantic_routing_min_skills`, the most similar ones to the query are selected.

```yaml
# config/global.yaml
skills:
  semantic_routing_min_skills: 10
  semantic_routing_top_k: 3
```

### How They Reach the LLM

Selected skills are injected into the system prompt as a text section:

```
## Skills disponibles:

### Debug echo
Echo back the received text to check that the pipeline works

When the user asks to check that the tools work,
call the `echo` tool with their message and confirm the result.
```

---

## Full Flow

```
User input
    │
    ▼
embed_query() ───────────────────────────────────────────┐
    │                                                    │
    ▼                                                    ▼
Skills routing                                      Tools routing
skills.retrieve(embedding)                     tools.get_schemas_relevant(embedding)
    │                                                    │
    ▼                                                    ▼
system_prompt += skills as text              tool_schemas → LLM (function calling)
    │                                          (minus tools whose available() is False)
    │                                                    │
    └───────────────────────┬────────────────────────────┘
                            ▼
                     LLM.complete(messages, system_prompt, tools=tool_schemas)
                            │
                     tool_call in response?
                            │
                     YES ───┼─── NO → final response
                            │
                     tools.execute(name, args, operator=operator_turn)
                            │
                     append result → re-call LLM
                     (max tool_call_max_iterations times)
```

---

## Reference Files

| Role | File |
|------|------|
| Tool port | `inaki/kernel/ports/tool_port.py` |
| Skill port | `inaki/kernel/ports/skill_port.py` |
| Registry implementation | `inaki/tools/registry.py` (`ToolRegistry`, `instantiate_tool`) |
| Tool Config Protocol store | `inaki/tools/config_store.py` |
| Concrete tool (reference) | `inaki/tools/builtin/read_file.py`; with Tool Config Protocol, the `web_search` extension of [inaki-ext](https://github.com/alberto2112/inaki-ext) |
| Extension discovery | `inaki/extensions/loader.py` |
| Extension registration | `inaki/app/extensions.py` |
| Skills implementation | `inaki/skills/yaml_skill_repo.py` |
| Assembly (registers what each wiring builds) | `inaki/app/assembly.py` |
| Usage in the pipeline | `inaki/kernel/run_agent.py` |
