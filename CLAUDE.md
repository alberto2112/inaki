# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Inaki es un asistente multi-agente con arquitectura de puertos y adaptadores, memoria RAG,
scheduler y delegación entre agentes. El proyecto corre en una **Raspberry Pi 5** (ARM64, 4GB) vía systemd (la unidad la genera `inaki service install`).

> Este documento contiene **lo esencial de cada turno**. El detalle vive en `docs/` —
> ver [Referencias](#referencias) al final. Antes de tocar una zona que tenga documento
> propio, leelo: las reglas de acá son el resumen, no la fuente de verdad completa.

## Commands

```bash
lint-imports                     # ley de dependencias entre capas (import-linter)
inaki config show --origin       # config efectiva con la capa de cada valor
inaki init                       # primer arranque: provider, agente, Telegram, modelo de embeddings
inaki service install            # unidad systemd generada desde el paquete (sin root, dicta los sudo)
inaki config show --secrets      # qué credenciales están puestas y cuáles faltan
inaki users add <id> --operator  # alta de usuario (identity.db, sin daemon); imprime el token. Ver `inaki users --help`
inaki sessions list --unread     # sesiones del gateway sin daemon: `create`, `find`, `list`, `mark read|unread`, `show` (ids por prefijo)
inaki config get llm.model       # un valor efectivo suelto (`--agent`, `--json`)
inaki status                     # servicio, daemon, canales, próximas tareas, disco y memoria (exit 1 si el daemon no responde)
inaki logs --since "1 hour ago"  # journalctl del servicio, sin paginador (`--lines`, `--follow`)
inaki history search "texto"     # historial en solo lectura: `search`, `last`, `export <chat-id>`
inaki memory list --user marta   # recuerdos de todos los agentes: `list`, `search` (semántica), `show`, `delete`
inaki config web                 # la misma vista, editable por capa, en el navegador (también en el daemon: /admin/config/ui)
inaki agents avatar set <id> <imagen>  # foto del agente en su carpeta (sin daemon); `rm <id>` la quita
inaki backup export              # la instancia (o --agent X…) en un ZIP; credenciales solo cifradas con --include-sensitive (ver docs/backup.md)
inaki backup inspect             # qué se puede exportar: tamaños, filas por agente, dependencias
inaki                            # interactive chat (default agent)
inaki --debug daemon             # modo diagnóstico: nivel DEBUG + trazas de turno en <home>/debug/turns/
inaki chat --agent dev           # specific agent
inaki daemon                     # systemd service mode; sin agentes sirve el primer arranque web (/setup, con código de acceso)
```

## Architecture

Todo vive bajo `inaki/`. Tres capas: el kernel, los módulos y el composition root. La
dirección de dependencias es `composition root → módulos → kernel`. **Nunca al revés.**

| Capa | Qué contiene | Regla dura |
|---|---|---|
| **`inaki/kernel/`** | El kernel: el turno (`run_agent`, tool loop), los ports que consume, entidades, VOs y servicios de dominio | **NUNCA** importa un módulo de feature ni el composition root. Terceros permitidos: solo `pydantic`, `croniter`, `numpy` |
| **módulos de `inaki/`** | Un paquete por feature (`llm`, `embedding`, `tools`, `skills`, `memory`, `knowledge`, `scheduler`, `agents`, `perception`, `identity`, `backup`, `extensions`, `config`, `observability`) y un paquete por canal en `inaki/channels/`. Cada uno implementa los ports que el kernel declara | **NUNCA** importa el composition root ni otro módulo de feature salvo los que su contrato en `pyproject.toml` permite. Si "necesita" el container o el schema → declara un Protocol/Settings VO y el composition root se lo inyecta |
| **`wiring.py` de cada módulo** | La factory que compone los adapters del módulo desde la config (`inaki/llm/wiring.py`, `inaki/embedding/wiring.py`, `inaki/perception/wiring.py`) | Es el ÚNICO fichero de un módulo con permiso para importar `inaki.config` (excepción declarada en su contrato) |
| **composition root** | `inaki/app/` (`assembly` con las cinco pasadas, `runtime` con `AgentRuntime`/`HarnessRuntime`, `bootstrap`, `runner`, `reloader`) e `inaki/cli/` (un módulo por comando, `_common` con los helpers) | Fuera de la regla hexagonal (ensamblar es su trabajo): conoce a todos. Los entry points NUEVOS van a `inaki/cli/`; los canales, a `inaki/channels/` |

`<home>/ext/` (`app.ext_dirs`) — extensiones de usuario, auto-descubiertas vía `manifest.py` por `inaki/extensions/`. `<home>/agents/main/<id>/ext/` — extensiones privadas de ese agente.

`core/`, `adapters/`, `infrastructure/` y `container.py` ya no existen (refactor modular
de 2026-09, nota `refactor-modular` en [`docs/migraciones.md`](docs/migraciones.md)).

La ley entre paquetes la verifica `lint-imports`. Lo único que import-linter no expresa, el
allowlist de terceros del kernel, lo verifica `tests/kernel/test_kernel_third_parties.py`
(incluye `TYPE_CHECKING` e imports locales) como **ratchet**: `KERNEL_THIRD_PARTY_DEBT` quedó
vacía el 2026-06-13. **NUNCA agregar entradas a `KERNEL_THIRD_PARTY_DEBT`**; resolvé el acoplamiento con
Settings VOs, Protocols estructurales, o reubicando el wiring al composition root.

### Las tres reglas estructurales — leer antes de agregar código

Resumen operativo. El texto completo, con el porqué y los antipatrones, está en
[`docs/arquitectura.md`](docs/arquitectura.md).

1. **Canal THIN** (antes de agregar un canal) — Una **capacidad** se implementa UNA vez
   y se expone por tres superficies que comparten lógica: use case en su módulo → tool del
   LLM → invocación admin única (`POST /admin/tool/invoke`, cliente `inaki tool <name>`). Un
   **canal** (Telegram, mañana Slack) es un inbound adapter que solo traduce su I/O a un
   turno. Un canal nuevo es UN paquete bajo `inaki/channels/<nombre>/` que implementa el
   contrato del kernel (`inaki/kernel/ports/channel_port.py`: `IChannel` + `IChannelOutbound`)
   y REGISTRA su sección de config con `register_channel(...)` (`inaki/config/channels.py`)
   desde `inaki/channels/__init__.py`. Está activo solo con `channels.<nombre>.enabled: true`
   tras el merge (`AgentConfig.is_channel_active`); que el bloque exista **NUNCA** lo enciende
   → `canales-enabled`. El módulo config no conoce ningún canal: el loader
   (validación), la introspección y `config-reference.md` leen el registro. **Antipatrón**: que cada canal implemente pasarelas de los CLI — es una
   explosión N×M. Excepción CERRADA: los slash commands de Telegram son el panel del
   OPERADOR (admin-only, deterministas, sin LLM); extender uno existente es aceptable,
   crear uno nuevo para una capacidad nueva NO, y **NUNCA replicarlos en un canal nuevo**.

2. **Tiers de recursos** (antes de agregar un recurso con estado) — Decidí el tier ANTES
   de escribir código, y nunca inventes un tercero:
   - **Harness-global** (`knowledge`, `scheduler`, `identity`, `faces`/`photos`): singleton pesado,
     config solo en `GlobalConfig`, construido una vez en el ensamblador (vive en el `HarnessRuntime`). **No hay
     aislamiento per-agente — es por diseño.** ¿Hay que aislar? → otra instancia del
     arnés como proceso aparte, con `--home` / `INAKI_HOME` propio. Excepción acotada:
     `photos.scene` (un cliente HTTP por agente, no un singleton) se pisa por agente; el
     resto de `photos` no. → `photos-scene-por-agente`
   - **Per-agente** (`memory`, `history`, `channels`, `llm`, `embedding`): config en
     `AgentConfig`, construido por agente (`AgentRuntime`). Aislamiento por columna `agent_id`
     (mismo fichero) o por `db_filename` distinto (aislamiento físico).

   **NUNCA** un `knowledge` o `scheduler` per-agente: rompe el tier y multiplica recursos.

3. **Wiring / DI** — Cada módulo sabe ensamblarse a sí mismo: su `wiring.py` es la factory
   (config → adapters, use cases y tools) y el ÚNICO fichero del módulo con permiso para
   importar `inaki.config`. El composition root (`inaki/app/`) solo decide el orden y reparte
   lo que un módulo necesita de otro; un tool, provider o repo NUNCA se instancia fuera del
   `wiring.py` de su módulo. Los use cases **no reciben `AgentConfig`**: reciben Settings VOs
   (`inaki/kernel/domain/agent_settings.py`), mapeados en `inaki/app/settings.py`
   y en el `wiring.py` de su módulo. Los módulos de providers usan sus propios DTOs (`Resolved*Config`) en su
   `base.py` (`inaki/llm`, `inaki/embedding`, transcripción en `inaki/perception`) — **NUNCA**
   moverlos de vuelta a `inaki/config/`.
   Providers (LLM, embedding, transcripción) se auto-descubren por la constante
   `PROVIDER_NAME`; los tres registries son **independientes**.

## Configuration

Config en **`~/.inaki/`** (no en el repo). El primer arranque renderiza `global.yaml`
desde los defaults del schema (`config/global.example.yaml` es referencia autogenerada,
no se copia ni se lee). Relocalizable entera con `--home DIR` / `INAKI_HOME`; las bases
de datos cuelgan de `app.data_dir` (`<home>/data` por defecto).

**Merge de 2 capas** — `global.yaml` es la **base** y cada capa siguiente completa o
pisa solo los campos que declara (nunca al revés):

1. `~/.inaki/config/global.yaml`
2. `~/.inaki/agents/main/<id>/config.yaml` (opcional; sub-agentes en `agents/sub/<id>/`).
   El prompt y la identidad del agente viven en `SOUL.md` de la misma carpeta: el cuerpo es
   el `system_prompt`, el frontmatter lleva `name` y `description`. El `id` es el nombre de la carpeta.

La semántica completa (listas, `null`, borrado, conflictos de forma) la define
`inaki/config/merge.py` — motor único de los cuatro carriles: carga, edición de capas
(`update_*_layer`), `get_effective_config` y sub-agentes efímeros.

Las credenciales viven en esas mismas capas (solo YAML, sin env vars): los ficheros se
crean con permisos **600** y están gitignoreados — **nunca commitearlos**. Un campo es
secreto por su marca en el schema (`json_schema_extra={"secret": True}`, que enmascara en la UI), **no**
por el fichero donde se escribe: **NUNCA** vuelvas a expresar la sensibilidad de un dato
como un split de ficheros. → `secrets-layer-eradication`

`config/tool_config.yaml` es del daemon y **no participa** del merge (ver Tool Config
Protocol en [`docs/convenciones.md`](docs/convenciones.md)).

## Testing

- `pytest-asyncio` en modo `"auto"` — sin decorador `@pytest.mark.asyncio`
- Unit tests mockean todos los adapters; los de integración usan SQLite real

## Convenciones de código

- **Idioma del código**: los identificadores (variables, funciones, métodos, clases,
  parámetros, atributos, constantes y módulos) van **en inglés**. Los comentarios y
  docstrings pueden ir en español; los mensajes de cara al usuario y de error siguen en
  español. Las `description` de tools van en inglés (comprensión del LLM); los
  `routing_keywords`, multilingües es/en/fr (retrieval). Los nombres persistidos o
  expuestos (columnas de DB, valores de enum guardados, claves de config, campos JSON
  de la API, flags del CLI, parámetros de tools) no se renombran sin migración.
- **Use cases**: clases con un `execute()` async, construidas en el `wiring.py` de su módulo e inyectadas por constructor desde `inaki/app/assembly.py`.
- **Tool results**: siempre objetos `ToolResult`, nunca strings crudos.
- **Message roles**: enum `Role` (`Role.USER`, `Role.ASSISTANT`, …), nunca literales string.
- **Embedding dimension = 384** (e5-small ONNX). Cambiar el modelo obliga a borrar y
  recrear la DB de memoria — no hay auto-migración.

El detalle por subsistema (turno, tools, routing, knowledge, scheduler, canales, setup,
fotos) está en [`docs/convenciones.md`](docs/convenciones.md).

## Invariantes — reglas destiladas de bugs reales

Cada una salió de un fallo en producción. El caso completo está en
[`docs/migraciones.md`](docs/migraciones.md), en la nota que se cita.

**Historial y persistencia del turno**

- **NUNCA** persistir en `history.db` desde dentro de una tool sin preguntarte quién más
  escribe ese scope en ese turno. Dos escritores rompen el grupo protocolar. → `outbound-send-single-owner`
- **NUNCA** asumir que el LLM alucina cuando niega una acción propia: primero mirá qué le
  entregó el loader. → `outbound-send-single-owner`
- **NUNCA** dejar que una tool responda "no existe" cuando lo que sabe es "no lo tengo".
  Una tool que no puede decir *no sé* fuerza al modelo a inventar certeza — y una confesión
  fantasma es tan grave como una acción fantasma. → `search-history-retention-horizon`
- **NUNCA** expresar una política de retención en FILAS cuando lo que querés acotar es
  conversación: el rastro de tools se come el presupuesto. Vale para los dos lados del
  store: lo que se borra (`trim`) y lo que se lee (`max_messages`).
  → `trim-cuenta-conversacion`, `ventana-cuenta-conversacion`
- **NUNCA** persistir un grupo protocolar confiando en que "el load lo arregla". → `incremental-persist`
- **NUNCA** guardar el output completo de un tool result fuera de la fila que lo
  referencia (ni en `/tmp` ni en un fichero aparte): una referencia que sobrevive a lo
  que apunta hace que el modelo confunda "no lo tengo" con "no pasó". → `tool-output-completo`
- **NUNCA** volver a un drain por conteo sobre una vista ventaneada — el cursor es por
  rowid monotónico. → `in-flight-message-injection`
- **NUNCA** cerrar el tool loop sin drenar (checkpoint C): si el ACK le prometió al usuario
  "lo incorporo", incorporalo. → `in-flight-message-injection`
- **NUNCA** leer un mensaje `encolado` sin marcarlo leído en la misma transacción: leer y
  retirar (la app lo edita) compiten por la fila y gana uno solo. → `cola-de-mensajes`
- **NUNCA** persistir un borrador que el usuario no vio — no entregado ⇒ no persistido,
  misma regla que `__SKIP__`. → `in-flight-message-injection`
- **NUNCA** dejar que un drain resetee el contador de iteraciones sin tope: de esa
  contabilidad depende que el turno termine. → `in-flight-message-injection`
- **NUNCA** REEMPLAZAR el set de tools visible a mitad de turno (el re-routing in-flight
  UNE, y con techo): hay trabajo en vuelo con las viejas. → `in-flight-message-injection`
- **NUNCA** re-emitir el bloque completo de un attachment ya persistido para agregarle el
  análisis — eso es `format_analysis_delta`. → `attachment-grammar`
- **NUNCA** rutear (embeber) un turno cuyo input no es intención del usuario —un `[bg-N]`,
  un aviso del sistema—: entra por `execute(skip_routing=True)`. El routing elige por el
  tema del texto, no por la necesidad, y un resultado de 60.000 chars contra la API de
  embeddings (tope de 8192 tokens) mató la entrega. Un provider de embeddings externo
  tampoco recibe texto sin acotar. → `bg-delivery-sin-routing`
- **NUNCA** descartar el return del `dispatch()`: es la única vía por la que un resultado
  `bg-N` llega al usuario. → `background-delegation`
- **NUNCA** descartar un mensaje en vuelo que ya se confirmó (`inflight.ack`) cuando el turno
  falla o se cancela: el texto vuelve al cliente (`no_incorporados` en el `turn.failed`).
  Lo aceptado y perdido es peor que lo rechazado. → `canal-android`
- **NUNCA** soltar la marca "trabajando" de una sesión desde otra tarea que la que la puso: una
  tarea vieja que termina no libera la ficha de la nueva (la ficha es por tarea). → `canal-android`
- **NUNCA** borrar una conversación sin marcarla "borrándose" y re-chequear al lanzar un
  turno: un POST en vuelo resucita la sesión recién borrada y deja filas huérfanas. Y tras
  esperar al turno, vuelve a medir lo pendiente antes de borrar. → `canal-android`
- **NUNCA** un modo de `delegate` que espere al hijo dentro del turno: la conversación deja de
  leer mensajes hasta que termina. Siempre encola; si el agente necesita el resultado, sigue
  cuando llega el `[bg-N]`. → `delegar-siempre-en-background`
- **NUNCA** dejar en manos del modelo (ni de su prompt) algo que solo puede pedir la persona: pasar el
  tope de reanudaciones (`force_resume`) lo autoriza el executor, solo en un turno de operador, y el
  tool loop, una vez por mensaje suyo. → `reanudar-delegacion-cortada`
- **NUNCA** presentar como `running` una delegación cuyo hijo ya terminó, ni dejar su
  resultado solo en una variable local de un camino que puede fallar: una entrega fallida
  es `delivery_failed`, con el resultado guardado y cancelable. → `bg-stuck-task`
- **NUNCA** repetir un turno sin quitar el mensaje que guardó el intento fallido
  (`discard_input_on_failure`), ni hacer depender del LLM el aviso de que el LLM falló: la
  entrega fallida de un `bg-N` manda un texto fijo al canal. → `proveedor-saturado`
- **NUNCA** un provider LLM con su propio POST en `complete()`: pasa por
  `inaki/llm/http_client.py::post_json`, que espera y reintenta ante 429/503/529. Un 429 que
  sube hasta el tool loop tira todas las iteraciones hechas. → `proveedor-saturado`
- **NUNCA** reportar el fallo de una delegación con `str(exc)` crudo: un `TimeoutError` no
  trae mensaje y el padre recibe un `failed: TimeoutError: ` que no explica nada. El fallo
  se clasifica (`timeout` / `max_iterations` / `exception`) y nunca queda con `detail` vacío.
  → `bg-delegation-transcript`
- **NUNCA** dejar que un restart, `/reload` o `stop()` borre una delegación en silencio: las
  vivas pasan a `interrupted`, quedan consultables (`background_tasks(action=inspect)`) y el
  arranque avisa UNA vez por conversación. Y si el store no abre o no escribe, el log es
  **ERROR** que nombra la capacidad perdida, no WARNING. → `bg-delegation-transcript`
- **NUNCA** hacer `rmtree` sobre una ruta leída de la DB sin la compuerta de `WorkdirManager.delete`
  (absoluta, sin `..`, padre `dwss`, nombre `^[a-z0-9]{8}$`, ni la ruta ni su padre symlink):
  una fila corrupta o vieja no puede apuntar el borrado a otro lado. → `bg-delegation-transcript`
- **NUNCA** darle al hijo de una delegación las file tools del padre tal cual: se construyen con
  `build_child_file_tools`, encerradas en su directorio; `grant_parent_workspace` las amplía hasta lo
  que alcanza el padre, nunca más. → `workdir-por-delegacion`
- **NUNCA** restringir una tool solo ocultando su schema: el modelo la puede nombrar y el executor las
  conoce todas. Lo que un turno no puede usar se rechaza en el tool loop (`can_run`).
  → `workdir-por-delegacion`

**Kernel y canales**

- **NUNCA** dejar de persistir un mensaje para que un canal no lo muestre: lo que no
  escribió la persona (prompt del scheduler, `[bg-N]`) se guarda con `Message.origin` y
  el canal decide qué pintar. Sin la fila, el agente pierde el contexto. → `origen-del-mensaje`
- **NUNCA** un flag de un canal en el kernel: el kernel AVISA lo que pasa
  (`IIntermediateSink.thinking()`) y el canal decide qué mostrar (`shows_thinking`). → `kernel-limpio`
- **NUNCA** estado mutable en un use case que un canal setea "para el próximo turno": lo que
  un turno necesita entra por `execute()` o por settings; lo que un operador quiere ver sale
  por el `ITurnTracer`. → `kernel-limpio`
- **NUNCA** expresar "que no hablen solos" como una ventana de pared: en un loop bot-a-bot
  el reloj lo marca el propio loop, la ventana se le sincroniza y el presupuesto se renueva
  justo a tiempo. Se acotan las intervenciones CONSECUTIVAS, y el reset barato que no miente
  es el que exige una señal externa. → `rate-limit-por-intervenciones`
- **NUNCA** atar la persistencia de un mensaje de grupo a si dispara turno: en `listen` y
  `mention` lo que se dice es contexto y se guarda igual. Texto, audio, foto y álbum pasan
  por el MISMO gate (`GroupFlow.is_for_other` / `triggers_turn`); un handler de media que
  decide por su cuenta hace divergir la regla. En `mention`, el routing usa solo lo
  dirigido al bot (`execute(query=...)`). → `grupos-persisten-sin-turno`
- **NUNCA** cobrarle presupuesto a un silencio: si el modelo eligió `__SKIP__`, gastar cupo
  castiga justo la conducta que se quiere premiar. → `rate-limit-por-intervenciones`
- **NUNCA** acotar los fallos de autenticación solo POR PUERTA cuando cada intento puede
  estrenar una puerta nueva (un `device_id` por canje): el tope no salta jamás. Se acota
  además por IP y en total, y el cupo se reserva ANTES del `await`. → `canal-android`
- **NUNCA** loguear a INFO (ni más arriba) texto del usuario ni del modelo: args y salida de
  tools, respuestas de providers, el `str(exc)` de un provider. INFO lleva nombres, tamaños,
  tiempos y éxito; el contenido, a DEBUG. → `logs-sin-contenido`

**Tools**

- **NUNCA** decidir un privilegio dentro de una tool ni por `ContextVar`: la tool declara
  `requires_operator`, el canal decide `is_operator` y el executor lo hace cumplir
  (`IToolExecutor.execute(nombre, args, *, operator)`, sin default): todo caller, turno, slash
  command o `/admin/tool/invoke`, pasa por el mismo chequeo. Una delegación o un one-shot nunca
  hereda el privilegio. → `config-set-efimero`, `privilegio-en-el-executor`
- **NUNCA** volver a decidir quién habla o quién es operador con listas de ids en la config de un
  canal: `allowed_user_ids` y `operator_user_ids` ya no existen. Operador = privado ∧ usuario
  vinculado ∧ `role == operator` ∧ no revocado; en grupos nunca. Los slash commands se autorizan por
  el remitente exacto con `IIdentityGate.resolver`, no por turno. → `identidad-de-usuario`
- **NUNCA** un token de registro por el LLM, `history.db` ni un `ToolResult`: lo entrega el canal
  directo (`record_history=False`) y el modelo solo ve "token enviado". El texto de un token no se
  loguea, y la compuerta lo intercepta ANTES de persistir el mensaje. → `identidad-de-usuario`
- **NUNCA** guardar la identidad de una conversación por fila de historial: vive UNA vez en
  `conversation_identity` (por conversación). El historial se lee por conversación; el digest, el
  contexto por entidad y los recuerdos, por identidad. → `identidad-de-usuario`
- **NUNCA** un reetiquetado de identidad que no sea idempotente, ni sin reintento al arrancar:
  `memories` y `history` son ficheros distintos sin transacción común, y el vínculo guarda
  `reetiquetado_en` hasta que ambos terminan. → `identidad-de-usuario`
- **NUNCA** un canal llamado `user`: es el canal reservado de la identidad de una persona
  (`register_channel("user", …)` falla). → `identidad-de-usuario`
- **NUNCA** que un canal importe `inaki.identity`: `identity` es harness-global y el canal consume
  el port del kernel `IIdentityGate` (import-linter lo prohíbe). → `identidad-de-usuario`
- **NUNCA** proteger una tool entera cuando solo una operación escribe (declará
  `unlocked_operations` + `operation_param`; `config`: `get`/`list` libres, `set` del operador),
  ni despachar la operación con una función distinta de la que la autoriza: se despacha con
  `ITool.operation_of(kwargs)`. Una operación ausente falla cerrado y `ToolRegistry.register`
  valida la declaración. → `privilegio-por-operacion`
- **NUNCA** aceptar un override de runtime sin validarlo con el loader del arranque y el
  `verify()` de las factories, ni persistirlo en disco: vive en el proceso y se pierde
  en `/reload` manual (que avisa cuáles descartó), reinicio o reload fallido. → `config-set-efimero`
- **NUNCA** expresar qué no se cambia en runtime como lista de strings: es una marca del
  schema (`secret`, tipos de ruta, `fijo_en_runtime`). → `config-set-efimero`
- **NUNCA** darle a `write_file` un modo por default sobre ficheros con contenido — el
  default ES el bug. → `write-file-explicit-mode`
- **NUNCA** hacer que un `_update` descarte campos en silencio: si un campo no se puede
  cambiar, el error tiene que decirlo. → `scheduler-trigger-type-mutable`
- **NUNCA** validar un payload contra un tipo que la misma llamada está cambiando. → `scheduler-trigger-type-mutable`
- **NUNCA** crear un YAML de config propio por tool: el store compartido por namespace ya
  existe. → `tool-config-protocol`
- **NUNCA** pinnear builtins en bloque: ~25 schemas por turno degradan la selección del
  LLM y el presupuesto de tokens. → `docs/semantic-routing.md`
- **NUNCA** leer, fusionar ni deduplicar recuerdos sin filtrar por agente y por scope, ni
  filtrar DESPUÉS del corte de top-k: el filtro va dentro de `search_with_scores`. El fichero
  es compartido entre agentes, y lo que entra al prompt de un grupo o de un invitado no
  puede ser la memoria de otra persona. Ver todos los scopes es `search_all`/`list_all`,
  solo del operador. → `busqueda-de-memoria-por-scope`
- **NUNCA** purgar los módulos de las extensiones fuera del ciclo de reload del
  runner: `discover_extensions` corre por agente, y purgar ahí duplica los
  singletons de nivel módulo. Pero un reload SIN purga mezcla la skill nueva con
  la clase vieja. → `reload-refresca-extensiones`

**Datos y dominio**

- **NUNCA** copiar una base SQLite viva con `cp`: un backup la copia con `VACUUM INTO`
  (consistente con WAL y con el daemon escribiendo). Y un valor `secret` del schema NUNCA
  entra a un backup ni se cambia por un valor de relleno: se borra la clave. Lo que una base
  pierde al viajar (tokens, dispositivos, tareas con comandos) y cómo se recorta por agente
  lo declara su módulo dueño en un `DatabaseSpec` junto a su DDL, no el módulo backup; y un
  recorte NUNCA copia los rowids internos de un `vec0`: lo reconstruye con los ids que
  quedan. Y la contraseña del nivel sensible NUNCA pasa por una tool (lo que ve el LLM
  queda en `history.db`): sale del CLI o de `POST /admin/backup/exports`, y la tool rechaza
  todo argumento que no declara. → `backup-export`, `backup-selective`, `backup-surfaces`
- **NUNCA** separar el dedup de un almacén por hash del `unlink` de sus huérfanos: ambos
  corren bajo el MISMO candado, o un borrado concurrente elimina el fichero que otra fila
  acaba de reutilizar. → `canal-android`
- **NUNCA** servir un SVG inline (ni un tipo que pueda llevar script): sale como adjunto, con
  `nosniff` y `Content-Security-Policy: sandbox`. → `canal-android`
- **NUNCA** llamar `croniter` directo para calcular `next_run`: todo pasa por
  `inaki/scheduler/domain/cron.py::next_cron_occurrence()`. Evaluar cron en dos lugares con tz
  distintas causó el bug de doble ejecución por DST.
- **NUNCA** agregar `index()` a `IKnowledgeSource`: rompería las fuentes read-only.
- **NUNCA** inventar un formato de persistencia por tipo de media o por canal — la
  gramática se extiende en `inaki/shared/attachment.py`. → `attachment-grammar`
- **NUNCA** dejar un bloque de config sin tipar "para que el merge no se queje": el
  merge opera sobre dicts crudos ANTES de validar, así que tipar el destino no le
  cuesta nada. Sin tipo no se valida jamás, sus defaults se duplican en cada
  consumidor, y ninguna herramienta que lea el schema puede verlo.
  → `channels-validados-al-cargar`
- **NUNCA** escribir un segundo merge de config. La semántica vive UNA vez en
  `inaki/config/merge.py` (dict⊕dict funde, lista reemplaza, `null` pisa,
  sentinel borra, cambiar de forma entre capas es error). Si no alcanza para un caso
  nuevo, **extendé el motor**; no nazca otro al lado. → `motor-de-merge-unico`
- **NUNCA** dos caminos para construir el mismo puerto desde la config: el LLM
  del agente, los sub-agentes y `memories.llm` pasan TODOS por
  `LLMProviderFactory.create`. El camino que no usa el arranque principal es el
  que nadie prueba con la config real, y diverge en silencio (el retirado perdía
  el `type` de `providers:`). Si un consumidor necesita algo distinto, extendé la
  factory única. La prevalidación de `config` (`set`) usa `verify()`, la primera mitad de
  `create`: verificar no es construir. → `llm-un-solo-camino-de-construccion`
- **NUNCA** renombrar un campo del schema sin migración: el valor escrito con el nombre
  viejo se ignora (con aviso) y pasa a regir el default. Retirar uno que ya nadie lee no
  necesita nada. → `config-limpieza-final`, `carga-tolerante`
- **NUNCA** dejar que un agente tenga dos identidades: el registry indexa por nombre
  de carpeta y el wiring por `cfg.id`, así que si difieren cada lookup que cruza las
  dos falla en silencio y lejos de la causa (la delegación anuncia un target que no
  resuelve). La identidad se valida UNA vez, al cargar. → `agent-id-igual-al-fichero`
- **NUNCA** documentar un parámetro de config fuera de su docstring en el schema: de
  ahí salen `config-reference.md`, `global.example.yaml` y la ayuda de cualquier UI de configuración
  (`inaki gen-docs` los regenera, y un drift test los guarda). Cualquier otra copia
  nace condenada a divergir. → `docs-de-config-autogeneradas`
- **NUNCA** recortar un docstring del schema al generar un artefacto (ni al primer
  párrafo, ni a la primera línea): la regla de arriba solo se sostiene si lo escrito
  LLEGA entero. Recortar deja un agujero mudo —nadie ve lo que no se emitió— y empuja
  a documentar en otro lado. Ojo: el drift test NO lo caza, porque compara contra el
  fichero ya generado. → `docs-de-config-completas`
- **NUNCA** escribir una nota de `migraciones.md` en presente sobre el estado
  actual ("hoy todavía X", "queda pendiente Y"). Una nota es una instantánea del
  pasado: en pasado no puede caducar, en presente empieza a mentir el día que
  alguien cierra eso — y nadie relee una bitácora para corregirla. Si se cierra
  después, se agrega `*Cerrado después:*` abajo; **no se reescribe la nota**.
  → cabecera de [`migraciones.md`](docs/migraciones.md)
- **NUNCA** construir una interfaz de config sobre los ficheros crudos: se construye
  sobre la config EFECTIVA con origen (`ShowEffectiveConfigUseCase`, `inaki config
  show`, `inaki config web`). Sobre ficheros crudos + semántica de merge es el problema en el que el setup TUI se
  enterró con 5.000 líneas (retirado en 2026-09). → `config-show-effective`
- **NUNCA** ignorar algo de la config en silencio, ni abortar el arranque por ello: se ignora,
  rige la capa anterior o el default, y se anota en `ConfigIssues` nombrando fichero y clave
  (`inaki/config/tolerance.py`). Todo caller del loader pasa `issues=`. Excepción: un campo cuyo
  default borra datos, abre otra base, amplía permisos o enciende algo que actúa solo lleva `UNSAFE_DEFAULT` en el schema y
  PARA la carga, también con un typo en su nombre. Un campo nuevo así nace marcado.
  → `carga-tolerante`
- **NUNCA** dejar que un `ConfigError` cruce el composition root sin handler: un
  mensaje accionable enterrado bajo treinta frames de traceback NO es accionable.
  El borde es UNO (`inaki/config/boundary.py`), no un `try` por call-site. Y una
  vista de config que no valida con el MISMO loader del arranque puede decir "todo
  bien" sobre lo que no arranca — peor que no tenerla. → `borde-de-config`
- **NUNCA** salir con el mismo código por "config rota" y por "me caí": systemd solo lee
  el exit. Una config que ningún reinicio arregla sale con `EXIT_CONFIG` (78, la unidad
  no la reinicia); un reload sale con `EXIT_RESTART` (1), porque el reinicio desde
  disco puede arreglarlo (overrides en memoria). → `config-rota-no-reinicia`
- **NUNCA** volver al rol implícito por presencia de campo en la config de broadcast, ni
  duplicar `auth` por rol. → `broadcast-topology-config`
- **NUNCA** exponer el estado de un canal con `str(exc)` (puede llevar el token) ni con código por
  canal fuera de su paquete: cada uno lo cuenta en `IChannel.status()`. → `diagnostico-cli`
- **NUNCA** dejar el `bind()` de un puerto dentro de una tarea de fondo mientras el caller
  loguea éxito: un arranque que no puede fallar es un arranque que no se puede
  diagnosticar. → `broadcast-arranque-observable`
- **NUNCA** dar por definitivo un fallo de RED al arrancar un canal: tras un corte de luz la
  máquina arranca antes que internet. Se reintenta en segundo plano, en el canal; un token
  inválido sí falla en el acto. → `telegram-arranque-sin-red`
- **NUNCA** degradar a `WARNING` un wiring que se saltea recursos declarados en la config
  — el daemon arranca sano y el operador no tiene pista. → `broadcast-arranque-observable`
- **NUNCA** descartar en silencio un bloque de config escrito en el nivel equivocado: si
  nadie lo lee, avisá con el path válido. → `broadcast-arranque-observable`
- **NUNCA** aplicar el formateo de un canal en los call-sites: va en el BORDE del
  transporte, el punto por el que pasan TODAS sus salidas. Por call-site, cada camino
  nuevo nace roto. → `formato-en-el-borde-del-transporte`
- **NUNCA** formatear un caption con la lógica del texto: no se puede trocear (viaja
  pegado al media) y su límite es 1024, no 4096. El render EXPANDE — sin guarda de
  longitud rompés envíos que funcionaban. → `formato-en-el-borde-del-transporte`
- **NUNCA** honrar una señal de política de grupo ("habló un humano" ⇒ reset del rate
  limiter) en un solo transporte: Telegram nativo y broadcast son dos puertas al MISMO
  chat, y la regla se aplica igual en las dos. → `broadcast-human-reset`
- **NUNCA** reintentar un envío de media sin rebobinar el handle: ptb lo lee al
  CONSTRUIR el envío, así que el reintento sube un fichero vacío.
  → `formato-en-el-borde-del-transporte`
- **NUNCA** calcular la ruta de un dato de una persona en dos lugares, ni dictársela al
  LLM armada con variables del canal: la calcula `inaki/kernel/domain/entity_paths.py`
  y el prompt la recibe resuelta (`{{MEMORY.HOT_FILE}}`). Lo que un agente sabe de
  alguien vive en SU carpeta (`people/<slug>/`, `groups/<canal>/<chat>/`) y se indexa
  por identidad, nunca por el canal por el que llegó. → `user-data-layout`
- **NUNCA** un fichero derivado por agente sin el agente en la ruta: si el almacén de origen se
  comparte entre agentes, el último en escribir pisa al otro. → `digest-por-agente`
- **NUNCA** derivar la ruta de un dato harness-global de la config de un agente: vive en
  `app.data_dir` (las bases sin clave propia) o en una clave global. Y **NUNCA** cambiar lo
  que significa un path ya escrito sin migrar los valores escritos: apuntaría a un fichero
  vacío. Un `db_filename` relativo cuelga de `app.data_dir`, no del home. → `data-dir`

## Git workflow

- Never create a branch without asking me for the name first.
- Never commit without showing me the commit message for approval.
- Always ask before running `git merge` or `git push`.
- Preferred branch naming: `feature/`, `fix/`, `refactor/`, `experiment/`

## Referencias

### Arquitectura y convenciones

| Documento | Contiene |
|---|---|
| [`docs/arquitectura.md`](docs/arquitectura.md) | Texto completo de las reglas estructurales: capas, canal THIN, tiers de recursos, wiring/DI y delegación con herencia |
| [`docs/convenciones.md`](docs/convenciones.md) | Invariantes por subsistema: turno/RunAgent, tools, routing, knowledge, scheduler, canales, config, fotos |
| [`docs/migraciones.md`](docs/migraciones.md) | Historial de migraciones: breaking changes, acciones del operador, cambios de comportamiento observable |
| [`docs/modelo_de_datos.md`](docs/modelo_de_datos.md) | Entidades, value objects, jerarquía de errores, ports y `ToolResult` |
| [`docs/flujo_ejecucion.md`](docs/flujo_ejecucion.md) | El turno extremo a extremo (`RunAgentUseCase`, tool loop, fotos), arranque y bootstrap, ciclo de vida de los runtimes, consolidación y reconciliación |

### Subsistemas

| Documento | Contiene |
|---|---|
| [`docs/configuracion.md`](docs/configuracion.md) | **Índice de config** — a qué doc ir, `inaki config show`, los ficheros, las 2 capas. No lista campos |
| [`docs/config-reference.md`](docs/config-reference.md) | Referencia de config **autogenerada** desde el schema Pydantic (`GlobalConfig` / `AgentConfig`) |
| [`docs/instance-home.md`](docs/instance-home.md) | `--home` / `INAKI_HOME` y resolución de paths de runtime |
| [`docs/tool-config-protocol.md`](docs/tool-config-protocol.md) | `config/tool_config.yaml`: config de tools, cifrado en reposo, `configure` conversacional |
| [`docs/contexto-por-entidad.md`](docs/contexto-por-entidad.md) | Memoria caliente e instrucciones por canal en la carpeta del agente (`people/`, `groups/`, `channels/`) |
| [`docs/workspace-containment.md`](docs/workspace-containment.md) | `workspace.containment`: qué paths ven las file tools |
| [`docs/transcripcion.md`](docs/transcripcion.md) | Transcripción de voz en Telegram: providers, flags, flujo del handler |
| [`docs/admin-api.md`](docs/admin-api.md) | Endpoints HTTP del daemon, bodies y códigos de error |
| [`docs/canal-gateway.md`](docs/canal-gateway.md) | Canal gateway (apps cliente; nota `canal-gateway`): listener `/v1` global, emparejado, API, contrato SSE, turnos persistente y efímero, media, borrado de sesiones, tools de dispositivo (las declara cada cliente) |
| [`docs/prompt_builder.md`](docs/prompt_builder.md) | Construcción del prompt y tabla de variables `{{CHANNEL.*}}` |
| [`docs/semantic-routing.md`](docs/semantic-routing.md) | Selección RAG de tools, `tools.pinned` y page-in |
| [`docs/scheduler-spec.md`](docs/scheduler-spec.md) | Spec del scheduler: triggers, task kinds, dispatch |
| [`docs/knowledge.md`](docs/knowledge.md) | Fuentes de conocimiento, ingest y extensiones |
| [`docs/tools_y_skills.md`](docs/tools_y_skills.md) | Cómo escribir una tool y una skill, con ejemplos completos |
| [`docs/face-recognition.md`](docs/face-recognition.md) | Reconocimiento facial: `faces.db`, enrolado, cambio de modelo |
| [`docs/backup.md`](docs/backup.md) | `inaki backup export`, la tool `backup` y `/admin/backup`: formato del ZIP, `manifest.json`, qué viaja y qué no, jobs del daemon, retención, garantías de consistencia y credenciales |

### Operación y pruebas manuales

| Documento | Contiene |
|---|---|
| [`docs/diagnostico-cli.md`](docs/diagnostico-cli.md) | Diagnóstico desde la terminal: `inaki status`, `inaki logs`, `inaki history`, `inaki memory`, `inaki config get` |
| [`docs/broadcast-smoke.md`](docs/broadcast-smoke.md) | Smoke test del broadcast TCP entre Pis + bootstrap |

> Los subdirectorios de `docs/` están gitignoreados: son material de trabajo
> local (planes de refactor, borradores), no documentación del repo. Los planes
> viven en `docs/plans/` y **no se versionan** — no los enlaces desde un fichero
> tracked, que el enlace nace roto para cualquiera que clone.

**GitHub**: https://github.com/alberto2112/inaki
