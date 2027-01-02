# Arquitectura — reglas estructurales

Detalle completo de las reglas de arquitectura de Inaki. `CLAUDE.md` contiene el
resumen operativo; este documento es la fuente de verdad cuando hay que decidir
**dónde va** un componente nuevo.

Índice:

- [Capas y dirección de dependencias](#capas-y-dirección-de-dependencias)
- [La ley, contrato por contrato](#la-ley-contrato-por-contrato)
- [Capacidades vs canales — la regla del canal THIN](#capacidades-vs-canales--la-regla-del-canal-thin)
- [Tiers de recursos — harness-global vs per-agente](#tiers-de-recursos--harness-global-vs-per-agente)
- [Reglas de wiring (DI)](#reglas-de-wiring-di)
- [Turnos que no pasan por `history.db`](#turnos-que-no-pasan-por-historydb)
- [Cómo agregar un canal](#cómo-agregar-un-canal)

## Capas y dirección de dependencias

Inaki es un asistente de IA multi-agente con una **arquitectura hexagonal estricta**:

- **`inaki/kernel/`** — El kernel. El turno (`run_agent`, tool loop), los ports que consume, entidades, value objects y servicios de dominio. **NUNCA importa un módulo de feature ni el composition root**. Imports permitidos: stdlib, `inaki/shared` y el allowlist de terceros `pydantic` + `croniter` + `numpy` (numpy: embeddings faciales de 512 floats en la Pi 5; en Python puro sería inviable).
- **módulos de `inaki/`** — Un paquete por feature (`llm`, `embedding`, `tools`, `skills`, `memory`, `knowledge`, `scheduler`, `agents`, `perception`, `extensions`, `config`, `observability`, `identity`, `backup`) y un paquete por canal bajo `inaki/channels/`. Implementan los ports que el kernel declara. **NUNCA importan el composition root** ni otro módulo salvo lo que su contrato de `import-linter` permite — si un módulo "necesita" el container o el schema, declara un Protocol/Settings VO de lo que usa y el composition root se lo inyecta.
- **`wiring.py` de cada módulo** — La factory que compone los adapters del módulo desde la config (`inaki/llm/wiring.py`, `inaki/embedding/wiring.py`, `inaki/perception/wiring.py`): el ÚNICO fichero de un módulo con permiso para importar `inaki.config`, declarado como excepción en su contrato.
- **`inaki/app/assembly.py`** — El composition root: `assemble()` llama al `wiring.py` de cada módulo en cinco pasadas explícitas y entrega runtimes tipados e inmutables (`inaki/app/runtime.py`: `AgentRuntime`, `HarnessRuntime`). Los adapters de cada módulo los construye su `wiring.py`; este fichero decide el orden y qué se inyecta en los use cases. Instancia directamente solo unas pocas piezas transversales (registry de tools, caché de embeddings, repositorio de skills, dispatcher, `send_file` y `send_artifact`, entre otras).
- **`inaki/app/` + `inaki/cli/`** — **Composition root** y entry points. `inaki/cli/` tiene un módulo por comando (`init`, `chat`, `daemon`, `admin`, `tool`, `send`, `scheduler`, `knowledge`, `config_web`, `service`, `users`, `agents`, `backup`, `gateway`, `sessions`, `history`, `memory`, `status`, `logs`) con los helpers en `_common` y el cliente HTTP del daemon en `client`; `inaki/app/` tiene el bootstrap, el runner del daemon y el reloader. Está FUERA de la regla hexagonal: un composition root importando a todos es legítimo — es su trabajo ensamblar. Los entry points NUEVOS van a `inaki/cli/`; los canales (Telegram, gateway, REST admin, CLI interactivo) son paquetes bajo `inaki/channels/`.
- **`<home>/ext/`** — Extensiones de usuario, auto-descubiertas vía `manifest.py`: compartidas (`app.ext_dirs`) y privadas de un agente principal (`agents/main/<id>/ext/`).

Dirección de dependencias: `composition root (inaki/app, inaki/cli) → módulos → kernel`. Nunca al revés.
La hacen cumplir dos herramientas. `lint-imports` (`[tool.importlinter]` en `pyproject.toml`) es la ley entre módulos: qué puede importar cada uno y cuáles son independientes entre sí. `tests/kernel/test_kernel_third_parties.py` (incluye TYPE_CHECKING e imports locales) cuida la única regla que import-linter no puede expresar: terceros en el kernel limitados al allowlist. Es **ratchet**: `KERNEL_THIRD_PARTY_DEBT` quedó **vacía** el 2026-06-11. NUNCA agregar entradas a `KERNEL_THIRD_PARTY_DEBT`: resolver el acoplamiento (Settings VOs, Protocols estructurales, o reubicar el wiring al composition root).

## La ley, contrato por contrato

`[tool.importlinter]` en `pyproject.toml` es la fuente de verdad; `lint-imports` la
verifica. Los diecinueve contratos, en palabras:

| Quién | Puede conocer | Verificado por |
|---|---|---|
| `inaki/kernel` | solo `inaki/shared` (+ terceros `pydantic`, `croniter`, `numpy`) | contrato `forbidden` + `tests/kernel/test_kernel_third_parties.py` (ratchet, `KERNEL_THIRD_PARTY_DEBT` vacía) |
| `inaki/shared`, `inaki/extensions` | nadie del proyecto | `forbidden` |
| `inaki/observability`, `inaki/config` | el kernel (ports) y `shared` | `forbidden` |
| `inaki/llm`, `inaki/perception`, `inaki/embedding`, `inaki/scheduler`, `inaki/agents` | el kernel y `shared` | `forbidden` |
| `inaki/memory`, `inaki/knowledge`, `inaki/skills`, `inaki/tools` | el kernel, `shared` y `embedding` | `forbidden` |
| `memory` / `knowledge` / `skills` entre sí | nada | `independence` |
| `inaki/identity` (salvo su `wiring`) | el kernel y `shared` | `forbidden` |
| `inaki/identity/wiring` | el kernel, `shared` y `config` | `forbidden` |
| `inaki/backup` (núcleo) | solo `shared` | `forbidden` |
| `inaki/backup/tools` y `inaki/backup/wiring` | el kernel, `shared` y (el wiring) `config` | `forbidden` |
| `inaki/channels/*` | todo salvo `inaki/app`, `inaki/cli`, `inaki/identity` e `inaki/backup` | `forbidden` |
| `telegram` / `rest` / `cli` / `gateway` entre sí | nada | `independence` |
| `inaki/app`, `inaki/cli` | todos (ensamblar es su trabajo) | fuera de la ley |

La ÚNICA excepción, por diseño: el `wiring.py` de un módulo es su factory y puede conocer
`inaki.config` y el `wiring.py` de otro módulo. Se declara como `ignore_imports` en su
contrato para que el borde quede escrito, no supuesto (`identity`, en cambio, parte su
contrato en dos: el del núcleo y el del `wiring`). Una violación NUNCA se resuelve
agregando otro `ignore_imports`: es `KERNEL_THIRD_PARTY_DEBT` con otro nombre.

## Capacidades vs canales — la regla del canal THIN

**LEER antes de agregar un canal.**

Una **capacidad** (gestionar knowledge, agendar tareas, gestionar memoria, etc.)
se implementa UNA vez y se expone por TRES superficies que comparten la misma
lógica — NUNCA se re-implementa por canal:

1. **Use case en su módulo** — la lógica vive acá (ej. `inaki/knowledge/use_cases/manage_knowledge.py`).
2. **Tool del LLM** (`inaki/tools/builtin/`, o `tools/` del módulo dueño) — envuelve el use case; le da `routing_keywords` si los humanos la invocan en lenguaje natural. Así el LLM (y por ende CUALQUIER canal) llega a la capacidad.
3. **Invocación admin única** — `POST /admin/tool/invoke` ya invoca cualquier tool; `inaki tool <name>` es su cliente. NO crear endpoints REST por capacidad (sería deuda redundante).

Un **canal** (Telegram, y mañana Slack, etc.) es un **inbound adapter THIN**: solo
traduce su I/O nativo a un turno. **NO implementa pasarelas de CLIs ni lógica de
capacidades.** Ejemplo concreto: "mandar un documento y que entre al RAG" NO tiene
una sola línea de código en Telegram — el canal ya entrega el path del archivo al
LLM (`media.py` inyecta el bloque `@file <name> ... at <path>`) y el LLM llama la tool
`knowledge_admin`. Un canal nuevo hereda la capacidad GRATIS con solo entregar el
input al pipeline.

**ANTIPATRÓN explícito**: que cada canal nuevo "implemente las pasarelas de los CLI
disponibles". Eso es una explosión N×M (N canales × M capacidades) y multiplica los
composition-roots paralelos. Si te encontrás replicando un comando de CLI dentro de
un canal, parás: la capacidad va a un use case + tool, y el canal solo dispara turnos.
`inaki/cli/` es el entry point del CLI y es un composition root: puede construir el use case
directo para comandos que no necesitan daemon (`users`, `backup`, `config show`, `init`) —
eso es legítimo, no una pasarela en un canal. `chat` y `consolidate`, en cambio, hablan con el
daemon por HTTP (`inaki/cli/chat.py`, `inaki/cli/admin.py`).

**Excepción CERRADA — los slash commands de Telegram** (`commands.py`: `/stop`, `/clear`,
`/start`, `/new`, `/help`, `/consolidate`, `/reconcile`, `/scheduler`, `/ratelimit`, `/reload`, `/chatid`, `/model`,
`/effort`, `/temperature`). NO son
la vía de acceso a capacidades: son el **panel de control del OPERADOR** — autorizado por
usuario vinculado y rol (`IIdentityGate`), deterministas, sin pasar por el LLM. Existen para cuando el LLM está
ocupado, o cuando querés CERTEZA de que la acción se hizo. Toda capacidad que exponen
está también (y primero) como tool. Reglas: extender un slash **YA existente** con un
sub-comando cuya capacidad ya vive en una tool es aceptable (costo: un port más en
`TelegramBotPorts`) — es lo que se hizo con `/scheduler run <id>` el 2026-07-26, decisión
explícita del operador, con la capacidad ya disponible vía la tool `scheduler`
(`operation: "run"`), `inaki scheduler run` y el REST admin. Crear un slash **NUEVO** para
una capacidad nueva NO: eso es la explosión N×M. Y NUNCA replicar estos slash en un canal
nuevo — un Slack que nazca mañana hereda las TOOLS, no `/scheduler`.

**El gateway (la app) tiene el mismo panel** (`channels/gateway/commands.py`): `/model`,
`/effort`, `/temperature`, `/scheduler`, `/backup` y `/reload`, con las mismas reglas. La app es
la otra puerta del operador, como Telegram (un invitado, además, puede leer con `/model`,
`/effort` y `/temperature`), y una pantalla de la app que necesita CERTEZA
(los interruptores de exportar) manda el slash como texto. Sigue rigiendo lo mismo: atajos
de una tool que ya existe, nunca una capacidad nueva. El rol lo DECIDE el canal y se lo
pasa al executor (`operator=`), que lo hace cumplir; el canal puede además contestar antes
con un mensaje propio. `/backup` (2026-12-19, decisión explícita del operador) es el atajo de la tool
`backup` (`export` con `send`) para la pantalla de exportar. → `backup-android`

`/model`, `/effort` y `/temperature` (2026-10-18, decisión explícita del operador) son
slash nuevos pero NO una capacidad nueva: son atajos de la tool `config` sobre
`llm.model`, `llm.reasoning_effort` y `llm.temperature`. El bot recibe el `IToolExecutor`
del agente (`TelegramBotPorts.tools`) e invoca `config` igual que la invocación admin
`/admin/tool/invoke`: sin argumentos `get`, con argumentos `set`. `/model <provider> <modelo>`
cambia `llm.provider` y `llm.model` en UN solo `set` sobre el bloque `llm`: dos `set`
seguidos validarían y reiniciarían con un par intermedio (→ `model-con-provider`). No reimplementan validación,
denylist ni reload. Aunque no hay turno, `requires_operator` se hace cumplir igual: el canal
decide `is_operator` y lo pasa a `IToolExecutor.execute(nombre, args, operator=...)`, el mismo
chequeo que el del turno. El canal puede rechazar el `set` antes con un mensaje propio (leer
queda abierto a quien usa los slash). → `privilegio-en-el-executor` El `set` corre con el `ChannelContext` del chat publicado para que la tool
agende el aviso de vuelta tras el reinicio. → `slash-de-config`

`/reload` además DESCARTA los overrides de runtime que `config` (`operation: set`) dejó en memoria y avisa
cuáles (`config-set-efimero`). Quién puede cada slash lo decide `IIdentityGate.resolver`
con el `user.id` exacto del remitente: un usuario vinculado usa `/help`, `/chatid` y los de su
privado; el operador, el panel completo (en grupos `/stop` `/clear` `/new` son solo suyos, y
`/model` `/effort` `/temperature` solo leen); el resto, silencio. El privilegio de operador para tools
sale de la misma fuente (privado ∧ vinculado ∧ rol operador ∧ no revocado). → `identidad-de-usuario`

## Tiers de recursos — harness-global vs per-agente

**LEER antes de agregar un recurso con estado.**

Un arnés = **1 daemon = N agentes** (`AgentRuntime`). Los recursos con estado se
parten en DOS tiers — y NUNCA en un tercer patrón ad-hoc. Mezclar tiers fue el origen
del caos histórico (algunos recursos aislables per-agente, otros forzados globales, sin
regla escrita).

- **Harness-global (singleton, compartido por TODOS los agentes del proceso):**
  `knowledge`, `scheduler`, `identity`, `faces`/`photos`. Config SOLO en `GlobalConfig` (NUNCA en
  `AgentConfig`; la única excepción es `photos.scene`, que no es un singleton sino el
  describer de escena que ya se construía uno por agente — ver `photos-scene-por-agente`
  en `migraciones.md`); se construyen UNA vez en la pasada 2 del ensamblador (viven en el `HarnessRuntime`), no por agente. Son los
  singletons pesados (modelo InsightFace en RAM, índice RAG, loop de cron): duplicarlos
  in-process reventaría recursos en la Pi. **No hay aislamiento per-agente para estos —
  es por diseño, no una limitación a resolver.** ¿El usuario final necesita aislar uno?
  → corre **otra instancia del arnés como proceso aparte**, con su propio home de datos.
  El proceso es la frontera de aislamiento shared-nothing. El knob único **`--home` /
  `INAKI_HOME`** re-ancla config+data+`secret.key`+`tool_config`+`users`+knowledge en un
  solo root: `inaki/config/home.py::get_inaki_home()` lo resuelve (override de
  `set_inaki_home` ← flag `--home` → env `INAKI_HOME` → default `~/.inaki`); el validador
  `RuntimePath` y el composition root anclan contra él. **El kernel y los módulos de feature NO
  resuelven el home**: el kernel recibe la carpeta del agente (`MemorySettings.agent_dir`), los módulos reciben paths
  resueltos (campos `RuntimePath`)
  — el callback de `inaki/cli/__init__.py` propaga `--home` al env. Los
  configs con `RuntimePath` usados como default de `GlobalConfig` (`scheduler`, `knowledge`)
  usan `Field(default_factory=...)` para resolver en runtime, no al importar. **Puertos NO
  se derivan del home**: una 2ª instancia declara en su YAML `admin.port`, `listeners.gateway.port` y
  `channels.telegram.broadcast.server.port`, según lo que use.

- **`identity` (harness-global)** — Quién es cada persona vive UNA vez por instancia, en
  `identity.db` (`inaki/identity/`: usuarios, tokens de registro y vínculos `(canal,
  id_externo)`); no hay identidad por agente. Dos contratos de import-linter lo guardan:
  `inaki/identity solo conoce el kernel y shared` (adapters, domain, ports, use cases, tools,
  `rate_limit` y `settings` no importan config ni ningún otro módulo) y
  `inaki/identity/wiring solo conoce el kernel, shared y config` (el único fichero con permiso
  para importar `inaki.config`). Los canales tienen `inaki.identity` prohibido: lo que
  necesitan lo declara el kernel en `inaki/kernel/ports/identity_port.py`.
  `IIdentityGate` (`resolver`, `is_blocked`, `redeem`) es lo que la compuerta de un canal
  consume, sin caché, para que el CLI y el daemon nunca vean estados distintos.
  `IIdentityRelabeler` (`relabel(agent_id, source, target)`) lo implementa cada
  agente (memoria, digest y contexto por entidad); el ensamblador se lo reparte a identity
  por el enlace tardío de la pasada 3, porque identity se construye antes que los agentes.
  → `identidad-de-usuario`

- **Per-agente (compartir vs aislar es CONFIGURABLE):** `memory`, `history`, `channels`,
  `llm`, `embedding`. Config en `AgentConfig`; se construyen por agente en
  pasada 1 del ensamblador (`AgentRuntime`). Para memory/history el aislamiento ya está resuelto por dos ejes
  complementarios (granularidades distintas, NO redundantes): **mismo `db_filename` →
  aislados por columna `agent_id`** (toda query filtra por `agent_id`;
  `sqlite_history_store.py` arranca el WHERE con `agent_id = ?`; memoria usa índice de
  scope `(agent_id, channel, chat_id)`) → **cero bleed entre agentes que comparten
  fichero**; **`db_filename` distinto → aislamiento físico de fichero.** NO agregar una
  abstracción formal de "pools" encima: para 2 recursos es over-engineering.

- **Canales: por agente o globales** — Un canal también cae en uno de los dos tiers.
  Telegram es **per-agente**: un `IChannel` por agente con el canal activo (cableado
  en la pasada 3 por la tabla `_PER_AGENT_CHANNELS` de `inaki/app/assembly.py`; su `IChannel`,
  en la pasada 4). El gateway es **global**: un listener
  HTTP por proceso, construido UNA vez en la pasada 5 desde la tabla `_GLOBAL_CHANNELS` con
  los agentes que tienen `channels.gateway` activo; su config de servidor vive en
  `GlobalConfig.listeners.<canal>` (un canal la registra con
  `register_channel(..., global_model=)`; `inaki.config` no lo conoce) y la de cada agente en
  `channels.<canal>`. Un listener que abre un puerto NUNCA es per-agente: dos agentes
  disputarían el mismo `bind()`.
  En los dos tiers un canal está activo solo si `channels.<canal>.enabled` es `true` tras el
  merge (`AgentConfig.is_channel_active`); que el bloque exista no enciende nada.
  Las pasadas 3 y 5 recorren las tablas sin ramificar por canal (la 4,
  `_build_channels`, todavía es específica de Telegram), y las capacidades que un bloque de config declara por estructura (`WithTimestamp`:
  el prompt antepone la hora, en
  `inaki/shared/channel_capabilities.py`) las lee preguntando al bloque, no al canal.
  → `canal-android`

**Regla al agregar un recurso con estado nuevo:** decidí su tier ANTES de escribir
código. Singleton pesado compartido → `GlobalConfig` + `HarnessRuntime`. Per-conversación
o per-agente → `AgentConfig` + `AgentRuntime`, aislable por `agent_id`/fichero. NUNCA
un `knowledge` o `scheduler` per-agente: rompe el tier y multiplica recursos.

## Reglas de wiring (DI)

- **`inaki/app/assembly.py` + `inaki/app/runtime.py`** — `assemble()` (cinco pasadas, ver [`flujo_ejecucion.md`](flujo_ejecucion.md)) produce un `AgentRuntime` por agente y un `HarnessRuntime`. Una tool, un provider o un repo nuevos los construye el `wiring.py` de su módulo; el ensamblador solo decide en qué punto del orden van.
- **Settings VOs** — Los use cases NO reciben `AgentConfig`: cada uno declara sus parámetros en un VO de `inaki/kernel/domain/agent_settings.py` (`RunAgentSettings`, `OneShotSettings`, `MemorySettings`) o, si es de un módulo, en el `settings.py` de ese módulo (`PhotosSettings` en `inaki/perception/settings.py`). El mapeo config→VO vive en `inaki/app/settings.py` (`build_run_agent_settings`, `build_one_shot_settings`) y en el `wiring.py` del módulo dueño (`build_memory_settings`, `build_photos_settings`) — los únicos puntos donde ambos mundos se tocan. Para exponer un campo nuevo de config a un use case: agregarlo al VO + al builder.
- **DTOs de adapters outbound** — Mismo patrón hacia el otro lado: los `Resolved*Config` (`ResolvedLLMConfig`, `ResolvedEmbeddingConfig`, `ResolvedTranscriptionConfig`) viven en el `base.py` de su módulo (`inaki/llm`, `inaki/embedding`, transcripción en `inaki/perception`), y los Settings VOs junto a quien los consume: `HistoryStoreSettings` con su adapter (`inaki/memory/adapters/sqlite_history_store.py`) y `ChannelFallbackSettings` con el router del kernel (`inaki/kernel/domain/channel_router.py`). El `wiring.py` de cada módulo los compone desde el schema YAML (`LLMProviderFactory.resolve`). NUNCA moverlos de vuelta a `inaki/config/`: un módulo de providers no conoce `inaki.config` fuera de su `wiring.py`.
- **Descubrimiento de providers** — Los providers de LLM, embedding y transcripción se auto-descubren buscando en los módulos la constante `PROVIDER_NAME`. No hace falta registro manual. Los tres registries son **independientes** (escanean paquetes distintos: `inaki/llm/`, `inaki/embedding/`, `inaki/perception/adapters/transcription/`): que un vendor exista como LLM NO lo hace disponible para transcripción. Transcripción hoy: `groq` y `openai`, ambos OpenAI-compatible (`/audio/transcriptions`), comparten `BaseTranscriptionProvider` — cada concreto solo declara `_DEFAULT_BASE_URL` + `_PROVIDER_LABEL`.
- **Inicialización de agentes en dos fases** — la pasada 1 construye el borrador de cada agente; la pasada 3 cablea la delegación (tool `delegate`), la tool del scheduler, las fotos y las tools de los canales cuando YA existen todos los agentes. Los runtimes se congelan al final (pasada 5): un campo `X | None` significa que la capacidad no está configurada para ese agente, nunca que falte una pasada.
- **Delegación — subagente efímero con herencia contra el caller** — El pool de DEFINICIONES de sub-agentes es compartido, pero cada delegación NO usa el `run_agent_one_shot` pre-built del sub: construye una **instancia efímera one-shot resuelta contra el CALLER** vía `inaki.agents.wiring.build_ephemeral_child(definition_raw, caller_cfg=...)`. Resolución: `resolver_inherit(deep_merge(SUBAGENT_DEFAULTS, definition_raw), parent_raw)` con `parent_raw` = config EFECTIVA del caller. El primitivo `inherit` (directiva de merge por bloque, resuelta en dicts crudos ANTES de pydantic y strippeada — NUNCA un campo de modelo) hace que el hijo herede del padre: `llm` por default (vía `SUBAGENT_DEFAULTS`), el resto opt-in. **Tools/recursos = SIEMPRE del caller** (su registry de tools: memory/knowledge del padre), con UNA excepción: las file tools se reemplazan por otras encerradas en el directorio de trabajo de esa delegación, o ampliadas al workspace del caller si este pasó `grant_parent_workspace=true` (`ToolRegistry.with_replaced`, una vista que no toca al padre; ver `workdir-por-delegacion`); el sub recorta el subset visible con `tools.allowed` (filtro REQ-OS-5 en `RunAgentOneShotUseCase`, que vale al mostrar y también al ejecutar: `can_run` del tool loop, junto a la exclusión de `delegate` y `background_tasks`, REQ-DG-9). El LLM se REUSA (misma instancia del caller) si la config llm efectiva coincide; si el sub la overridea → `LLMProviderFactory` con los `providers` heredados del caller. SIN embedder (el one-shot expone el toolkit completo sin RAG, REQ-OS-4). Misma def + caller P/Q distintos → instancias independientes heredando cada una de su padre. Lo resuelve la cola al ejecutar la tarea: `BackgroundDelegationQueueAdapter` recibe `one_shot_resolver(caller_id, target_id, reach)`, que arma `child_resolver` en `inaki/app/assembly.py` con `get_sub_agent_raw` + `build_ephemeral_child`. Scope: SOLO `delegate` — el carril de memoria (extractor/reconciliador) hereda por su cuenta vía `merged_llm_config`.

## Turnos que no pasan por `history.db`

Dos reglas del kernel nacidas del chat efímero del canal gateway (referencia en
[`canal-gateway.md`](canal-gateway.md)); valen para cualquier canal que las necesite.

- **Un solo camino de turno.** `execute()` (historial persistido) y `execute_injected()`
  (historial que manda el cliente, memoria de solo lectura, nada se escribe) comparten
  `_execute_turn`. Lo único que cambia es la **fuente de historia** que reciben
  (`_PersistedHistory` / `_InjectedHistory`): qué ve el LLM, qué se persiste y qué cola de
  mensajes en vuelo drena. **NUNCA** un segundo `_execute_turn` "para el caso efímero": el
  camino que no usa el turno normal diverge en silencio.
- **"No deja rastro" es una capacidad de la tool, cumplida por el kernel.** Gemelo de
  `requires_operator`: la tool declara `leaves_trace(kwargs)` (por operación, con
  `trace_operations`, como `unlocked_operations`) y el kernel rechaza la llamada en
  `run_tool_loop(sin_rastro=True)` al EJECUTAR, no al ofrecer la tool. `delegate` deja rastro
  en todos sus modos: un hijo corre con las tools del padre y no hereda la restricción. Lo
  que sigue libre (`write_file`, envíos a otros canales, `background_tasks(cancel)`) es una
  decisión registrada, no un hueco.

## Cómo agregar un canal

Un canal es UN paquete bajo `inaki/channels/<nombre>/`. Telegram (por agente) y el gateway
(global) son los modelos. Paso a paso, con lo que el kernel y el composition root esperan de él:

1. **El contrato del kernel** (`inaki/kernel/ports/channel_port.py`). Implementá
   `IChannel` (`name`, `start()`, `stop()`: el ciclo de vida que el runner arranca y para; y
   `status()`, optativo: cómo está el canal ahora, sin `str(exc)`, para `inaki status`) e
   `IChannelOutbound` (`channel_name`, `capabilities()`, `send()`, `history_chat_id()`, `shows_thinking`): el BORDE del
   transporte, por donde sale TODO lo que no es una respuesta conversacional (scheduler,
   tools, resultados `bg-N`, intermedios). El formateo y el troceo viven ahí, no en los
   call-sites (`formato-en-el-borde-del-transporte`). Si la dirección de envío de tu canal
   no es la clave de su historial, redefiní `history_chat_id()` (por defecto devuelve el
   mismo `chat_id`): el scheduler persiste ahí el turno de un `agent_send` con
   `output_channel` (`scope-de-historial-por-canal`).
2. **Traducir la entrada a un turno.** El inbound recibe su I/O nativo, autoriza, y llama a
   `run_agent.execute()` con un `ChannelContext`; en chats uno-a-uno pasa por
   `dispatch_inbound_turn` (inyección in-flight). Decidí `is_operator` con TU auth y pasalo
   por `execute()`; si tu canal no puede atribuir un turno a una persona, es `False` (las
   tools u operaciones privilegiadas, como `config` con `operation: set`, se rechazan en ese turno). Tu `IChannel.stop()`
   tiene que cumplir el contrato de drenaje: esperar los turnos en vuelo y su entrega antes
   de volver. Media: entregá el path del fichero como
   bloque de la gramática de attachments (`inaki/shared/attachment.py`) y el LLM hace el
   resto con sus tools. **Nada de capacidades en el canal** (regla THIN, arriba).
3. **Tu sección de config** vive en `<canal>/config.py` como modelo Pydantic con
   docstrings (de ahí salen `config-reference.md` y la ayuda de `inaki config web`), y se
   registra con `register_channel(name, model, validate_raw=...,
   validate_agents=...)` de `inaki/config/channels.py`, llamado desde
   `inaki/channels/__init__.py::register_installed_channels()`. El módulo config no conoce
   ningún canal: lee el registro. Declará `enabled: bool = False` en el modelo: es lo único
   que activa el canal, y sin ese campo no arranca nunca. Preguntá por él con
   `cfg.is_channel_active(name)` o `cfg.active_channel(name, Model)`, nunca mirando si el
   bloque existe (puede venir del global solo con defaults).
4. **`<canal>/wiring.py`** es la factory: `build_<canal>_settings(cfg)` (config → Settings VO
   del canal), `build_<canal>_outbound(...)`, `build_channel(...)` (en el gateway, `build_gateway_channel`). Es el ÚNICO fichero del
   paquete que importa `inaki.config`.
5. **El composition root** (`inaki/app/assembly.py`) lo cablea en la pasada 3 (outbound y
   tools propias del canal, registrados en el `ChannelOutboundRegistry` del agente) y en
   la pasada 4 (`_build_channels`: un `IChannel` por agente con el canal activo; hoy solo
   construye Telegram, así que un canal por agente nuevo se agrega ahí).
   El runner (`inaki/app/runner.py::_start_channels`) arranca cada `IChannel` sin saber
   cuál es; uno que falle al arrancar no tumba a los demás.
   Un canal que abre un puerto propio (como el gateway) es **global**: se registra en
   `_GLOBAL_CHANNELS` (pasada 5), su config de servidor va en `listeners.<canal>` con
   `register_channel(..., global_model=)` y arranca si al menos un agente tiene
   `channels.<canal>.enabled: true`. `listeners.<canal>` no lleva interruptor propio.
6. **La ley**: agregá el paquete al contrato `independence` de los canales en
   `pyproject.toml`. Si el canal necesita algo de otro módulo, lo recibe por constructor
   desde el ensamblador; nunca importa `inaki.app`.
7. **Tests**: un golden path en `tests/integration/golden/` (el de Telegram,
   `test_telegram_turn.py`, es la plantilla) que atraviese inbound → turno → outbound con los providers parcheados.

Lo que un canal NO hace: slash commands nuevos (son el panel del operador de Telegram, no
la vía a las capacidades), persistencia propia por tipo de media (la gramática se extiende
en `shared/attachment.py`), ni un YAML de config fuera del registro.
