# Tools and Skills — Structure and Conventions

This document covers the two agent extension mechanisms: **tools** (functions invocable by the LLM) and **skills** (instructions injected into the system prompt). They are distinct concepts with distinct lifecycles.

---

## Comparison Table

| Aspect | Tools | Skills |
|--------|-------|--------|
| Location | `inaki/tools/builtin/` (núcleo) o `ext/<x>/` (extensiones); las de un módulo, con su módulo (`inaki/memory/tools/`, `inaki/knowledge/tools/`, `inaki/channels/telegram/tools/`) | `ext/<x>/` (YAML referenciado desde el `SKILLS` del `manifest.py`) |
| Base interface | `ITool` + `IToolExecutor` | `ISkillRepository` |
| Registration | The owning module's `wiring.py` builds it; the composition root registers it | Declared in the `SKILLS` list of the extension's `manifest.py` (`inaki/extensions/loader.py`) |
| Invocable by the LLM | Yes (function calling) | No (text only in the prompt) |
| Semantic routing | Yes (cosine similarity) | Yes (cosine similarity) |
| Configuration | Class attributes, or the Tool Config Protocol (`config_namespace` → `config/tool_config.yaml`) for extension tools | `config/global.yaml` |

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
    requires_operator: bool = False  # True → solo se ejecuta en un turno del operador (ver abajo)
    unlocked_operations: frozenset[str] = frozenset()  # operaciones que corren SIN operador aunque la tool sea requires_operator
    operation_param: str | None = None  # parámetro que despacha la operación (casi siempre "operation")
    config_namespace: str = ""  # Tool Config Protocol: bloque `tool_config.<namespace>` (ver tool-config-protocol.md)
    trace_operations: frozenset[str] = frozenset()  # operaciones que dejan rastro fuera de la conversación (un turno efímero las rechaza)

    def operation_of(self, kwargs) -> str | None: ...  # la operación pedida, normalizada (despacho y autorización)
    def leaves_trace(self, kwargs) -> bool: ...  # True si ESTA llamada deja rastro (por defecto, según `trace_operations`)
    def available(self) -> bool: ...  # False → el kernel la deja fuera de los schemas de ESTE turno (default True)

    async def execute(self, **kwargs) -> ToolResult: ...


class ToolResult(BaseModel):
    tool_name: str
    output: str
    success: bool
    error: str | None = None
    retryable: bool = True
```

### Privileged tools (`requires_operator`)

Una tool que cambia el estado del sistema y solo debe correr cuando la pide el operador
(el caso real es la operación `set` de `config`) declara `requires_operator = True` en la clase:

```python
class MiToolDeOperador(ITool):
    name = "mi_tool"
    requires_operator = True
    ...
```

La tool solo DECLARA. El canal decide si el turno es de operador (`is_operator`, un bit
que pasa por `RunAgentUseCase.execute`) y el executor
(`IToolExecutor.execute(nombre, args, *, operator)`) rechaza con un
`ToolResult(success=False, retryable=False)` antes de ejecutar la tool si no lo es. Todo
caller pasa `operator`, que no tiene default. Por eso:

- **No leas `ChannelContext` ni un `ContextVar` para decidir si ejecutás.** La delegación
  sync corre dentro del turno del padre y heredaría ese contexto; el kernel ya cubre el
  caso, y el scheduler, `agent_send`, la delegación y los one-shot nunca son turno de
  operador. Podés leer el contexto para otra cosa (a qué chat avisar), nunca para
  autorizarte.
- Telegram: operador = privado ∧ usuario vinculado ∧ `role == operator` ∧ no revocado
  (`IIdentityGate.resolver`, por mensaje). Ya no hay listas de ids en la config del canal:
  quién habla y quién manda sale del usuario (`inaki users add <id> --operator`).
  REST/CLI: operador por la admin key. Grupos: nunca.
- `POST /admin/tool/invoke` no pasa por el tool loop (no hay turno): su auth es la admin
  key, así que pasa `operator=True`. Los slash commands de Telegram y del gateway pasan el
  rol del usuario que los manda.
- Una tool de extensión cuyo nombre colisiona con una ya registrada se saltea con WARNING
  (`register_extensions`, `inaki/app/extensions.py`): los builtins ganan y la privilegiada
  conserva su privilegio. Solo un `ToolRegistry.register` directo pisa una tool existente;
  si al pisarla se pierde privilegio, el registry loguea un WARNING que lo dice.
- Una tool privilegiada que además no debe verla un hijo de delegación va en
  `_TOOLS_EXCLUDED_FROM_CHILD` (`inaki/kernel/run_agent_one_shot.py`). No hace falta si el hijo
  puede ver la tool y alcanza con que el kernel le rechace la operación protegida (el caso de
  `config`: el hijo nunca es turno de operador, así que `set` no corre, pero `get`/`list` sí).

#### Privilegio por operación (`unlocked_operations`)

Una tool multi-operación suele tener operaciones de lectura inocuas y otras que escriben.
Protegerla entera obliga a partirla en dos tools; en cambio se declara cuáles operaciones
corren SIN operador y el resto queda protegido. El ejemplo real es `config`
(`inaki/config/tools/config_tool.py`): `get` y `list` son libres para cualquier turno,
`set` solo del operador.

```python
class ConfigTool(ITool):
    name = "config"
    requires_operator = True
    operation_param = "operation"            # el parámetro del schema que despacha
    unlocked_operations = frozenset({"get", "list"})   # `set` queda protegida
    parameters_schema = {
        "type": "object",
        "properties": {"operation": {"type": "string", "enum": ["get", "list", "set"]}, ...},
        "required": ["operation"],
    }

    async def execute(self, **kwargs) -> ToolResult:
        # Despacho y autorización salen de la MISMA función: no pueden divergir.
        operation = self.operation_of(kwargs)
        ...
```

Reglas:

- **Despachá con `self.operation_of(kwargs)`**, no con tu propio `kwargs.get("operation")`.
  `ToolRegistry.requires_operator(tool_name, kwargs)` autoriza con esa función (`strip` +
  `lower`); si despachás con otra, una variante que una ve distinto de la otra es un hueco.
- `None` (parámetro ausente o vacío) **nunca** está desbloqueado: falla cerrado.
  `unlocked_operations` vacía con `requires_operator = True` es la tool entera protegida.
- `ToolRegistry.register` valida la declaración y lanza `ValueError` (con el nombre de la tool)
  si `unlocked_operations` no es vacía y: `requires_operator` es `False`, `operation_param`
  es `None`, o alguna operación no está en el `enum` de `parameters_schema["properties"][operation_param]`.
- Los tres atributos pueden fijarse por INSTANCIA en `__init__`. `config` lo hace: sin las
  dependencias de escritura (sub-agentes, `inaki chat`) se construye solo lectura (enum
  `get`/`list`, `requires_operator = False`, sin `unlocked_operations`), y el registry la valida igual.
- El rechazo del kernel nombra la operación (`la operación 'set' de la tool 'config'`), así que el
  LLM sabe qué parte de la tool no puede pedir.
- El WARNING de pisado por nombre (un `register` directo sobre una tool existente) cubre también
  perder privilegio por operación: una tool que pisa a una privilegiada desbloqueando operaciones
  que la anterior protegía se loguea.
- Una tool de extensión con una declaración incoherente no tumba el arranque: `register_extensions`
  captura el `ValueError`, la saltea con WARNING y el daemon sigue (una tool que no existe no se ejecuta).

### Rastro y disponibilidad

- **`trace_operations`** es el gemelo de `requires_operator` para los turnos efímeros: declara qué
  operaciones dejan rastro fuera de la conversación (escribir memoria, agendar, delegar en
  background). El canal decide si el turno puede dejar rastro y el kernel lo hace cumplir en el
  tool loop. Exige `operation_param` y que cada operación esté en el `enum` del parámetro
  (`ToolRegistry.register` lo valida igual que el privilegio). Una operación ausente cuenta como
  que deja rastro: falla cerrado. `scheduler` la declara para `create`/`update`/`delete`/`enable`/`disable`/`run`.
- **`available()`** devuelve `False` cuando la tool no puede servir en ESTE turno (por ejemplo una
  tool de dispositivo sin dispositivo conectado). El kernel la consulta una vez por turno
  (`IToolExecutor.unavailable_names()`) y la deja fuera de los schemas: routing, pinneadas,
  override, page-in y subagentes. **No es un control de acceso**: el page-in deja llamar por nombre
  cualquier tool registrada, así que la tool tiene que rechazar la llamada al ejecutar igual.

### Interrumpible por el stop (`interruptible`)

Una tool que tarda declara `interruptible = True` y el `/stop` la corta a mitad; si solo lo
aguanta en algunas llamadas, sobrescribe `can_interrupt(kwargs)`. Sin declararlo, el `/stop`
espera a que termine.

- El corte llega como `CancelledError` en el `await` donde esté. No la atrapes sin relanzarla,
  y libera ahí lo que quede vivo: un subproceso hay que matarlo a mano (ver `shell_exec` en
  `inaki-ext`). Tiene 5 s; después el turno cierra sin ella.
- Un trabajo en un hilo (`asyncio.to_thread`) no se puede cortar: sigue hasta el final.
- Al LLM se le dice que pudo ejecutarse en parte.

### Naming Conventions

| Element | Convention | Example |
|---------|-----------|---------|
| File | `<name>.py` en `inaki/tools/builtin/` (o `tool.py` en la extensión) | `read_file.py` |
| Class | `<Name>Tool` | `ShellTool` |
| `ITool.name` | snake_case | `"shell_exec"` |

### Minimal Example

```python
# inaki/tools/builtin/echo.py  (una extensión importa exactamente igual)
import asyncio
from inaki.tools import ITool, ToolResult


class EchoTool(ITool):
    name = "echo"
    description = "Repite el texto que recibe. Útil para depuración."
    parameters_schema = {
        "type": "object",
        "properties": {
            "text": {
                "type": "string",
                "description": "El texto a repetir",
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

### Tool Semantic Routing

When the number of tools exceeds `tools.semantic_routing_min_tools` (config), the registry embeds each tool and uses cosine similarity to select the most relevant ones for the current query. Below the threshold, all tools are sent. This is NOT RAG — it is dynamic capability selection; real RAG (external knowledge retrieval) lives under `knowledge:`.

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

Why two fields? `multilingual-e5-small` matches a query against text far better **within the same language** than across languages. If your users speak Spanish but the `description` is in English, the cosine similarity suffers. `routing_keywords` lets you add multilingual triggers (es/en/fr) that mirror how a human actually phrases the intent — so the Spanish query "buscá en internet" matches the `web_search` tool (extension `ext/public/web_search`) even though its `description` is English.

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
# skills/echo.yaml
id: "echo"
name: "Echo de depuración"
description: "Repite el texto recibido para verificar que el pipeline funciona"
instructions: |
  Cuando el usuario pida verificar que las herramientas funcionan,
  usá la tool `echo` para repetir su mensaje y confirmar el resultado.
tags:
  - "depuración"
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
- **Echo de depuración**: Repite el texto recibido para verificar que el pipeline funciona
  Cuando el usuario pida verificar que las herramientas funcionan, usá la tool `echo`...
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
| Skills implementation | `inaki/skills/yaml_skill_repo.py` |
| Assembly (registers what each wiring builds) | `inaki/app/assembly.py` |
| Usage in the pipeline | `inaki/kernel/run_agent.py` |
