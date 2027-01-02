# Notas de migración

Historial de cambios que rompen compatibilidad, requieren acción del operador o
cambian comportamiento observable. Cada nota explica **el bug o la decisión**, el
**cambio**, y el **invariante que dejó** ("NUNCA volver a…").

Orden: **cronológico inverso** (la más reciente primero).

> Los invariantes destilados de estas notas viven en `CLAUDE.md` → "Invariantes".
> Este documento es el porqué; `CLAUDE.md` es el qué.

**Cómo se escribe una nota (y por qué importa el tiempo verbal).** Una nota es
una **instantánea**: describe el sistema *como estaba* cuando se hizo el cambio.
Por eso va en **pasado**. Una bitácora no puede quedar desactualizada mientras
hable del pasado — pero en el momento en que una nota afirma algo en presente
sobre el estado actual ("hoy todavía X", "queda pendiente Y"), esa frase empieza
a caducar, y **nadie relee una bitácora para corregirla**.

Cuando algo que una nota daba por abierto se cierra después, **no se reescribe la
nota**: se le agrega abajo una línea `*Cerrado después:*` apuntando a la nota que
lo cerró. Así el registro de que estuvo abierto se conserva —que es para lo que
existe este documento— y la contradicción no queda flotando.

> Esta convención salió de un caso real: una nota afirmaba en presente que
> `TelegramChannelConfig` conservaba `extra="allow"` y que un agente inválido
> desaparecía con WARNING, cuando `config-falla-ruidoso` ya había puesto
> `extra="forbid"` en todo el schema. Otra se contradecía a sí misma cinco líneas
> más abajo: decía "hay que navegar el árbol para ver una credencial" y después
> "la Fase 5 los cerró". Alguien parcheó el final y dejó el principio mintiendo.

## Índice por acción del operador

### Requieren acción manual

| Nota | Acción |
|---|---|
| [`tools-declaradas-por-el-cliente`](#tools-declaradas-por-el-cliente) | **Actualizar las apps (Android y escritorio) a la vez que el servidor**: una app anterior recibe `410` al anunciar sus tools de dispositivo y los agentes dejan de verlas; el chat sigue funcionando |
| [`canales-enabled`](#canales-enabled) | **Apaga Telegram y la app hasta editar la config**: agregar `enabled: true` en `channels.telegram` y `channels.gateway` de cada agente que los use. Con el daemon parado y DESPUÉS de actualizar: la versión anterior rechaza la clave |
| [`web-search-como-extension`](#web-search-como-extension) | **El agente pierde `web_search` si su carpeta no está en `app.ext_dirs`**: actualizar `ext/public` (repo `inaki-ext`) en cada máquina y comprobar con `inaki tool --list` (o el log de arranque) que la extensión `web_search` carga. La api_key ya guardada sigue valiendo: el namespace `web_search` de `tool_config.yaml` no cambió |
| [`device-tools-por-agente`](#device-tools-por-agente) | **Actualizar la app Android**: una app vieja recibe `410` al anunciar sus tools de dispositivo y los agentes dejan de verlas. La nueva otorga cada tool a un agente; todo arranca apagado |
| [`data-dir`](#data-dir) | **Puede impedir el arranque**: si `background_tasks.db`, `faces.db` o `telegram_files.db` estaban junto al historial del primer agente y no en `data/`, el arranque sale con exit 78 nombrando las dos rutas: moverlas (con `-wal`/`-shm`) con el daemon parado. Los `db_filename` escritos se reescriben solos y siguen apuntando a los mismos ficheros |
| [`user-data-layout`](#user-data-layout) | **La memoria caliente y las instrucciones por canal dejan de leerse de `~/.inaki/users/`**: mover `users/user/<slug>.md` a `agents/main/<id>/people/<slug>/hot.md`, los ficheros de grupo `users/<canal>/<chat_id>.md` a `groups/<canal>/<chat_id>/hot.md` y `users/<canal>/_common.md` a `channels/<canal>.md` del agente que corresponda; en `SOUL.md`, nombrar el fichero con `{{MEMORY.HOT_FILE}}`; para que el CLI se una al resto de canales, `channels.cli.user: <slug>`. `memories.digest_filename` se quita solo del YAML y los digests se regeneran al arrancar |
| [`transcription-enabled`](#transcription-enabled) | **Puede apagar la transcripción**: si un agente transcribía sin `voice_enabled` escrito en su YAML, agregar `transcription: {enabled: true}` (el default pasó a `false`). Los valores escritos se migran solos |
| [`agente-como-carpeta`](#agente-como-carpeta) | **Impide el arranque hasta convertir los agentes**: cada `agents/<id>.yaml` pasa a la carpeta `agents/main/<id>/` (`system_prompt` → cuerpo de `SOUL.md`, `name`/`description` → frontmatter, el resto → `config.yaml`) y cada `agents/sub-agents/<id>.yaml` a `agents/sub/<id>/`. Antes, arrancar una vez con la versión anterior |
| [`canal-android`](#canal-android) | Para usar la app: **reinstalar el paquete** en cada máquina (dependencia nueva `python-multipart`), declarar `channels.android` en algún agente y apuntar cloudflared a `127.0.0.1:6510`. Sin esa declaración no cambia nada |
| [`identidad-de-usuario`](#identidad-de-usuario) | **El bot deja de responder por privado hasta que alguien se vincule**: `inaki users add <id> --operator` y mandar el token al bot (o `/start <token>`). El arranque quita `allowed_user_ids`/`operator_user_ids` del YAML y loguea sus valores en INFO: anotarlos antes de reiniciar. Respaldar `data/` y `mem/` |
| [`service-install-bajo-sudo`](#service-install-bajo-sudo) | Si instalaste la unidad con `sudo inaki service install`, mirá `systemctl cat inaki`: si dice `/root/.inaki`, re-correr `inaki service install` (con o sin sudo) con esta versión — la unidad vieja no arranca (`200/CHDIR`) |
| [`config-rota-no-reinicia`](#config-rota-no-reinicia) | Re-correr `inaki service install` en cada máquina para que la unidad tenga `RestartPreventExitStatus=78` (sin eso, una config rota sigue en loop de reinicios) |
| [`openai-habla-responses`](#openai-habla-responses) | **Puede impedir el arranque**: cambiar `provider: openai_responses` por `provider: openai` en `llm`/`memories.llm` y borrar la entrada `providers.openai_responses` (su `api_key` ya está en `providers.openai`). Con modelos de razonamiento, subir `llm.timeout_seconds` (el adapter pasó a respetarlo; antes usaba 120 fijos) |
| [`agent-id-igual-al-fichero`](#agent-id-igual-al-fichero) | **Puede impedir el arranque**: renombrar el YAML de cada agente/sub-agente cuyo `id:` no coincide con el nombre del fichero (o cambiar el `id:`) |
| [`scheduler-trigger-type-mutable`](#scheduler-trigger-type-mutable) | **Chequeo previo al deploy**: query SQL sobre `scheduler.db` buscando filas incoherentes |
| [`tool-config-protocol`](#tool-config-protocol) | Borrar YAMLs huérfanos per-tool + `~/.inaki/.env`; reconfigurar credenciales por chat |
| [`multi-agent-telegram-broadcast`](#multi-agent-telegram-broadcast) | **Borrar** `history.db` e `inaki.db` |
| [`telegram-photo-recognition`](#telegram-photo-recognition) | **Borrar** `history.db` e `inaki.db`; agregar bloque `photos:` |
| [`broadcast-cross-agent-events`](#broadcast-cross-agent-events) | Parar el daemon en **TODOS** los Pis del LAN a la vez (wire format incompatible) |
| [`memory-management-tools`](#memory-management-tools) | `ALTER TABLE` + recrear índice parcial en `inaki.db` |
| [`memory-scoped-by-channel-chat`](#memory-scoped-by-channel-chat) | `ALTER TABLE` en caliente + revisar override de `digest_filename` |
| [`telegram-group-auth`](#telegram-group-auth) | Agregar `chat_id` a `allowed_chat_ids` o el bot deja de responder en grupos |
| [`channel-contextid`](#channel-contextid) | `mv` de los ficheros de contexto a `{context_id}.md` + cambiar la variable del prompt |
| [`per-user-context-files`](#per-user-context-files) | *(superseded)* `mv` de `USER.md` a `users/{channel}/…` |
| [`carga-tolerante`](#carga-tolerante) | Ninguna obligatoria. Conviene mirar `inaki status`: lista lo que Inaki ignora de los YAML |
| [`config-falla-ruidoso`](#config-falla-ruidoso) | **Puede impedir el arranque**: corregir el typo/valor que el error nombra (antes se ignoraba en silencio) |
| [`kernel-plano`](#kernel-plano) | Sin cambios de comportamiento: `inaki/kernel` pierde un nivel (`domain/`, `ports/` planos; el turno en la raíz) |
| [`refactor-modular`](#refactor-modular) | Índice del refactor modular 2026-09 (fases 0–12, PRs #40–#60): qué se movió y qué nota dejó cada fase |
| [`agentes-y-providers-web`](#agentes-y-providers-web) | La UI de config crea y borra agentes y providers (validado, con rollback y con guards para `default_agent` y providers en uso); borrar un agente no toca sus datos |
| [`config-web`](#config-web) | Comando nuevo `inaki config web` y endpoints `/admin/config/*` en el admin server: la config efectiva con origen, editable por capa y validada con el loader del arranque |
| [`instalacion-como-producto`](#instalacion-como-producto) | Nuevos `inaki init` e `inaki service install\|uninstall`; `systemd/install.sh` desaparece; el symlink `/usr/local/bin/inaki` pasa a ser opt-in (`--link-cli`); `insightface` es el extra `faces`; `tokenizers` declarado |
| [`telegram-composicion`](#telegram-composicion) | Sin cambios de comportamiento: `TelegramBot` deja los mixins y compone objetos con constructor explícito (`auth`, `reactions`, `rate_limit`, `turn`, `group_flow`, `broadcast/ingress`, `media`, `commands`) |
| [`instalacion-como-producto`](#instalacion-como-producto) | Con fotos activas: instalar el extra `faces`; cuando convenga, `inaki service install` reemplaza la unidad de `install.sh` (la vieja sigue arrancando gracias a `main.py`) |
| [`kernel-limpio`](#kernel-limpio) | `"Thinking..."` deja de persistirse en `history.db`; el análisis de fotos sale como traza `photo.analysis` en vez de `/tmp`; `user.timezone` por fin llega al prompt |
| [`runtimes-tipados`](#runtimes-tipados) | Sin cambios de comportamiento: `container.py` desaparece; `inaki/app/assembly.py` entrega `AgentRuntime`/`HarnessRuntime` inmutables |
| [`wiring-por-modulo`](#wiring-por-modulo) | Sin cambios de comportamiento: cada módulo se ensambla en su `wiring.py`; `container.py` queda como orquestador fino |
| [`kernel-y-fachada-de-tools`](#kernel-y-fachada-de-tools) | **Extensiones**: reemplazar `from core.ports.outbound.*` por `from inaki.tools import ...` (dos `sd`); una extensión sin migrar se saltea con `WARNING` |
| [`roles-en-ingles`](#roles-en-ingles) | `inaki users add --operador` pasó a `--operator`; `inaki users role` acepta `operator`/`guest`. Clientes del gateway que leían `usuario.rol` reciben `operator`/`guest` |
| [`modulos-tools-llm-extensions`](#modulos-tools-llm-extensions) | `app.ext_dirs` relativo pasa a anclarse al **home**, no al cwd: si las extensiones viven en el árbol del código, poner el path absoluto |

### Migración automática en caliente — sin acción

`carpetas-de-sesiones` (agrega las tablas `carpetas` y `carpeta_sesiones` a `gateway.db`),
`instrucciones-por-conversacion` (agrega la tabla `conversation_instructions` a `history.db` y pasa ahí las instrucciones de sesión de `gateway.db`),
`cola-de-mensajes` (agrega `delivery` a `history`),
`resultado-de-tools` (agrega `tool_ok` a `history`),
`client-message-id` (agrega `client_message_id` a `history`),
`biblioteca-de-medios` (agrega `origen` a `ficheros` de `gateway.db` y lo rellena desde el historial),
`cascada-de-audios` (agrega `voz` a `ficheros` de `gateway.db`; las filas viejas no se reescriben),
`origen-del-mensaje` (agrega `origin` a `history`),
`tool-output-completo` (agrega `full_ref`/`full_content` a `history`),
`persist-tool-calls`, `groups-vs-broadcast`, `tool-config-own-file`,
`agent-state-scoped-by-channel-chat`, `secrets-layer-eradication`,
`channels-validados-al-cargar`, `motor-de-merge-unico`, `kernel-limpio` (quita `photos.debug`
de `global.yaml`), `photos-scene-por-agente` (mueve `photos.enrollment_chats` a `photos.faces`), `knowledge-token-budget-retirado` (quita
`knowledge.token_budget_warn_threshold` de `global.yaml`), `digest-por-agente` (reescribe el literal del viejo default de `memories.digest_filename` y regenera los digests por agente al arrancar), `identidad-de-usuario` (quita `allowed_user_ids` y `operator_user_ids` de `channels.telegram`; la acción del operador está en la tabla de arriba), `transcription-enabled` (quita `channels.*.voice_enabled` y copia su valor escrito a `transcription.enabled`; la acción del operador está en la tabla de arriba), `canal-gateway` (renombra `channels.android`/`listeners.android` a `gateway` en la config y `android` a `gateway` en las bases, el certificado, la DB y las carpetas del canal al arrancar el daemon).

### Sin migración — pero cambian comportamiento observable

| Nota | Cambio observable |
|---|---|
| [`reanudar-delegacion-cortada`](#reanudar-delegacion-cortada) | Una delegación cortada por tiempo o por iteraciones se reanuda con `delegate(resume=)`, con el presupuesto entero. Tope de 7 reanudaciones y corte a las dos seguidas sin avance; pasarlos (`force_resume`) lo pide el operador |
| [`workdir-por-delegacion`](#workdir-por-delegacion) | Cada delegación tiene siempre su directorio de trabajo y las tools de ficheros del sub-agente no salen de él, salvo `delegate(grant_parent_workspace=true)`. `delegation.grant_workdir` se retiró: si sigue en el YAML se ignora con un aviso |
| [`delegar-siempre-en-background`](#delegar-siempre-en-background) | `delegate` perdió el parámetro `wait`: siempre corre en background y el resultado llega como `[bg-N]`. `delegation.timeout_seconds` pasó de 60 a 300 por defecto |
| [`dispositivos-de-otros-operadores`](#dispositivos-de-otros-operadores) | En un chat de la app, un operador puede elegir un dispositivo que otro operador comparte con ese agente, también un ordenador. Requiere las apps actualizadas |
| [`alias-de-tools`](#alias-de-tools) | Una llamada a `bash`, `run_command` u otro nombre inventado ejecuta `shell_exec` en vez de fallar, y el historial guarda el nombre real. Requiere también `ext/public` (repo `inaki-ext`) actualizado |
| [`knowledge-escritura-del-operador`](#knowledge-escritura-del-operador) | La tool `knowledge_admin` solo agrega, reindexa o borra documentos a pedido del operador, en privado. Un usuario normal, un grupo, un sub-agente o una tarea programada reciben un rechazo; `list`, `stats` y `sources` siguen libres. Para automatizarlo: `inaki knowledge ingest` |
| [`logs-sin-contenido-resto`](#logs-sin-contenido-resto) | Las transcripciones de voz, los mensajes de broadcast y otros textos de usuarios o del modelo dejan de salir en los logs normales. Para verlos: `inaki --debug daemon` |
| [`secciones-del-turno`](#secciones-del-turno) | Un agente con Telegram conserva en el prompt la descripción de sus sub-agentes (qué hace cada uno y con qué tools), en todos sus canales; antes la perdía con el primer turno de Telegram. Puede cambiar cuándo y a quién delega |
| [`edicion-no-repite-tarea`](#edicion-no-repite-tarea) | Editar una tarea única ya ejecutada no la vuelve a ejecutar, salvo que cambie la fecha o pase a recurrente. Para reactivar una fallida o perdida sin cambiarla: `inaki scheduler enable <id>` |
| [`cli-ayuda-veraz`](#cli-ayuda-veraz) | Los comandos que trabajan sobre la instancia local (`scheduler`, `users`, `knowledge`, `backup`, `config`, `agents`, `gateway`, `service`, `init`) dan error con `--remote` o `INAKI_REMOTE` en vez de ignorarlos. `scheduler` y `knowledge` pasan a español: un script que lea sus mensajes en inglés deja de reconocerlos |
| [`sessions-create`](#sessions-create) | Comando nuevo `inaki sessions create`: crea una sesión del gateway desde la terminal, sin daemon (ver [`canal-gateway.md`](canal-gateway.md#sesiones-desde-la-terminal-inaki-sessions)) |
| [`instrucciones-por-conversacion`](#instrucciones-por-conversacion) | Cualquier conversación, también un chat o grupo de Telegram, puede tener instrucciones propias; se editan con `inaki sessions instructions` (ver [`contexto-por-entidad.md`](contexto-por-entidad.md#instrucciones-de-una-conversación)) |
| [`informe-al-agotar-iteraciones`](#informe-al-agotar-iteraciones) | Un sub-agente que agota sus iteraciones entrega lo que tenga, marcado `INCOMPLETE`, en vez de un error sin contenido. Cuesta una llamada más al LLM |
| [`proveedor-saturado`](#proveedor-saturado) | Ante un 429/503/529 del proveedor LLM el turno espera y reintenta (hasta 2 minutos) en vez de fallar. Un `[bg-N]` que no se pudo entregar queda UNA vez en el historial y la persona recibe un aviso en el chat |
| [`diagnostico-cli`](#diagnostico-cli) | Comandos nuevos de diagnóstico desde la terminal: `inaki status`, `inaki logs`, `inaki history`, `inaki memory` e `inaki config get` (ver [`diagnostico-cli.md`](diagnostico-cli.md)) |
| [`sessions-cli`](#sessions-cli) | Comando nuevo `inaki sessions` (`find`, `list`, `mark`, `show`): las sesiones del gateway desde la terminal, sin daemon (ver [`canal-gateway.md`](canal-gateway.md#sesiones-desde-la-terminal-inaki-sessions)) |
| [`telegram-arranque-sin-red`](#telegram-arranque-sin-red) | Si no hay internet al arrancar, el bot de Telegram reintenta en segundo plano hasta conectar; antes quedaba mudo hasta reiniciar el servicio |
| [`config-web-rediseno`](#config-web-rediseno) | `inaki config web` cambia de aspecto: resumen por agente, detalle de cada ajuste y revisión antes de guardar. Los prompts se editan en Markdown con buscador de variables. `/admin/config/effective` suma `solo_global` y hay una ruta nueva, `/admin/config/prompt-variables` |
| [`token-sin-rastro`](#token-sin-rastro) | En el gateway, el token de registro que entrega la tool `users` llega como `secret.notice` (aviso en la app hasta cerrarlo) y ya no como mensaje. **Actualizar la app Android a la vez**: una anterior ignora el evento y no muestra el token |
| [`stop-interrumpe-tools`](#stop-interrumpe-tools) | El stop (app y `/stop` de Telegram) corta en el momento la tool en curso si es `interruptible`, y al subagente de `delegate(wait=true)`; antes esperaba a que terminara. Las extensiones se actualizan aparte |
| [`reconcile-task-por-agente`](#reconcile-task-por-agente) | Deshabilitar `memories.reconciliation.enabled` en un agente borra su tarea builtin `reconcile_memory_<id>` en el siguiente arranque o reload (antes seguía disparando y fallando). El id de esa tarea pertenece al agente y no cambia cuando otro agente habilita o deshabilita la reconciliación |
| [`primer-arranque-web`](#primer-arranque-web) | `inaki daemon` sin agentes ya no sale con exit 78: sirve una página de primer arranque en `0.0.0.0:{admin.port}` (HTTP simple, código de un solo uso en la terminal) y al terminar sigue con el arranque normal. El QR de emparejado puede llevar la dirección del servidor (`addr`) |
| [`ficheros-desde-tareas`](#ficheros-desde-tareas) | `send_file`, `send_artifact` y la entrega del ZIP de `backup` funcionan en un turno sin remitente (`agent_send` del scheduler, `[bg-N]`): el fichero va a la conversación del turno. Sin conversación siguen fallando, con otro texto de error |
| [`avatar-del-agente`](#avatar-del-agente) | Cada agente de `/v1/me` y del emparejado trae `avatar` (versión o `null`); rutas nuevas `GET`/`PUT`/`DELETE /v1/agents/{id}/avatar` (escribir, solo operadores) y comando `inaki agents avatar set\|rm`. La app Android deja de guardar la foto del agente en el teléfono: las fotos locales se descartan y se vuelven a subir desde la app |
| [`privilegio-en-el-executor`](#privilegio-en-el-executor) | Sin cambios para los usuarios. Una extensión o un test que llamaba `IToolExecutor.execute(nombre, **kwargs)` pasa a `execute(nombre, args, operator=...)`; una llamada privilegiada sin operador devuelve el rechazo de privilegio desde cualquier caller |
| [`backup-android`](#backup-android) | Slash `/backup` en el gateway para la pantalla de exportar de la app (con `agentes=todos\|a,b`); `listeners.gateway.max_agent_file_mb` pasa de 50 a 150 MB por defecto; `sub_agents`/`extensions` aceptan `"needed"`; el interruptor de cachés de la web pasa a llamarse "datos regenerables" (ver [`canal-gateway.md`](canal-gateway.md#comandos-slash)) |
| [`backup-send`](#backup-send) | La tool `backup` entrega el ZIP en la conversación: `export` con `send: true` y la operación `send` (ver [`backup.md`](backup.md#recibir-la-copia-en-la-conversación-send)) |
| [`backup-web`](#backup-web) | Pantalla nueva `/admin/backup/ui` en el daemon para hacer, seguir, descargar y cancelar copias, enlazada desde la web de config (ver [`backup.md`](backup.md#la-pantalla-web-adminbackupui)) |
| [`backup-surfaces`](#backup-surfaces) | Tool nueva `backup` (solo operador, agentes regulares del daemon) y endpoints `POST /admin/backup/exports` y `GET /admin/backup/exports/{id}/download`. Bloque nuevo `backup.retention_days` (7 por defecto): las copias de `<home>/backups` de más de 7 días se borran en la siguiente exportación, también desde `inaki backup export`. Al apagarse, uvicorn espera como mucho 5 s a las peticiones en curso (en un reload, sin tope, como antes) (ver [`backup.md`](backup.md)) |
| [`backup-selective`](#backup-selective) | `inaki backup export` exporta una parte (`--agent`, `--sub-agent`, `--db`, `--workspace`, `--ext`, `--no-config`) recortando cada base compartida a los agentes elegidos, y con `--include-sensitive` cifra las credenciales en `secrets.enc`. Comando nuevo `inaki backup inspect`. El bloque `selection` del manifest gana campos; los workspaces dejan de llevar `gateway/efimeras/` y `dwss/` también en la copia completa (ver [`backup.md`](backup.md)) |
| [`backup-export`](#backup-export) | Comando nuevo `inaki backup export`: la instancia entera en un ZIP sin credenciales, en `<home>/backups/` (ver [`backup.md`](backup.md)). Las tres bases sin clave propia toman su nombre de `inaki/app/instance_files.py` |
| [`migraciones-retiradas`](#migraciones-retiradas) | Una instalación anterior a 2026-12-13 que no arrancó nunca con la versión que la migraba deja de convertirse sola: una clave vieja del YAML aborta como clave desconocida, una base en su sitio viejo se crea vacía y una base SQLite con el schema viejo falla al usarse. Antes, arrancar una vez con la versión anterior (commit `2441865`) |
| [`busqueda-de-memoria-por-scope`](#busqueda-de-memoria-por-scope) | El agente deja de ver, en un grupo o con otra persona, los recuerdos de las demás conversaciones: la búsqueda de la tool `memory` y los recuerdos que entran solos al prompt se limitan al agente y a la conversación. El operador pide los de todas con `search_all`/`list_all`. `update`/`delete` rechazan ids de otro agente |
| [`scope-de-historial-por-canal`](#scope-de-historial-por-canal) | Un `agent_send` con `output_channel` persiste su turno en el scope que dice el canal destino (en `gateway`, la sesión) y lo persiste también en una corrida manual (`scheduler run`). Las sesiones del gateway dejan de recibir avisos y no leídos de mensajes que no se podían leer |
| [`identificadores-en-ingles`](#identificadores-en-ingles) | Las trazas de `inaki --debug daemon` (`<home>/debug/turns/`) llaman `is_operator` al campo que se llamaba `es_operador`. Las extensiones que importen nombres internos de `inaki.*` en español los encuentran en inglés (p. ej. `Rol` → `UserRole`) |
| [`logs-sin-contenido`](#logs-sin-contenido) | Los logs INFO ya no llevan fragmentos del texto del usuario ni del modelo (args y salida de tools, respuestas de los providers): pasaron a DEBUG, y se ven con `inaki --debug daemon`. Afecta a TODOS los canales |
| [`kernel-para-turnos-sin-historia`](#kernel-para-turnos-sin-historia) | Sin cambios de comportamiento para los canales existentes: el kernel suma `execute_inyectado`, `ITool.trace_operations`/`leaves_trace`, `IIntermediateSink.tool_started/tool_finished`, `ChannelContext.reply_to`, `IHistoryStore.load_page`/`count_uninfused` y la consolidación de UNA conversación |
| [`photos-scene-por-agente`](#photos-scene-por-agente) | `photos.scene` se puede pisar en `agents/{id}.yaml` (antes abortaba la carga como "config de nivel GLOBAL"); `photos.faces`/`dedup`/`enabled` en un agente siguen abortando, ahora nombrando el campo. `photos.enrollment_chats` pasa a `photos.faces.enrollment_chats`: el arranque lo migra solo en `global.yaml` |
| [`delegation-resume`](#delegation-resume) | Un hijo background puede pausar con UNA pregunta (`[bg-N] needs_input`, estado nuevo `awaiting_input`, no terminal, sobrevive al reinicio) y el padre la reanuda con `delegate(resume="bg-N", task=<respuesta>)` sobre la MISMA fila y transcript. `agent_id` deja de ser `required` en el schema de `delegate`; `background_tasks` muestra la pregunta pendiente. Sin migración ni config; rollback: `DELETE FROM bg_tasks WHERE status='awaiting_input'` (ver la nota) |
| [`bg-delivery-sin-routing`](#bg-delivery-sin-routing) | El turno que entrega un `[bg-N]` (o el aviso de interrupción) ya no hace semantic routing ni pre-fetch de knowledge: ve las tools/skills sticky de la conversación más `tools.pinned`, en vez de las que matchean el tema del resultado. El provider de embeddings `openai` recorta la entrada a 24.000 chars y el error de OpenAI ahora trae el cuerpo de la respuesta |
| [`bg-delegation-transcript`](#bg-delegation-transcript) | Las delegaciones en background sobreviven al reinicio: ids `bg-1000+` en `background_tasks.db`, transcript completo consultable con `background_tasks(action=inspect)`, fallos con diagnóstico (ya no `TimeoutError: ` vacío) y aviso agrupado de lo que un reinicio / `/reload` cortó. Opt-in `delegation.grant_workdir` (directorio de trabajo `dwss/<8>` por delegación) y parámetro `input_files` de `delegate` |
| [`grupos-persisten-sin-turno`](#grupos-persisten-sin-turno) | Telegram, grupos en `mention`/`listen`: los mensajes que no invocan al LLM se guardan en el historial (texto, fotos analizadas, audios transcriptos) y el agente los ve como contexto cuando lo mencionan. En `mention`, un audio o una foto sin mención ya no disparan respuesta, y una mención en el caption de un media cuenta. El análisis de fotos y la transcripción corren sobre todo lo que llega al grupo |
| [`bg-scope-del-turno`](#bg-scope-del-turno) | Una delegación lanzada desde el turno que procesa un `[bg-N]` (o desde un `agent_send`) devuelve su resultado a ESA conversación (antes se perdía en el historial `("", "")` sin avisar a nadie). Una respuesta de bg-N sin canal de destino deja un WARNING |
| [`model-con-provider`](#model-con-provider) | Telegram: `/model <provider> <modelo>` cambia `llm.provider` y `llm.model` juntos, en un solo `set` (un reinicio). `/model <modelo>` sigue cambiando solo el modelo; sin argumentos muestra provider y modelo. Un `config set` con un mapa reporta solo las claves pedidas, no el bloque entero |
| [`tool-output-completo`](#tool-output-completo) | Un tool result largo se persiste cabeza (40 %) + cola (60 %) en vez de solo cabeza; el marcador dice cuántos chars se omitieron y trae una `ref`. El output completo queda en la misma fila de `history.db` y se lee con la tool nueva `tool_output` |
| [`slash-de-config`](#slash-de-config) | Telegram: se retiró `/clear_all` (borraba el historial del agente en TODOS los chats; `/clear` sigue limpiando el chat actual). Slash nuevos `/model`, `/effort` y `/temperature`: sin argumento muestran el valor, con uno lo cambian en caliente vía la tool `config` (`set`, efímero, solo el operador por privado) |
| [`operator-user-ids`](#operator-user-ids) | Campo nuevo `channels.telegram.operator_user_ids`: quién es operador deja de colgar de `allowed_user_ids`. Vacía hereda `allowed_user_ids` (sin cambios para las configs existentes); declarada, solo esos ids son operadores. Un operador fuera de una `allowed_user_ids` no vacía **aborta la carga** con un error que nombra los ids |
| [`privilegio-por-operacion`](#privilegio-por-operacion) | `config_set` dejó de existir: es la operación `set` de la tool `config`, que ahora es privilegiada POR OPERACIÓN (`get`/`list` libres para cualquier turno, `set` solo del operador). Un historial viejo puede mencionar `config_set`. En un sub-agente o fuera del daemon `config` sigue siendo solo lectura. El hijo de una delegación ve `config` y el kernel le rechaza `set` |
| [`config-set-efimero`](#config-set-efimero) | Tool nueva `config_set` (solo a pedido del operador): el agente cambia un parámetro de su config EN MEMORIA y el daemon se reconstruye con él. El `/reload` manual (REST, CLI y Telegram) **descarta** esos cambios y avisa cuáles (`POST /admin/reload` suma `overrides_descartados`); un reinicio o un reload fallido los pierde todos. Con `allowed_user_ids` vacía nadie es operador. El `/reload` de Telegram pide el reload antes de responder |
| [`reload-fallido-reinicia`](#reload-fallido-reinicia) | Un `/reload` cuyo ensamblado falla termina con **exit 1** y systemd reinicia el servicio desde disco (antes, exit 0: daemon muerto en silencio). Un `llm.provider`/`embedding.provider` inexistente sale como `Error de configuración` limpio, al arrancar y al recargar (antes, traceback de `ValueError`) |
| [`ventana-cuenta-conversacion`](#ventana-cuenta-conversacion) | `chat_history.max_messages` cuenta conversación, no filas → con `persist_tool_calls` el LLM ve **más** historial (el rastro de tools que cae en la ventana viaja gratis) |
| [`llm-un-solo-camino-de-construccion`](#llm-un-solo-camino-de-construccion) | `memories.llm.provider` acepta una entrada con `type` explícito (antes abortaba con `Proveedor LLM '<key>' no encontrado`); una entrada sin `api_key` para un adapter que la exige aborta con `ConfigError` que la nombra, también en `llm` (antes, un `LLMError` del adapter) |
| [`timestamps-solo-en-user`](#timestamps-solo-en-user) | Con `add_llm_timestamp`, las respuestas del asistente dejaron de llevar `[ts]` en el prompt, y en un bloque de grupo cada mensaje lleva su propia hora (antes, solo el primero) |
| [`rotulo-del-emisor-en-grupos`](#rotulo-del-emisor-en-grupos) | En grupos el historial rotula a cada emisor como `@username (Nombre Apellido)` (antes, el username pelado); los bots, vía broadcast, igual. Filas viejas quedan con el formato anterior |
| [`bg-stuck-task`](#bg-stuck-task) | Un `bg-N` cuya entrega falla pasa a `delivery_failed` (antes quedaba `running` para siempre); tool nueva `background_tasks` para listar y cancelar |
| [`outbound-send-single-owner`](#outbound-send-single-owner) | `persist_tool_calls` pasa a `true` por default → `history.db` crece más rápido |
| [`trim-cuenta-conversacion`](#trim-cuenta-conversacion) | `keep_last_messages` cuenta conversación, no filas → se retiene **más** historial |
| [`search-history-retention-horizon`](#search-history-retention-horizon) | `search_history` declara hasta dónde llega el registro; un resultado vacío deja de leerse como "no ocurrió" |
| [`write-file-explicit-mode`](#write-file-explicit-mode) | **BREAKING de contrato**: el parámetro `overwrite` ya no existe |
| [`subagent-inheritance`](#subagent-inheritance) | El sub-agente hereda `llm`/recursos del **caller**, no de su propio YAML |
| [`in-flight-message-injection`](#in-flight-message-injection) | Dos mensajes seguidos → **una** respuesta combinada, no dos turnos |
| [`background-delegation`](#background-delegation) | `delegate` es **async por default** (`wait=false`) |
| [`drop-per-agent-rest`](#drop-per-agent-rest) | Bloques `channels.rest` se ignoran en silencio |
| [`config-show-effective`](#config-show-effective) | Comando nuevo `inaki config show`: config efectiva con origen y secretos redactados |
| [`docs-de-config-autogeneradas`](#docs-de-config-autogeneradas) | `global.example.yaml` pasa a autogenerarse; `inaki gen-docs` regenera los dos artefactos |
| [`docs-de-config-completas`](#docs-de-config-completas) | `config-reference.md` publica los docstrings enteros (antes el 28%): cada bloque con su propósito y cada campo con su descripción completa |
| [`config-limpieza-final`](#config-limpieza-final) | Sin cambios observables: el adapter deja de resolver el home y la fachada de exponer internals |
| [`borde-de-config`](#borde-de-config) | Una config que no carga sale como UNA línea, no como traceback; `inaki config show` pasa a **fallar** (exit 1) en vez de listar como válido lo que aborta el arranque |
| [`secrets-layer-eradication`](#secrets-layer-eradication) | Desaparece la pantalla SECRETS del setup; borrar provider/agente se lleva sus credenciales |
| [`channels-validados-al-cargar`](#channels-validados-al-cargar) | Un canal desconocido o una topología de broadcast inválida se reportan con su path en vez de ignorarse |
| [`motor-de-merge-unico`](#motor-de-merge-unico) | Una clave que cambia de forma entre capas aborta con su path; antes se reemplazaba en silencio |
| [`broadcast-topology-config`](#broadcast-topology-config) | Rol explícito `server` XOR `client`; config vieja falla al cargar |
| [`broadcast-arranque-observable`](#broadcast-arranque-observable) | El fallo de `bind()` y la config de broadcast que no valida ahora salen como `ERROR` en el log |
| [`formato-en-el-borde-del-transporte`](#formato-en-el-borde-del-transporte) | Todo lo que Telegram manda fuera del turno conversacional (scheduler, `bg-N`, intermedios, media) sale **formateado** y troceado, no en markdown crudo |
| [`modulos-scheduler-y-agents`](#modulos-scheduler-y-agents) | Sin cambios de comportamiento: nacen `inaki/scheduler` (tier entero) e `inaki/agents`; `adapters/` desaparece; la tool `scheduler` queda partida por operación con los helpers de create/update compartidos |
| [`modulos-embedding-memory-knowledge-skills`](#modulos-embedding-memory-knowledge-skills) | Sin cambios de comportamiento: nacen `inaki/embedding`, `inaki/memory`, `inaki/knowledge` e `inaki/skills`; el kernel depende de `IKnowledgeRetriever` (Protocol) en vez del orquestador concreto |
| [`modulo-perception`](#modulo-perception) | Sin cambios de comportamiento: fotos, caras, escena, imaging y transcripción pasan a `inaki/perception/`; la transcripción de voz es un use case (`TranscribeAudioUseCase`) y el canal Telegram deja de conocer el provider |
| [`composition-root-y-canales-rest-cli`](#composition-root-y-canales-rest-cli) | Sin cambios de comandos ni de API: `inaki/cli.py` (895 líneas) pasa a `inaki/cli/` (un módulo por comando), el bootstrap y el runner a `inaki/app/`, el admin REST a `inaki/channels/rest/` y el chat interactivo a `inaki/channels/cli/`; desaparece `adapters/inbound/` |
| [`canal-telegram-vertical`](#canal-telegram-vertical) | `POST /admin/send` pierde `broadcast`/`broadcasted` e `inaki send` pierde `--no-broadcast`: la emisión al LAN la decide el borde del canal, así que `channel_send`, tools y resultados `bg-N` hacia un grupo AHORA se replican por broadcast; el módulo config deja de conocer canales (registro) |
| [`egress-unico`](#egress-unico) | Un `channel_send` sale por el bot del agente DUEÑO (antes, por el primer bot registrado) y lo persiste el outbound; sin dueño no persiste. Desaparecen `IOutboundSink`, `TelegramSink`, `SinkFactory`, `ChannelHistoryRecorderAdapter` y los sinks intermedios de Telegram/router |
| [`modulo-config-y-retiro-del-tui`](#modulo-config-y-retiro-del-tui) | Desaparece `inaki setup` (TUI retirado; la config se edita en YAML con `inaki config show --origin` de espejo); `textual` deja de ser dependencia; la config vive en `inaki/config/` con el schema partido por secciones |
| [`observabilidad-un-solo-stack`](#observabilidad-un-solo-stack) | Cada línea de log lleva hora, nivel, logger y los campos `extra` (antes solo el mensaje); `structlog` deja de ser dependencia; nuevos `app.log_format`, `app.debug` y `inaki --debug` con trazas de turno en `<home>/debug/turns/` |
| [`user-timezone-default`](#user-timezone-default) | Un `global.yaml` sin bloque `user:` arranca (timezone autodetectada); antes el container moría con un `ValueError` de `ZoneInfo` |
| [`delegation-limites-per-agente`](#delegation-limites-per-agente) | `delegation.max_iterations_per_sub` y `delegation.timeout_seconds` en `global.yaml` dejan de abortar el arranque de TODOS los agentes; pasan a ser defaults que cada `agents/{id}.yaml` pisa, y valen también para la delegación en background |
| [`rate-limit-por-intervenciones`](#rate-limit-por-intervenciones) | El rate limiter de grupos deja de contar mensajes ENTRANTES por ventana de pared y cuenta **respuestas propias seguidas sin humano**: `rate_limiter` es el máximo de intervenciones consecutivas y `rate_limiter_window` el cooldown que dispara la última, contado desde ella. Un turno `__SKIP__` ya no gasta presupuesto |
| [`broadcast-human-reset`](#broadcast-human-reset) | Un `user_input_voice`/`user_input_photo` recibido por broadcast **resetea** el rate limiter del grupo, igual que un mensaje humano nativo |
| [`memory-tool-unificada`](#memory-tool-unificada) | Las tools `search_memory`/`delete_memory`/`update_memory` desaparecen: la tool `memory` (con `operation`) las reemplaza y suma `create` (captura en vivo); `memories.capture.enabled` (default `true`) pinnea la tool |
| [`anthropic-api-actual`](#anthropic-api-actual) | El provider `anthropic` deja de mandar `temperature` (se ignora el valor de `llm.temperature`); `reasoning_effort` pasa a `output_config.effort` con thinking adaptive, y un valor fuera de `low`/`medium`/`high`/`xhigh`/`max` **aborta el arranque** |
| [`reload-refresca-extensiones`](#reload-refresca-extensiones) | Un `/reload` (Telegram, `POST /admin/reload`, `inaki reload`) re-importa el código de las extensiones: antes seguía corriendo la clase de la tool que se cargó al arrancar el proceso |

## Índice por subsistema

- **Historial y persistencia del turno**: `kernel-limpio`, `outbound-send-single-owner`,
  `persist-tool-calls`, `incremental-persist`, `intermediate-persist`,
  `in-flight-message-injection`, `turn-kill-switch`
- **Retención y alcance del registro**: `tool-output-completo`, `ventana-cuenta-conversacion`,
  `trim-cuenta-conversacion`, `search-history-retention-horizon`
- **Telegram y canales**: `dispositivos-de-otros-operadores`, `tools-declaradas-por-el-cliente`, `carpetas-de-sesiones`, `cola-de-mensajes`, `telegram-arranque-sin-red`, `canales-enabled`, `resultado-de-tools`, `client-message-id`, `device-tools-por-agente`, `user-data-layout`, `canal-gateway`, `biblioteca-de-medios`, `cascada-de-audios`, `transcription-enabled`, `canal-android`, `logs-sin-contenido`, `kernel-para-turnos-sin-historia`, `identidad-de-usuario`, `grupos-persisten-sin-turno`, `model-con-provider`, `slash-de-config`, `operator-user-ids`, `timestamps-solo-en-user`, `rotulo-del-emisor-en-grupos`, `telegram-composicion`, `channels-validados-al-cargar`, `attachment-grammar`,
  `formato-en-el-borde-del-transporte`,
  `groups-vs-broadcast`, `broadcast-human-reset`, `rate-limit-por-intervenciones`,
  `broadcast-topology-config`, `broadcast-arranque-observable`,
  `broadcast-cross-agent-events`,
  `multi-agent-telegram-broadcast`, `telegram-group-auth`,
  `telegram-photo-recognition`, `drop-per-agent-rest`
- **Contexto per-entidad**: `instrucciones-por-conversacion`, `channel-contextid`, `group-context-by-chat-id`
  *(superseded)*, `per-user-context-files` *(superseded)*
- **Memoria**: `busqueda-de-memoria-por-scope`, `identidad-de-usuario`, `digest-por-agente`, `memory-management-tools`, `memory-scoped-by-channel-chat`,
  `agent-state-scoped-by-channel-chat`, `memory-tool-unificada`
- **Scheduler**: `edicion-no-repite-tarea`, `reconcile-task-por-agente`, `ficheros-desde-tareas`, `scope-de-historial-por-canal`, `modulos-scheduler-y-agents`, `scheduler-trigger-type-mutable`, `channel-send-history-persist`
- **Refactor modular 2026-09 (índice)**: `refactor-modular`, `kernel-plano`
- **Instalación y producto**: `diagnostico-cli`, `sessions-cli`, `backup-export`, `backup-selective`, `backup-surfaces`, `backup-web`, `backup-send`, `backup-android`, `service-install-bajo-sudo`, `config-rota-no-reinicia`, `instalacion-como-producto`, `config-web`, `config-web-rediseno`, `agentes-y-providers-web`
- **Fotos**: `photos-scene-por-agente`, `telegram-photo-recognition`, `kernel-limpio`
- **Tools y config**: `alias-de-tools`, `web-search-como-extension`, `migraciones-retiradas`, `data-dir`, `reload-refresca-extensiones`, `runtimes-tipados`, `wiring-por-modulo`, `kernel-y-fachada-de-tools`, `modulos-tools-llm-extensions`, `write-file-explicit-mode`, `tool-config-protocol`,
  `tool-config-own-file`, `secrets-layer-eradication`, `motor-de-merge-unico`,
  `carga-tolerante`, `config-falla-ruidoso`, `config-show-effective`, `docs-de-config-autogeneradas`,
  `docs-de-config-completas`, `config-limpieza-final`, `borde-de-config`, `reload-fallido-reinicia`,
  `logs-sin-contenido-resto`, `knowledge-escritura-del-operador`, `config-set-efimero`, `privilegio-por-operacion`, `privilegio-en-el-executor`, `operator-user-ids`,
  `agent-id-igual-al-fichero`, `agente-como-carpeta`, `knowledge-token-budget-retirado`
- **Providers LLM y embeddings**: `proveedor-saturado`, `bg-delivery-sin-routing` (embeddings `openai`), `llm-un-solo-camino-de-construccion`, `openai-habla-responses`, `anthropic-api-actual`
- **Delegación**: `reanudar-delegacion-cortada`, `workdir-por-delegacion`, `delegar-siempre-en-background`, `secciones-del-turno`, `informe-al-agotar-iteraciones`, `proveedor-saturado`, `delegation-resume`, `bg-delivery-sin-routing`, `bg-scope-del-turno`, `agent-id-igual-al-fichero`, `bg-stuck-task`, `delegation-limites-per-agente`, `subagent-inheritance`, `background-delegation`, `bg-delegation-transcript`

---

### `carga-tolerante`

**2027-01-02.** Cualquier clave de más o valor inválido en un YAML impedía el arranque. El caso que lo
cerró: al retirar `delegation.grant_workdir`, toda instalación que lo tuviera escrito dejaba de
arrancar por un parámetro que ya nadie leía.

`config-falla-ruidoso` había llegado a eso porque antes los errores se tragaban **en silencio**. El
problema era el silencio, no seguir.

**Cambio.**
- `inaki/config/tolerance.py` repara cada capa de disco antes de validarla: quita la clave desconocida
  o el valor inválido, rige la capa anterior o el default, y lo anota en un `ConfigIssues`. El loader
  siguió estricto por dentro; sin `issues=` aborta como antes.
- Los avisos salieron por el log del daemon (ERROR), por stderr en el CLI, en `inaki status` y en la UI
  web. Nunca llevan el valor de un secreto. Las vistas de config dejaron de mostrar lo ignorado como
  si rigiera (`RepairedLayers`).
- Dos campos que se contradicen no señalan a uno: se apaga su bloque (un `broadcast` con `server` y
  `client` a la vez).
- Un agente que no carga quedó fuera (`AgentRegistry.skipped`) sin arrastrar a los demás. Si no carga
  ninguno, no arranca. El backup se niega a exportar mientras haya uno fuera.
- **Siguió parando** lo marcado con `UNSAFE_DEFAULT` en el schema, y sus typos: `app.data_dir` y todo
  `db_filename` (abrirían otra base), `backup.retention_days` y
  `memories.consolidation.keep_last_messages` (borrarían más de lo pedido), `embedding.provider`,
  `model` y `dimension` (mezclarían vectores), `tools.allowed`, `delegation.allowed_targets` y
  `workspace.containment` (ampliarían permisos), y `memories.consolidation.enabled`, su
  `channels_infused` y `scheduler.enabled` (se encenderían cuando alguien quiso apagarlos).
- Editar siguió estricto con lo NUEVO: la UI y `config set` comparan los avisos de antes y después.
- El validador propio de `grant_workdir` se quitó: lo cubre la regla general.

Lo que rechaza el ensamblado (provider inexistente, Telegram encendido sin token, tokens repetidos) no
cambió.

**Invariante.** **NUNCA** ignorar algo de la config sin avisarlo, ni seguir con un default que borra
datos, abre otra base, amplía permisos o enciende lo que se quiso apagar.

### `reanudar-delegacion-cortada`

**2027-01-02.** Una delegación que agotaba su tiempo o sus iteraciones perdía lo hecho: solo se
podía reanudar la que pausaba con una pregunta, y el padre delegaba de nuevo desde cero.

- **Qué se reanuda.** Además de `awaiting_input`, los fallos `timeout` y `max_iterations`
  (`DelegationFailure.resumable`), sobre la misma fila, transcript y workdir. `exception`,
  `interrupted` y los fallos anteriores a esta versión quedaron fuera: su transcript pudo
  guardarse recortado.
- **Cierre del tramo.** Al cortarse, la cola agrega un resultado a cada tool call sin respuesta: la
  que estaba en vuelo dice "resultado desconocido, pudo tener efectos"; las siguientes, "no
  ejecutada". Después hace el `full_snapshot`. Si algo falla, no se ofrece reanudar.
- **Presupuesto.** Cada tramo recibe `max_iterations` entero (antes, lo que quedaba). El total lo
  acota el tope: 7 reanudaciones por task (`RESUME_LIMIT`) y corte tras 2 seguidas que fallan sin
  una sola respuesta del modelo (`STALL_LIMIT`). Los rechazos son `resume_limit_reached` y
  `no_progress`; `no_iterations_left` se retiró.
- **`force_resume`.** Pasa los dos cortes, y no depende de la buena conducta del agente: el executor
  la rechaza fuera de un turno de operador (`ITool.is_privileged`), así que un `[bg-N]`, el
  scheduler o un grupo no pueden; y el tool loop acepta una por mensaje escrito por el operador
  (`ITool.spends_user_message`). Un usuario que no es operador tampoco puede.
  `/admin/tool/invoke` también la rechaza: la admin key no prueba que la persona lo haya pedido.
- **Base de datos.** `bg_tasks` ganó `resume_count`, `forced_resumes` y `stalled_resumes` con
  `ALTER TABLE` al abrirse, sin perder filas. No requirió acción del operador.

El padre suele reanudar dentro del turno que procesa el `[bg-N] failed`. Por eso el tramo viejo, al
volver de su entrega, no toca la fila si ya es de otro (`_superseded`).

### `workdir-por-delegacion`

*2027-01-02.* El directorio de trabajo de una delegación era opcional (`delegation.grant_workdir`,
apagado por defecto) y solo un consejo en el prompt: el sub-agente usaba las tools del que delega, así
que podía leer y modificar su workspace entero sin que nadie lo hubiera decidido.

**Cambio.**
- Toda delegación pasó a tener su directorio `<workspace del que delega>/dwss/<8 caracteres>`, sin
  configuración. `input_files` pasó a funcionar siempre. Si el directorio no se puede crear, la
  delegación falla (`workdir_unavailable`) y no se encola; antes corría sin él.
- `read_file`, `write_file`, `patch_file` y `edit_file` del sub-agente quedaron encerradas ahí, en
  `strict` aunque el que delega tenga `containment: warn` u `off`. Los paths relativos salen de ese
  directorio, ya no del workspace del que delega.
- `delegate` ganó `grant_parent_workspace` (apagado por defecto): el agente le presta su workspace a esa
  tarea. El techo es lo que alcanza él mismo, con su misma `containment`. Se guarda con la tarea; al
  reanudar se conserva o se concede, nunca se quita. `background_tasks(action=inspect)` lo muestra.
- `tools.allowed` y la exclusión de `delegate` y `background_tasks` pasaron a valer también al ejecutar
  (`can_run` de `run_tool_loop`). Antes solo recortaban lo que el sub-agente veía: si nombraba una tool
  oculta, corría, y con `delegate` le habría prestado el workspace a otro.
- `background_tasks.db` ganó la columna `grant_parent_workspace` con un `ALTER TABLE` al abrirla; las
  tareas que ya estaban se conservan.
- `delegation.grant_workdir` se retiró del schema. Si sigue escrito, se ignora con un WARNING.

**Observable.** Una delegación que editaba ficheros del workspace del que delega sin decirlo ahora recibe
un error que le explica qué pedir. Las tareas que estaban en pausa sin directorio propio se reanudan con
el alcance que tenían; las que tenían directorio quedan encerradas en él, y el permiso se les puede dar al
reanudarlas.

Un sub-agente con `tools.allowed` que usaba tools fuera de su lista ahora recibe un rechazo.

**No es un sandbox completo.** `shell_exec` y las demás extensiones no están encerradas: para ellas el
directorio sigue siendo solo una instrucción del prompt. Las tools que envían o guardan ficheros
(`send_file`, `send_artifact`, las de Telegram y las de dispositivos) siguen resolviendo contra el
workspace del que delega, así que el sub-agente les tiene que dar paths absolutos.

**Acción del operador.** Ninguna obligatoria: se puede borrar la línea `grant_workdir` del YAML. Un
`grant_workdir: true` viejo NO equivale a `grant_parent_workspace=true`.

**Invariante.** NUNCA darle al hijo de una delegación las tools de ficheros del padre sin pasar por
`build_child_file_tools`, ni decidir su alcance dentro de una tool o por `ContextVar`: se fija al
construirlo y nunca supera el del padre. NUNCA restringir una tool solo ocultando su schema: el modelo
la puede nombrar igual.

### `delegar-siempre-en-background`

*2027-01-02.* Con `delegate(wait=true)` el agente dejaba de leer los mensajes de esa conversación
hasta que el sub-agente terminaba: el tool loop solo los incorpora entre llamadas al LLM o con el
batch de tools completo. El default era `false`, pero la descripción del parámetro pedía `true` cuando
el resultado hacía falta "para la próxima decisión", y eso el modelo lo justificaba casi siempre.
Además, al vencer el timeout o con un `/stop` se perdía lo que el hijo había hecho.

**Cambio.**
- `delegate` perdió `wait` y el camino síncrono entero. Siempre encola y devuelve el `bg-N`.
- Una llamada que todavía trae `wait=true` (el modelo imita su historial) se encola igual y el
  resultado lo aclara.
- El prompt pasó a explicar cómo corre una delegación: avisar al usuario, cerrar el turno y seguir
  cuando llega el `[bg-N]`.
- El default de `delegation.timeout_seconds` pasó de 60 a 300. Un valor escrito en el YAML se respeta.

**Observable.** `delegate` dejó de ser interrumpible con `/stop` (solo encola); una delegación en curso
se corta con `background_tasks(action=cancel)`. Una tarea programada sin `output_channel` que delega
termina al encolar: el resultado del hijo no queda en el registro de esa corrida, y su fallo no la
hace reintentar.

**Acción del operador.** Ninguna.

**Invariante.** NUNCA un modo de `delegate` que espere al hijo dentro del turno.

### `dispositivos-de-otros-operadores`

*2027-01-01.* Un operador que solo tenía la app de un ordenador no podía pedir la posición de un
teléfono que otro operador compartía: el agente solo veía una tool ajena si un dispositivo propio había
declarado una con ese nombre. Y un ordenador no se podía compartir.

**Cambio.**
- `GET /v1/devices?agent_id=` ganó `shared_devices`: lo que otros operadores comparten con ese agente,
  con su dueño. Esos ids pasaron a poder elegirse en un chat (`/v1/sessions/{id}/devices`).
- El agente pasó a ver las tools de los elegidos con el nombre del dueño (`Pixel (Ana)`), con `device`
  obligatorio.
- `run_on_user_computer` pasó a ser `shareable`, y la app de escritorio ganó «Compartir con operadores».

**Acción del operador.** Ninguna en el servidor. Para usarlo, actualizar las apps, compartir en el
dispositivo y elegirlo en el chat. En el ordenador, «sin preguntar» vale también para lo que pidan los
demás operadores.

**Invariante.** NUNCA el dispositivo de otro como destino por defecto: "¿dónde estoy?" se contestaría con
la posición de otra persona. Y la descripción que escribió el dispositivo de otro NUNCA entra en un turno
si quien habla no lo eligió en ese chat, o si alguno de los dos no es operador.

### `tools-declaradas-por-el-cliente`

*2027-01-01.* El gateway llevaba escritas las tools de los dispositivos: nombre, descripción,
parámetros y esperas. La app solo decía cuáles otorgaba. Una tool nueva, o un cliente nuevo, obligaba
a cambiar y publicar el servidor. Además, con dos dispositivos del usuario que otorgaban la misma tool,
la llamada iba siempre al último conectado.

**Cambio.**
- Cada dispositivo pasó a declarar las suyas con `PUT /v1/device/toolset`, junto con lo que otorga a
  cada agente. Lo declarado se guardó en `gateway.db`. `PUT /v1/device/agent-tools` contestó
  `410 anuncio_retirado` y borró lo otorgado, como ya hacía `PUT /v1/device/tools`.
- Un chat de la app usó las tools del dispositivo que escribe más las de los elegidos en ese chat
  (`/v1/sessions/{id}/devices`), en vez de las de todos los conectados. Los demás canales siguieron
  usando todos.
- Con la misma tool en varios dispositivos, el agente ganó un argumento `device`.
- El kernel ganó `ITurnToolSource`: tools que existen en un solo turno. Las de dispositivo dejaron de
  registrarse como fijas.
- Un operador pasó a necesitar un dispositivo propio que declare la tool para usarla con `owner`.

**Acción del operador.** Actualizar el servidor y las apps juntos. En el chat del ordenador, elegir el
móvil una vez por chat para que el agente pueda usarlo.

**Invariante.** La descripción de una tool de dispositivo es texto de un cliente dentro de las
instrucciones del modelo. Por eso NUNCA se le muestra a un usuario la que escribió el dispositivo de
otro, y NUNCA pisa el nombre ni el alias de una tool del servidor. Y elegir un dispositivo en un chat
NUNCA otorga nada: solo el propio dispositivo otorga.

*Cambió después:* un operador puede elegir el dispositivo que otro operador comparte, y entonces ve su
descripción → `dispositivos-de-otros-operadores`.

### `carpetas-de-sesiones`

*2027-01-01.* Las carpetas de la lista de sesiones vivían solo en cada app: un usuario con varios
dispositivos tenía que ordenar la lista en cada uno.

**Cambio.** El canal gateway pasó a guardarlas (`/v1/folders`, `PUT /v1/sessions/{id}/folder`) y a
avisar con `folders.changed`. Las dos tablas nuevas se crearon solas al arrancar. Las carpetas que
cada app tenía antes no se subieron: se empezó de cero.

**Acción del operador.** Ninguna en el servidor. Cada app las sincroniza cuando se actualiza; una
app anterior ignora el aviso y sigue con las suyas.

**Invariante.** El nombre es único por usuario: la app une por nombre las carpetas de varios
servidores, y dos con el mismo nombre serían una sola en la pantalla. Y `folders.changed` NUNCA lleva
la carpeta: si la llevara, dos avisos cruzados dejarían a un dispositivo con el estado viejo.

### `alias-de-tools`

*2026-12-31.* Un agente llamaba a menudo a `shell_command`, que no existía, en vez de a `shell_exec`.
Cada error gastaba una iteración del turno, y al segundo el circuit breaker le decía que no
insistiera. La llamada fallida quedaba además en el historial con el nombre inventado.

**Cambio.** Una tool declaró en `ITool.aliases` los nombres que los modelos se inventan para ella, y
el tool loop los cambió por el real antes de persistir la llamada. `shell_exec` declaró los suyos.

**Invariante.** NUNCA resolver un alias hacia una tool que el turno no tiene a su alcance (visible o
por page-in): un subagente con `tools.allowed` recortado conseguiría la shell con solo inventarse
`bash`. Y NUNCA resolverlo después de autorizar: el privilegio se pregunta por el nombre real.

### `knowledge-escritura-del-operador`

*2026-12-29.* La tool `knowledge_admin` no declaraba privilegio: cualquier usuario del agente podía
pedirle que indexara un fichero, y `ingest` aceptaba toda ruta legible por el proceso, sin pasar por
`workspace.containment`. Lo indexado quedaba a la vista de todos los agentes por `knowledge_search`.
También podía borrar documentos, incluido el fichero físico.

**Cambio.** `ingest`, `reindex` y `delete` pasaron a exigir al operador; `list`, `stats` y `sources`
quedaron libres. `ingest` siguió sin contención: el operador puede indexar ficheros de fuera del
workspace.

**Acción del operador.** Una tarea programada que indexara por medio del agente se reemplaza por
`inaki knowledge ingest <id> <ruta>` o `inaki knowledge index <id>`.

**Invariante.** La de `privilegio-por-operacion`: se protege la operación que escribe, no la tool
entera.

### `logs-sin-contenido-resto`

*2026-12-29.* `logs-sin-contenido` había limpiado el tool loop y los providers LLM, pero otros puntos
seguían escribiendo contenido a INFO o más: los primeros 200 caracteres de cada transcripción de voz
y de cada mensaje de broadcast, las líneas de broadcast mal formadas, la consulta de una
`knowledge_search` fallida, el payload inválido de una tarea, las respuestas del modelo que no se
pudieron parsear, la línea entera de un `@include` sucio, y el texto de los errores de consolidación,
de reconciliación, de transcripción y de descripción de fotos.

**Cambio.** Ese texto pasó a DEBUG. Arriba quedaron el evento, los tamaños y la clase del error.
`ConsolidationError` dejó de citar la respuesta del modelo y el recuerdo: `/new`, el borrado de
sesiones y REST la logueaban con su traceback.

**Límite conocido.** El error HTTP de un provider LLM conservó los primeros 500 caracteres de su
respuesta y siguió saliendo en los logs: explica cuotas y rechazos. Un provider que repita la
entrada en su mensaje de error la dejaría ahí.

**Acción del operador.** Ninguna. Los logs ya escritos en `journalctl` no se modificaron.

**Invariante.** La de `logs-sin-contenido`. La cubre `tests/app/test_info_logs_without_content.py`.

### `secciones-del-turno`

*2026-12-29.* El ensamblador fijaba en `RunAgentUseCase` la sección que describe a los sub-agentes,
y Telegram usaba el mismo setter (`set_extra_system_sections`) para el contexto de cada turno: lo
reemplazaba antes de `execute()` y lo vaciaba al terminar. El use case era uno por agente, así que el
primer turno de Telegram dejaba sin esa sección a todos los canales hasta el siguiente reinicio o
reload. La tool `delegate` seguía listando los ids, pero el modelo no veía qué hacía cada uno. Por la misma
vía, el contexto de broadcast de un grupo podía entrar en el prompt de otro turno simultáneo.

**Cambio.** Las secciones de un turno pasaron a entrar por `execute(extra_sections=...)`, detrás de
las fijas del agente. El setter quedó solo para el ensamblador.

**Invariante.** La de `kernel-limpio`: un canal no deja estado en el use case «para el próximo
turno»; lo que un turno necesita entra por `execute()`.

### `edicion-no-repite-tarea`

*2026-12-29.* Editar una tarea única ya completada la volvía a ejecutar: un recordatorio se mandaba
dos veces por corregirle el texto. `ScheduleTaskUseCase.update_task` re-armaba la tarea según los
campos que llegaban, no según los que cambiaban, e `inaki scheduler edit` los mandaba todos. La
fecha, ya pasada, la disparaba en el acto.

**Cambio.** `update_task` dejó de re-armar una única completada sin una fecha distinta (comparada
como instante, no como texto) o el paso a recurrente. `scheduler edit` pasó a mandar solo lo que
cambió, con lo que renombrar una tarea fallida o perdida tampoco la re-armó. Sin cambios de schema.

### `cli-ayuda-veraz`

*2026-12-29.* Una revisión de la ayuda del CLI contra el código encontró promesas falsas.
`chat --agent list` abría un chat con un agente llamado «list» (el listado se había perdido al
separar el CLI por comandos) y `consolidate --agent` decía ignorar `memory.enabled`, una clave que
ya no existía y que, con su nombre nuevo, sí se respetaba. Lo más serio: nueve comandos ignoraban
`--remote` en silencio, así que `inaki --remote <pi> scheduler rm 105` borraba la tarea local.

**Cambio.** Cada grupo local rechazó `--remote` con `reject_remote` en su callback, como ya hacían
`sessions`, `memory` e `history`. `--agent list` pasó a listar los agentes del daemon y
`scheduler list --json` sin tareas, a imprimir `[]`. `scheduler` y `knowledge` se tradujeron.
**Acción del operador**: con `INAKI_REMOTE` exportada, quitarla para usar los comandos locales.

### `sessions-create`

*2026-12-29.* Una sesión del gateway solo se podía crear desde la app. Se agregó
`inaki sessions create`, que reutilizó `SessionService.create` sobre `gateway.db`, sin daemon, y
exigió lo mismo que `POST /v1/sessions` (agente en el gateway y permitido al usuario).

Se descartaron dos ampliaciones por ser un comando de uso ocasional. Pasar `gateway.db` a WAL no
hacía falta: eran escrituras cortas y SQLite ya esperaba 5 s ante un lock. Avisar en caliente a una
app conectada habría pedido un endpoint admin o un sondeo del daemon: la sesión aparecía cuando la
app volvía a consultar la lista. Sin cambios de schema ni acción del operador.

### `instrucciones-por-conversacion`

*2026-12-28.* Las instrucciones propias de una conversación existían solo en las sesiones del
gateway: vivían en `gateway.db` y el canal se las aportaba al kernel por un puerto que ningún otro
canal implementaba. Un chat de Telegram no podía tenerlas, y el CLI no podía cambiarlas.

Se consideró unificar las sesiones de todos los canales en un fichero y se descartó: la
conversación ya era común (`history.db`, por agente, canal y chat), y lo demás de `gateway.db`
(títulos, Bandeja, no leídos, eventos) era de la app.

**Cambio.** La tabla `conversation_instructions` de `history.db` pasó a guardarlas para cualquier
canal. El kernel las lee directo del historial y desaparecieron `IConversationInstructions` y
`register_channel_instructions`. El prompt dice que mandan sobre la memoria caliente, que siguió
siendo del agente. Se agregó `inaki sessions instructions`.

**Migración.** El arranque del canal gateway pasó las filas de `instrucciones_sesion` a
`history.db`: copia sin pisar lo que hubiera y después borra, así que un corte entre medias repite
la copia. Leer o editar una sesión pasa la suya aunque el canal no haya arrancado. Volver a una
versión anterior deja de ver las ya migradas.

**Invariante**: son configuración de la conversación, no historial: `clear` **NUNCA** las borra; el
borrado de la sesión, sí. Y **NUNCA** una tool para editarlas: lo que el agente anota por su
cuenta va en `hot.md`.

### `informe-al-agotar-iteraciones`

*2026-12-28.* Una delegación síncrona gastó sus 128 iteraciones y el padre recibió 168
caracteres de error. Relanzó la tarea entera. Había tres defectos:

1. El sub-agente no sabía que se le acababa el presupuesto.
2. Al agotarlo, el tool loop solo pedía una respuesta final si la última vuelta no traía texto,
   y un "voy a buscar X" contaba como respuesta.
3. `delegate` síncrono descartaba incluso ese texto.

**Cambio.** `run_tool_loop(close_at_limit=True)`, que activan las delegaciones síncronas y en
segundo plano:

- con un 10% de iteraciones restantes (mínimo 2) agrega un aviso para que cierre;
- al agotarlas pide SIEMPRE, sin tools, un informe con lo que haya y lo que falta. Viaja en
  `ToolLoopMaxIterationsError.closing_report`.

El padre lo recibe como `failed` / `max_iterations_exceeded` (en segundo plano,
`failed (max_iterations)`), con `INCOMPLETE` en el resumen y el informe entero, aunque el hijo
haya declarado `success`. El aviso y el pedido no se graban en el transcript. Los turnos
normales y las consolidaciones de memoria no cambiaron, y el corte por `timeout_seconds` siguió
sin pedir informe.

**Observable.** Una llamada más al LLM por delegación agotada.

**Invariante.** NUNCA tomar el texto de la última iteración como resultado: es la narración de
lo que iba a hacer. Y NUNCA presentar como `success` lo que entregó un hijo cortado por el límite.

### `proveedor-saturado`

*2026-12-28.* Tres sub-agentes en paralelo agotaron el límite de tokens por minuto del
proveedor. Los tres murieron con entre 100 y 123 iteraciones hechas por un 429 que pedía
esperar 18-22 s, y la entrega de sus resultados falló por lo mismo. Había tres defectos:

1. Ningún provider reintentaba, y `LLMError` no llevaba ni el código HTTP ni la espera pedida.
2. El turno guarda el mensaje ANTES de llamar al LLM, así que cada intento de entrega dejó
   otra copia del `[bg-N]`: nueve filas para tres tareas.
3. El aviso a la persona dependía del mismo LLM que estaba saturado. No le llegó nada, y la
   fila quedó con `notified=1`, así que tampoco se habría avisado tras un reinicio.

**Cambio.**

- `inaki/llm/http_client.py::post_json` pasó a ser el único camino de red de `complete()` en
  todos los providers. Reintenta 429, 503 y 529: hasta 5 veces y 120 s de espera acumulada,
  con lo que pide `Retry-After` o el texto del error ("try again in 18s") y, sin indicación,
  2, 4, 8, 16 y 32 s, más un desfase al azar. Si el servidor pide más que ese tope, o la cuenta no
  tiene saldo (`insufficient_quota`), falla en el acto. Timeouts y cortes de red no se
  reintentan. `stream()` tampoco: ningún turno lo usa.
- `LLMError` sumó `status_code` y `retry_after`.
- `execute(discard_input_on_failure=True)` (y `ILLMDispatcher.dispatch`) quita del historial el
  mensaje de un turno que falló. La cola lo pide en los intentos que va a repetir; tras el
  último el `[bg-N]` se queda, y el padre lo ve en su próximo turno.
- Una entrega fallida manda al canal original un texto fijo, sin LLM y sin el error crudo, y lo
  guarda en el historial. `notified` pasa a 1 recién cuando ese aviso salió: si también falla,
  el próximo arranque avisa. Una pregunta (`awaiting_input`) sin entregar avisa igual, y se
  re-despacha al arrancar como antes.

**Observable.** Un turno con el proveedor saturado puede tardar hasta 2 minutos más por llamada
antes de fallar, y `/stop` no corta esa espera. En una delegación cuenta contra su
`timeout_seconds`. El log deja un WARNING por reintento, sin el cuerpo de la respuesta.

**Invariantes.** NUNCA un provider LLM con su propio POST en `complete()`: pasa por
`post_json`. NUNCA repetir un turno sin quitar antes el mensaje que dejó el intento fallido.
NUNCA hacer depender del LLM el aviso de que el LLM falló.

### `cola-de-mensajes`

*2026-12-28.* Un mensaje enviado mientras el agente trabajaba no decía si el agente ya lo había
leído: la app lo mostraba como "en cola" para siempre, y no se podía corregir. Además, uno que
llegaba entre el último drenaje y `mark_idle` quedaba sin respuesta hasta que la persona
volviera a escribir.

**Cambio.** `history` sumó la columna nullable `delivery` (`encolado`, `depositado`, NULL =
leído). El drenaje lee y marca en una sola transacción, y encuentra lo encolado aunque su fila
sea anterior al cursor. El sink ganó `messages_taken`: el kernel avisa qué mensajes en espera
acaba de leer, y el gateway lo publica como `messages.taken`. `POST .../messages/withdraw`
retira lo que sigue encolado, para que la app lo edite y lo vuelva a enviar. Al terminar un
turno, si quedó algo encolado corre otro (`execute(take_queued=True)`).

El análisis de una foto que espera en la cola pasó a completar su misma fila; solo si el agente
ya la leyó va como fila nueva (`format_analysis_delta`).

**Migración.** Automática: la columna se agrega la primera vez que se abre `history.db`. Las
filas anteriores quedaron en NULL, o sea leídas. Telegram no la usa y no cambió. Una versión
anterior sigue abriendo la base ya migrada.

**Observable.** Un mensaje enviado justo al final de un turno recibe su propia respuesta, y
también los que esperaban cuando el turno falló o se canceló.

**Invariante.** NUNCA leer un mensaje `encolado` sin marcarlo en la misma transacción: leer y
retirar compiten por la fila y gana uno solo. Y NUNCA pausar la cola desde el servidor: un
teléfono apagado no puede trabar a un agente.

### `diagnostico-cli`

Mirar una instancia obligaba a recordar `journalctl` y a volcar la config entera para leer un
valor. Se agregaron `inaki logs` (envuelve journalctl, sin paginador) e `inaki config get`
(un valor de la config efectiva, con la misma validación y los mismos secretos redactados que
`config show`).

`inaki status` reunió el estado del servicio, del daemon, de los canales y de la máquina. Se
usa cuando algo anda mal, así que ninguna sección tapa a las demás: una config rota se informa
y no lo aborta, a diferencia del resto del CLI.

Que un canal hubiera arrancado bien no probaba que siguiera conectado, y desde fuera del
proceso no había cómo saberlo. `IChannel` ganó `status()` (optativo: por defecto el canal "no
informa") y el daemon, `GET /admin/status`, que recorre los canales sin conocer ninguno.

`inaki history` (`search`, `last`, `export`) estrenó un lector propio, con la base abierta en
`mode=ro`: `SQLiteHistoryStore` pasa por `_ensure_schema` en cada lectura, que escribe. Como
cada agente puede tener su fichero, une por fecha y no por id.

`inaki memory` (`list`, `search`, `show`, `delete`) consulta agente por agente y une después,
con el filtro dentro de cada búsqueda. `delete` regenera el digest del agente dueño: sin eso el
recuerdo borrado seguía en el prompt. Para poder avisar si falla, `DigestWriter.write` pasó a
devolver si lo consiguió.

Sin cambios de schema ni acción del operador. `inaki status` contra un daemon todavía no
reiniciado muestra los canales según la config.

**Invariante**: el estado de un canal lo cuenta el canal (`IChannel.status`); `inaki status` y
`/admin/status` **NUNCA** preguntan por uno en particular. Y el detalle **NUNCA** lleva
`str(exc)`: puede traer el token.

### `sessions-cli`

Las sesiones del gateway solo se podían listar, buscar y marcar desde la app. Se agregó
`inaki sessions`, que trabaja directo sobre `gateway.db` y el `history.db` de cada agente.
`mark` no llamó a `PUT /v1/sessions/{id}/unread` porque `/v1` exige el token de un dispositivo
emparejado: reutilizó `SessionService.set_unread` con un `EventHub` sin suscriptores, que
persiste `unread.changed` sin repartirlo. Una app conectada no refresca el contador al
instante. Sin cambios de schema ni acción del operador.

### `telegram-arranque-sin-red`

**El caso (2026-12-27).** Tras un corte de luz, la Pi terminaba de arrancar antes de que el
router tuviera internet. `TelegramChannel.start()` llamaba a la API de Telegram una sola
vez, sin DNS fallaba con `NetworkError`, y el runner lo logueaba y seguía. El bot quedaba
mudo hasta reiniciar el servicio: el proceso estaba vivo, así que systemd no hacía nada.
`After=network-online.target` no alcanzaba, porque solo garantiza la red local.

**Cambio.** Un fallo de red al conectar dejó de ser definitivo: `start()` vuelve, el resto
del daemon arranca, y una tarea de fondo reintenta sin tope de intentos, con esperas de 5 s
que se duplican hasta 60 s. El log muestra `telegram_bot` con `status=error` al fallar y con
`status=ok` al conectar. Un token inválido siguió fallando en el acto, sin reintentos.

De paso, un arranque fallido pasó a liberar el puerto del broadcast: el runner no detiene un
canal que no arrancó, y el reload siguiente encontraba el puerto ocupado.

**Invariante**: un fallo de red al arrancar un canal **NUNCA** es definitivo. Se reintenta en
el canal, no con una espera de la unidad systemd, que dejaría parado todo el arnés.

---

### `canales-enabled`

**El caso (2026-12-27).** Configurar un canal y activarlo eran lo mismo, y cada canal lo
resolvía a su manera: Telegram arrancaba si había `token`, y el gateway con que existiera
`channels.gateway`, aunque estuviera vacío. Un default como `add_llm_timestamp` escrito en
el `channels.gateway` de `global.yaml` ofrecía TODOS los agentes en la app, y un Telegram
sin token se salteaba con una línea INFO.

**Cambio.** Nació `enabled` (default `false`) en `channels.telegram` y `channels.gateway`,
heredado del global campo a campo. Un canal pasó a estar activo solo con `enabled: true`
tras el merge, y ese criterio quedó en un solo lugar: `AgentConfig.is_channel_active`.

- Telegram encendido sin token aborta la carga nombrando los agentes. Solo se exige a los
  agentes principales: un sub-agente hereda el bloque pero no levanta canales.
- El listener del gateway se abre si al menos un agente lo tiene activo. `listeners.gateway`
  no tiene interruptor propio: dos interruptores traerían de vuelta la ambigüedad.
- Un canal configurado y apagado deja un `startup.resource` con `status=skip` por agente.
- `channels.cli` no cambió: dice quién habla por la consola, no arranca nada.
- `inaki init` y el primer arranque por navegador escriben `enabled: true`.

**Acción del operador** (no hubo migración automática): parar el daemon, actualizar, agregar
`enabled: true` a cada canal en uso y arrancar. Antes de actualizar no sirve: la versión
anterior rechaza la clave desconocida.

**Invariante**: que exista un bloque de config **NUNCA** enciende un canal. Quien necesite
saber si está activo pregunta a `is_channel_active`, no mira `channels` ni el token.

---

### `config-web-rediseno`

**Contexto (2026-12-22).** La página de `inaki config web` mostraba todos los campos en
una lista. Además tenía cuatro fallos: filtrar repintaba desde el valor guardado y tapaba
una edición pendiente; cambiar de capa descartaba los cambios sin avisar; en un agente
ofrecía ajustes del tier global que el loader rechazaba al guardar; y el botón de recargar
el daemon llamaba a `/reload`, una ruta que no existía (la real era `/admin/reload`).

**Cambio.** La página se reescribió: resumen por capa, detalle del ajuste con la cadena
de origen y una revisión de todos los cambios antes de guardar. `GET
/admin/config/effective` sumó `solo_global` por campo, derivado del schema con la misma
regla con la que el loader rechaza esas claves (`is_global_only_path`). Guardar varias
capas siguió siendo un `PUT` por capa, sin transacción común: se escribía global primero
y se paraba en el primer fallo, conservando lo pendiente. Los prompts
sumaron un editor Markdown en un modal, con un buscador de variables servido por la ruta
nueva `GET /admin/config/prompt-variables`. No cambió ningún endpoint existente ni hizo
falta acción del operador.

**Invariante.** Qué se puede pisar por agente lo dice el schema: **NUNCA** una lista de
secciones globales en el JS. Las variables del prompt salen de
`PROMPT_VARIABLES`, de donde también sale la regex que las reconoce: **NUNCA** una segunda
lista en la UI. Un test compara las rutas que llama la página con las que
sirve el admin server.

### `token-sin-rastro`

*2026-12-22.* La tool `users` mandaba el token de registro con `record_history=False`, pero el
gateway lo anunciaba con `message.created`, que es durable: el token quedaba en claro en la
tabla `eventos` de `gateway.db` hasta que vencía la retención (72 h por defecto). Además, sin
fila en `history.db`, la app lo perdía al releer la sesión: el mensaje se veía unos segundos y
desaparecía.

**Cambio**: `IChannelSender.send_message` e `IChannelOutbound.send` aceptan `secret`. En el
gateway el texto sale como `secret.notice`, transitorio, y la app lo muestra en un aviso hasta
que la persona lo cierra. Sin dispositivo conectado o con la sesión borrada la entrega falla, y
la tool invalida el token. El router no desvía un secreto a su fallback. Telegram no cambia.

- El cambio no borró los eventos ya guardados: quedaron hasta cumplir la retención.
- Un outbound de terceros solo recibe `secret` cuando vale `True`.

---

### `resultado-de-tools`

*2026-12-27.* El historial guardaba lo que respondió cada tool, pero no si falló. La app lo sabía
en vivo (`tool.finished`), y al releer la conversación lo adivinaba por el texto: un `shell_exec`
fallido, cuya salida es la del propio comando, se veía como correcto.

**Cambio.** `Message` sumó `tool_ok` (`ToolResult.success`), que se guardó en la columna nullable
`history.tool_ok` y salió hacia la app en los mensajes `tool`. Las llamadas que no llegaron a
correr (`/stop`, circuit breaker, rechazos) quedaron en `false`. El LLM no lo recibe.

**Migración.** Automática: la columna se agrega la primera vez que se abre `history.db`. Las filas
anteriores quedaron en NULL (no se sabe) y salen sin el campo. Una versión anterior sigue
abriendo la base ya migrada.

---

### `stop-interrumpe-tools`

*2026-12-22.* El `/stop` solo se miraba ENTRE tools: con un `shell_exec` o un subagente en
marcha, el usuario esperaba minutos a que terminaran.

**Cambio**: la tool declara que aguanta un corte (`ITool.interruptible`, o
`can_interrupt(kwargs)` si depende de la llamada) y `run_tool_loop` la espera a la vez que
`IScopeRegistry.wait_cancel(scope)`. Si gana el `/stop`, la tool recibe `CancelledError`,
tiene 5 s para limpiar, y su resultado dice que pudo ejecutarse en parte. El resto del cierre
no cambia: resultados sintéticos para lo que quedaba del batch y resumen final del LLM.

- Interrumpibles: `delegate` con `wait=true` (corta al hijo y a la tool del hijo) y, en
  `inaki-ext`, `shell_exec`, `web_search` e `ideogram` (`generate`/`edit`).
- El default es `False`: una escritura corta termina sola y no queda a medias.
- No se cortan las llamadas al LLM ni las delegaciones en background (`bg-N`).

**Invariantes**: **NUNCA** declarar `interruptible` una tool que deja un proceso vivo al
recibir `CancelledError`: tiene que matarlo. **NUNCA** contarle al LLM que una tool cortada
"no se ejecutó".

### `client-message-id`

*2026-12-21.* La app no podía seguir un mensaje suyo de punta a punta. El gateway anunciaba un
mensaje de texto (`message.created`) con `id: null`, porque lo guardaba el kernel más tarde
(después del routing y del pre-fetch de knowledge): quien salía de la conversación y volvía en
ese intervalo no lo encontraba ni en el historial. Y ante un corte de red al enviar, la app no
sabía si reenviar: un reenvío era otro mensaje y otro turno.

**Cambio.** `POST /v1/sessions/{id}/messages` aceptó `client_message_id`, un id opcional que
pone la app. Se guardó en la columna nullable `history.client_message_id`, con un índice único
parcial por `(agent_id, channel, chat_id, client_message_id)`, y volvió en la respuesta, en
`message.created` y en el historial. Un segundo envío con el mismo id pasó a responder
`estado: "duplicado"` sin tocar nada. Los mensajes de texto pasaron a guardarse antes de
anunciarse, como ya hacían los álbumes. Para eso `RunAgentUseCase.execute` sumó `user_row_id`,
la fila del mensaje que dispara el turno, ya guardada: el historial del turno llega hasta ella y
el drain recoge lo posterior. Así la respuesta de un comando que se cuele en medio no lo deja
sin contestar; con una foto pasaba si el comando llegaba durante el análisis (`turn.finished`
sin respuesta). `GET /v1/me` sumó `capacidades`.

**Migración.** Automática: la columna y el índice se agregan la primera vez que se abre
`history.db`. Las filas anteriores quedaron en NULL. Una versión anterior sigue abriendo la
base ya migrada.

**Observable.** Sin el campo nuevo, la respuesta del `POST` es la misma. Si `history.db` no se
puede escribir, el `POST` de un texto falla; antes respondía 202 y después llegaba
`turn.failed`.

**Invariante.** NUNCA anunciar un mensaje del usuario antes de guardarlo. Y un reenvío se
reconoce ANTES de cualquier efecto (rebobinar, guardar ficheros, transcribir).

---

### `reconcile-task-por-agente`

*2026-12-20.* Las tareas builtin `reconcile_memory_<agente>` recibían su id por la
POSICIÓN del agente en la lista de agentes con `memories.reconciliation.enabled`
(`10 + índice`), y `reconcile_builtins` solo recibía los agentes habilitados. Eso tenía
dos fallos. Al deshabilitar la reconciliación de un agente, su fila quedaba en
`scheduler.db` y seguía disparando en cada cron contra un use case que ya no existía:
fallo, backoff y log, para siempre. Y al cambiar el conjunto de agentes habilitados los
índices se corrían: el reconciliador encontraba una fila en el id que le tocaba al agente,
le actualizaba el schedule y la daba por buena, aunque el payload de esa fila apuntara a
OTRO agente. Un agente recién habilitado que quedaba primero en el orden no recibía tarea
propia, y el último recibía una segunda.

**Cambio.** El id pertenece al agente. `reconcile_builtins` lee las filas builtin de
reconciliación (ids por debajo de 100), las empareja con su agente por el `agent_id` del
payload, borra las que sobran (agente deshabilitado o inexistente, o una fila duplicada)
y reparte el primer id libre desde 10 a los agentes que no tenían fila. Sin migración: el
primer arranque con el cambio dejó las instalaciones existentes coherentes. Los logs de
ejecución de una tarea borrada se conservaron.

**Invariante.** NUNCA derivar el id de una fila persistida de la posición de su dueño en
una lista de config: la lista cambia y la fila no. Y lo que la config deja de declarar se
retira de la base, no se abandona.

---

### `primer-arranque-web`

*2026-12-20.* El primer arranque era cosa de terminal: `inaki init` hacía preguntas en
jerga de configuración (provider, base URL, slug), el operador se daba de alta aparte y
emparejar la app exigía escribir a mano la dirección del servidor. `inaki daemon` sin
agentes imprimía "No hay agentes configurados" y salía con `EXIT_CONFIG`. El admin server
escuchaba solo en `127.0.0.1` y el listener del gateway también, así que en un equipo sin
pantalla no había forma de configurarlo desde otro dispositivo.

**Cambio.** `inaki daemon` sin agentes sirvió una página de primer arranque
(`inaki/app/first_run.py`, router `inaki/channels/rest/routers/setup.py`, página
`static/setup.html`) en `0.0.0.0:{admin.port}` por HTTP simple, y al terminar siguió con
el arranque normal en el mismo proceso. La página quedó detrás de un código de seis
dígitos de un solo uso impreso en la terminal (`SetupGate`): sin la cookie de sesión que
entrega su canje no se ve ni se cambia nada, y cinco fallos rotan el código. Escribió por
los mismos use cases que `inaki init` y validó con el loader del arranque; una config
rechazada se deshizo entera. El modelo de embeddings se descargó en segundo plano y el
servidor no se cerró hasta tenerlo; una opción plegada permitió apuntar los embeddings a
un servidor de inferencia (proveedor, dirección, clave) y no descargar nada.

Para que el teléfono llegara por la red, el primer arranque declaró `channels.gateway` en
el agente, puso `listeners.gateway.host: 0.0.0.0` y generó el certificado del gateway
antes de que el canal arrancara, para que el QR llevara su pin. El QR ganó un campo
opcional `addr` con la dirección del servidor, tomada del host con el que el navegador
llegó a la página: es la única dirección que se sabe alcanzable (IP local en casa, IP
pública o dominio en un VPS). `inaki init` y los QR de `inaki users … --qr` no cambiaron.

**Decisiones.** HTTP simple y no HTTPS con el certificado autofirmado: el aviso del
navegador rompía el objetivo de que una persona sin perfil técnico lo completara, y la
ventana de exposición era de minutos, una vez. La pantalla del teléfono fue la última y
siguió sirviendo con el servidor ya cerrado, porque emparejar necesita el gateway, que
solo corre con el daemon arrancado.

**Invariante.** Un servidor que acepta credenciales sin tener todavía dónde guardar una
clave de acceso se protege con un secreto que solo ve quien mira el proceso (la terminal),
de un solo uso y con tope de intentos; y deja de existir cuando termina su trabajo.

### `web-search-como-extension`

*2026-12-20.* `web_search` (búsqueda web con Tavily) era una tool builtin: la construía
`build_builtin_tools` en `inaki/tools/wiring.py` junto a las cuatro file tools, y era la
única builtin que consumía el Tool Config Protocol. No dependía de nada del arnés más
que del `IToolConfigStore`, que el registro de extensiones ya inyectaba por constructor.

**Cambio.** La tool se movió sin cambios de comportamiento a la extensión pública
`ext/public/web_search/` (repo `inaki-ext`), con sus tests. `build_builtin_tools` perdió el
parámetro `config_store`, que solo usaba ella. El namespace `web_search` de
`tool_config.yaml` siguió igual, así que la api_key guardada siguió valiendo. Una
instalación cuyo `app.ext_dirs` no alcanzaba la carpeta de la extensión dejó de ofrecer
`web_search` al modelo.

### `ficheros-desde-tareas`

*2026-12-20.* Una tarea programada (`agent_send`) a la que se le pedía mandar el resultado
como fichero respondía que no podía enviar ficheros a una sesión que no estaba activa. La
tarea sí tenía destino: su `output_channel`, que por defecto era la conversación desde la que
se agendó, y el turno ya cargaba y persistía el historial de esa conversación. Pero el turno
corría sin `ChannelContext` (no hay remitente), y `FileDelivery`, el núcleo de `send_file`,
`send_artifact` y la entrega del ZIP de `backup`, solo miraba ese contexto: sin él fallaba con
"solo funciona dentro de una conversación activa".

**Cambio.** Sin `ChannelContext`, `FileDelivery` tomó como destino la conversación del turno,
su `TurnScope` (canal y `chat_id` del historial). En `agent_send` era la que resolvía
`history_scope(output_channel)`: la sesión pelada en el gateway (`ProactiveDelivery` la
resolvía a su dueño) y el chat en Telegram. El modelo siguió sin poder elegir el destino.
Un turno sin contexto y sin conversación (una corrida manual de una tarea sin
`output_channel`, el admin REST) siguió fallando como antes, con un texto que ya no hablaba
de sesiones "activas". Con contexto de canal nada cambió, y el turno efímero se siguió
rechazando.

**Invariante.** NUNCA decidir el destino de una entrega de un turno sin remitente desde otro
lado que la conversación del turno: lo fija quien lanza el turno, nunca el modelo.

### `avatar-del-agente`

*2026-12-20.* La foto de un agente vivía solo en la app Android, guardada en la base Room de
cada teléfono: dos dispositivos podían mostrar al mismo agente con caras distintas, y el
servidor no sabía nada de ella.

**Cambio.** El avatar pasó a ser un fichero del agente, `agents/main/<id>/avatar.webp`, junto
a `SOUL.md` y `config.yaml` (un campo en el frontmatter no cabía: las claves desconocidas
abortan la carga). Toda subida se decodificó con Pillow y se volvió a codificar (orientación
EXIF, recorte cuadrado centrado, 512×512, WebP), así que lo guardado nunca fue lo enviado y
un SVG o un fichero con script se rechazó con 400. La capacidad se implementó una vez
(port `IAgentAvatars`, `inaki/agents/avatar.py`) y se expuso por dos superficies: `/v1` para
la app y `inaki agents avatar set|rm` sin daemon. Por decisión del usuario no tuvo tool del
LLM. `PUT`/`DELETE` fueron la primera ruta REST de `/v1` reservada a operadores
(`ensure_operator`), con el 404 de un agente que el usuario no ve antes del 403. El `GET`
sirvió bytes y `ETag` de una sola lectura, y `/v1/me` sumó la versión de cada avatar para
que la app supiera cuándo volver a bajarlo. El color de fondo (sin foto) quedó local en cada
teléfono. El backup no cambió: ya copiaba la carpeta del agente entera.

**Invariante.** NUNCA guardar una imagen subida tal como llegó: se decodifica y se vuelve a
codificar a un formato fijo. Y la foto del agente tiene UNA fuente, el servidor.

### `privilegio-en-el-executor`

*2026-12-20.* `requires_operator` solo se hacía cumplir en `run_tool_loop`. Los slash
commands de Telegram y del gateway (`/model`, `/effort`, `/temperature`, `/backup`) y
`POST /admin/tool/invoke` llamaban `IToolExecutor.execute` directamente: cada uno comprobaba
el rol a mano antes de invocar, y un comando nuevo que se olvidara lo habría saltado.

**Cambio.** La firma pasó a `execute(tool_name, args, *, operator: bool)`: los argumentos de
la tool en un `Mapping` y el flag aparte, sin default (olvidarlo fue un error de mypy, y un
argumento de la tool llamado igual que el flag ya no podía chocar). `ToolRegistry.execute`
rechazó la llamada privilegiada de un no-operador con el mismo texto que el tool loop, que
pasó a vivir en `inaki/kernel/domain/tool_privilege.py`. Quién es operador siguió siendo
decisión del caller: el tool loop pasó `operator_turn`, los slash commands el rol del
usuario, y `/admin/tool/invoke` pasó `True` (la admin key es el operador). El tool loop
conservó su rechazo temprano para no avisar "en curso" al canal por una llamada que no
corre, y los slash commands conservaron sus respuestas propias ("Solo lectura", silencio
para un no operador en Telegram).

**Invariante.** NUNCA llamar al executor sin decidir `operator`, ni pasar `True` desde un
camino que no autenticó al operador (delegación, scheduler, one-shot).

### `device-tools-por-agente`

*2026-12-19.* Las tools de dispositivo (`notify`, `get_location`, `send_sms`,
`find_contact`) se registraban en todo agente con `channels.gateway`, y el teléfono
anunciaba un único conjunto (`PUT /v1/device/tools`) que valía para TODOS los agentes del
servidor. El modelo veía las cuatro tools aunque ningún teléfono las hubiera habilitado.

**Cambio.**
- La app otorgó cada tool a UN agente con `PUT /v1/device/agent-tools`
  (`{agents: {<id>: {tools, shared_with_operators}}}`), una foto que pisó todo lo anterior
  del dispositivo. La central guardó lo otorgado por `(device_id, agent_id)`.
- Una llamada solo llegó a un teléfono que se la había otorgado a ese agente, en cualquier
  canal. Si no, contestó `not_granted`, que no se reintenta. Compartir con los operadores
  pasó a ser por agente.
- El anuncio plano contestó `410 anuncio_retirado` y borró lo otorgado por ese
  dispositivo.
- El evento `device.tool_call` llevó `agent: {id, name}` y `expires_at` (antes `expira`).
  La respuesta del teléfono pasó a `{status, result, error, detail}` (antes
  `estado`/`resultado`/`detalle`).
- El kernel ganó `ITool.available()` y `IToolExecutor.unavailable_names()`. Una tool que no
  servía en el turno quedó fuera de los schemas por todos los caminos: routing,
  pinneadas, `tools_override`, page-in, re-routing del drenaje y subagentes. Las de
  dispositivo dejaron de verse sin un teléfono conectado que las otorgara a ese agente, o
  que las compartiera.

**Invariante.** NUNCA confiar en ocultar una tool para negarla: el page-in deja llamar
cualquier tool registrada por nombre, así que la tool rechaza al ejecutar
(`not_granted`). NUNCA leer el anuncio plano como "para todos los agentes".

### `backup-android`

*2026-12-19.* La pantalla de exportar de la app (interruptores, sin catálogo) necesitaba una
puerta determinista en el gateway, y "lo que el agente usa" solo se resolvía en el
JavaScript de la web.

**Cambio.** Nació el slash `/backup export [subagentes] [extensiones] [datos] [config]
[workspace]` / `/backup send <id>` en el gateway, del operador: copió el agente de la sesión
y entregó el ZIP en esa sesión (la app lo manda a la Bandeja). `sub_agents` y `extensions`
aceptaron `"needed"`, que `BackupService` resolvió con las sugerencias del catálogo. La
pantalla no tuvo interruptor de cachés: en la copia de un agente solo habrían sumado los
índices de conocimiento y el modelo de embeddings, que son de todos. En la web, el mismo
interruptor pasó a "Incluir datos regenerables", con un texto que dijo qué contenía.
`arquitectura.md` dejó de decir que el panel de slash no se replicaba: el gateway ya lo
tenía.

*Ampliado después (2026-12-19):* `/backup export` aceptó `agentes=todos|a,b`; sin esa
palabra siguió copiando el agente de la sesión. El default de
`listeners.gateway.max_agent_file_mb` pasó de 50 a 150 MB, para que una copia de varios
agentes cupiera en la app. Una instalación que tenía el 50 escrito en su `global.yaml`
conservó su valor.

### `backup-send`

*2026-12-19.* Desde una conversación, la tool `backup` dejaba el ZIP en el servidor y solo
contaba su ruta: el usuario de la app no tenía cómo recibirlo.

**Cambio.** `export` con `send: true` esperaba al job (hasta un minuto) y entregaba el ZIP en
la misma llamada, y la operación `send` entregaba una copia ya hecha. La entrega fue la de
`send_file` (`FileDelivery`, inyectada por el composition root como `ChannelFileSender`,
porque `inaki/backup` no puede importar `inaki/tools`): mismo destino, mismo tope de peso,
mismo dueño de la fila del historial. Se descartó la entrega asíncrona "cuando termine",
que habría sido un segundo escritor del historial fuera del turno. Una conversación que no
podía recibir el fichero no creaba el job.

### `backup-web`

*2026-12-19.* Hacer una copia desde el daemon exigía la tool (un chat o `inaki tool`) o
`curl` contra `/admin/backup`, y el nivel sensible solo salía del CLI o de un `POST` armado
a mano.

**Cambio.** Pantalla `/admin/backup/ui` servida por el daemon (HTML estático, como la de
config) con atajos, casillas por categoría con tamaños, sugerencias con su motivo, la
advertencia del nivel sensible con contraseña doble, cachés, tamaño estimado y la lista de
copias con sondeo corto, descarga y cancelación. No tuvo endpoints propios: usó la tool
`backup` por la invocación admin y `POST /admin/backup/exports`. La descarga pidió el ZIP
con `fetch` y la key en cabecera: un enlace no podía mandarla y en la URL habría quedado en
el log de accesos. La importación quedó para cuando existiera su backend.

### `backup-surfaces`

*2026-12-19.* La exportación solo existía en el CLI: para hacer una copia había que entrar
por SSH a la Pi, y la futura web de administración no tenía por dónde pedirla. Una copia
grande tarda minutos, más que el timeout de 300 s del cliente de `inaki tool`. Y las copias
se acumulaban en `<home>/backups` sin límite.

**Cambio.**
- Una capacidad, tres superficies: `BackupService` (`inaki/app/backup_service.py`) detrás
  de la tool `backup` (`catalog`, `export`, `status`, `cancel`; toda del operador) y de dos
  endpoints para lo que una tool no debe llevar: la contraseña (`POST
  /admin/backup/exports`) y el binario (`GET /admin/backup/exports/{id}/download`).
- La exportación del daemon pasó a ser un job en un hilo (`inaki/backup/jobs.py`):
  `export` devolvió el id al instante y el estado quedó en `<home>/backups/jobs/<id>.json`.
  Los jobs fueron estado del proceso (creados en `run_daemon_mode`, como `RuntimeOverrides`):
  un `/reload` no los cortó. Al detenerse, el daemon canceló el job vivo y lo dejó
  `interrupted`; el arranque siguiente marcó así los que dejó vivos un proceso muerto.
- El use case de exportación ganó un `cancelled` que consultó entre bases y por MiB escrito:
  una exportación cancelada no dejó ZIP, temporal ni staging (`BackupCancelledError`).
- La tool no tuvo parámetro de contraseña y rechazó cualquier argumento no declarado: un
  `password` inventado por el modelo, descartado en silencio, le habría hecho creer que la
  copia iba cifrada. El POST leyó el cuerpo a mano para que un 422 no devolviera la
  contraseña.
- Retención: `backup.retention_days` (7 por defecto, `0` la apaga). La siguiente exportación
  borró antes las copias caducadas de `<home>/backups`, nunca de un `--output` ajeno.
- `register_extensions` empezó a devolver qué extensión registró cada tool: el catálogo del
  daemon sugirió extensiones, cosa que `inaki backup inspect` no podía sin ejecutar los
  `manifest.py`.
- uvicorn recibió `timeout_graceful_shutdown=5` solo en el apagado del proceso: sin tope, una
  descarga lenta retenía el shutdown hasta el `TimeoutStopSec=30` de la unidad. En un reload
  siguió sin tope: un primer intento lo aplicaba también ahí y cortaba el turno de `inaki
  chat` que había pedido el reload con `config set` antes de su última llamada al LLM.
- Una copia caducada dejó de descargarse aunque la siguiente exportación todavía no la
  hubiera borrado.
- El contrato de import-linter de `inaki/backup` se partió en dos, como el de `identity`:
  solo `inaki.backup.tools` y su wiring conocieron el port de tools del kernel.

**Invariante.** NUNCA una contraseña por una tool: lo que ve el LLM queda en `history.db`.
Una tool que recibe un argumento que no declara lo rechaza, no lo descarta.

### `backup-selective`

*2026-12-19.* `inaki backup export` solo sabía copiar la instancia entera y sin
credenciales. Para llevarse un agente suelto había que llevarse a todos: el historial, los
recuerdos, la identidad y el scheduler son ficheros compartidos entre agentes (la columna
`agent_id` los separa), y copiarlos enteros arrastraba las conversaciones de los demás. Y
mudar la instancia obligaba a reescribir a mano cada credencial en el destino.

**Cambio.**
- Selectores nuevos en `inaki backup export` (`--agent`, `--sub-agent`, `--db`,
  `--workspace all|referenced|none`, `--ext`, `--no-config` y sus `--no-*`). Con un
  subconjunto de agentes, cada base compartida se RECORTÓ a sus filas.
- El recorte quedó declarativo: cada módulo dueño escribió, junto a su DDL, un `DatabaseSpec`
  (`inaki/shared/backup_spec.py`) con qué filas no viajan nunca, cuáles son sensibles,
  cuáles son de un agente y qué se reescribe. Los scrubbers de `backup-export` pasaron a ser
  specs con el mismo efecto. El motor (`inaki/backup/slicing.py`) copió cada base con
  `VACUUM INTO`, calculó antes de cortar lo que una base necesitaba de otra (los usuarios que
  nombran el historial, los recuerdos y el gateway) y reconstruyó los índices `vec0` con los
  ids que quedaban: sus rowids internos no viajaron.
- Una tarea del scheduler pasó a ser del agente que la ejecuta (`agent_id` del payload), no
  de quien la creó. `faces` no tiene columna de agente: con `--agent` quedó fuera salvo
  `--db faces`.
- Los usuarios de identidad viajaron con su acceso acotado a los agentes elegidos: un acceso
  a "todos" (`agentes` NULL) pasó a la lista explícita.
- `--workspace referenced` leyó las rutas de las líneas de adjunto del historial con un
  parser nuevo de la gramática (`parse_header_line` / `attachment_paths` en
  `inaki/shared/attachment.py`).
- `gateway/efimeras/` y `dwss/` dejaron de viajar dentro de un workspace en cualquier modo:
  son adjuntos con caducidad de otros usuarios y carpetas que el arranque barre.
- Una base que la selección dejaba fuera quedó en `omitted` como `no elegida` y siguió
  protegida: ni el barrido de `data/` ni un workspace que contenía el home la empaquetaron
  suelta. Las cachés compartidas (embeddings, miniaturas del gateway) no viajaron en un
  recorte. Nombrar a todos los agentes principales con `--agent` fue una copia completa.
- En un recorte, lo que no viajaba de una tabla de todos los agentes dejó de contarse en
  `omitted`, y el nivel sensible solo llevó los tokens de los usuarios exportados.
- `--include-sensitive` (advertencia a aceptar, contraseña dos veces o `--password-file`)
  metió las credenciales en `secrets.enc`: scrypt → Fernet sobre un ZIP interno con los
  valores `secret` de las capas YAML, `secret.key`, `tool_config.yaml`, `gateway_tls/`, las
  filas sensibles de cada base y los ficheros sueltos de `data/` (`inaki/backup/vault.py`).
- Comando nuevo `inaki backup inspect [--json]`: tamaños, filas por agente y dependencias
  sugeridas con su motivo. No sugirió extensiones: averiguar qué extensión provee una tool
  exige ejecutar su `manifest.py`.

### `backup-export`

*2026-12-19.* No existía forma de sacar los datos de una instancia: ni backup, ni
`sqlite3.backup`, ni `VACUUM INTO`. Mudar Inaki del Mac a la Pi significaba copiar ficheros a
mano, y un `cp` de una base en modo WAL con el daemon escribiendo podía perder lo que estaba
todavía en el `-wal`. Además, las credenciales vivían en claro en `global.yaml` y en los
`config.yaml` de los agentes, así que copiar la config era copiar todas las claves.

**Cambio.**
- Módulo nuevo `inaki/backup/` (harness-global) y comando `inaki backup export`. Empaqueta la
  instancia ENTERA en `<home>/backups/inaki-backup-<host>-<fecha>.zip` con un
  `manifest.json` (formato, origen, DDL por base, sha256 por entrada, lo omitido y por qué).
  El formato está en [`backup.md`](backup.md).
- Las bases se copiaron con `VACUUM INTO`, consistente con WAL y con un escritor vivo. Las
  rutas salieron de la config EFECTIVA validada con el loader del arranque, no de suponer
  `data/`.
- Los campos `secret` del schema se BORRARON de las capas YAML con la misma política que
  `inaki config show` (`is_secret_path`), sin dejar un valor de relleno.
- Cada módulo dueño escribió qué pierde su base al viajar: `identity` los tokens de registro,
  `gateway` los dispositivos y el buffer de eventos, `scheduler` las tareas builtin, las
  `shell_exec` y las `webhook` (la credencial suele ir en la URL) con sus registros. El composition root (`inaki/app/backup_plan.py`) se lo pasó al
  módulo backup. `secret.key`, `tool_config.yaml`, `gateway_tls/`, `background_tasks.db` y los
  ficheros sueltos de `data/` quedaron fuera y listados en el manifest.
- `inaki.backup` entró en la lista prohibida de todos los contratos de `import-linter`: solo
  el composition root lo importa.
- Los nombres de `background_tasks.db`, `faces.db` y `telegram_files.db` pasaron a una única
  definición (`inaki/app/instance_files.py`), compartida por el ensamblador y el backup.
- El kernel ganó `include_targets()`, junto a `expand_includes()`, para que el backup
  encontrara los ficheros que trae un `@include` usando la misma regla. Solo se leyeron
  los ficheros que el arranque expande (`SOUL.md`, `channels/*.md`, `hot.md`), y un include
  hacia `config/`, `data/` o `secret.key` quedó como aviso: un `hot.md` lo escribe el modelo.
- Un workspace que contenía el home se recorrió sin la config, las bases ni las claves
  (`ExportPlan.protected`): `workspace.path: ~` con un home visible empaquetaba la
  instancia cruda junto a su copia limpia.

**Invariante.** NUNCA copiar una base SQLite viva con `cp`/`shutil.copy`: se copia con
`VACUUM INTO`. NUNCA meter en un backup un valor `secret` del schema, ni sustituirlo por un
valor de relleno: se borra la clave. NUNCA describir las tablas de un módulo desde el módulo
backup: lo que una base pierde al viajar lo escribe su módulo dueño.

### `biblioteca-de-medios`

*2026-12.* La app necesitaba una biblioteca con todo lo que se intercambió con los agentes de
un servidor (con filtros, por servidor y por chat). La fuente es la tabla `ficheros` de
`gateway.db`, que no sabía quién había enviado cada fichero.

**Cambio (S1, quién envió cada fichero).**
- `ficheros.origen` (TEXT, nullable): `usuario` | `agente`. Se fija al registrar la fila: las
  subidas de la app y las notas de voz son `usuario`; lo que entrega `send_file` es `agente`.
  `File.a_json()` (`GET /v1/sessions/{id}/messages`, `message.created`) suma `origen` solo
  cuando se conoce; el resto de claves no cambió.
- Migración en caliente: `SqliteFiles.ensure_schema` agrega la columna con `ALTER TABLE ... ADD
  COLUMN` a una `gateway.db` que no la trae (tolera a otra instancia que la agregó entre el
  chequeo y el `ALTER`). Las filas existentes se conservan.
- Relleno (`inaki/channels/gateway/origin_backfill.py`), en cada arranque del canal: para cada
  fila sin `origen` con sesión y `mensaje_id`, se lee el rol de esa fila en el `history.db` del
  agente (`IHistoryStore.message_roles`, método nuevo del port). `user` sin `origin` → `usuario`;
  `assistant` → `agente`. Quedan en `NULL` (desconocido): un `user` con `origin` (prompt del
  scheduler, `[bg-N]`), un `tool`, un mensaje que ya no existe (rebobinado o recortado), una fila
  sin sesión o sin `mensaje_id`, y los de un agente que ya no declara el canal. Es idempotente:
  solo toca filas con `origen` NULL y nunca pisa uno conocido; un fallo del historial de un
  agente se loguea como ERROR y no impide el arranque.

**Cambio (S2, biblioteca).** `GET /v1/files` (referencia en [`canal-gateway.md`](canal-gateway.md))
lista los ficheros del usuario con filtros y cursor opaco. Índice nuevo
`ix_ficheros_usuario_creado` sobre `ficheros(usuario_id, creado)`, creado con
`CREATE INDEX IF NOT EXISTS` al abrir `gateway.db`.

**Cambio (S3, miniaturas).** `GET /v1/files/{file_id}/thumb` (JPEG de 320 px, generado con
Pillow al primer pedido). La caché es `<directorio de gateway.db>/gateway_thumbs/<sha256>.jpg`
(tier global: cuelga de `app.data_dir`, nunca del workspace de un agente) y se borra con el
último fichero que referencia ese contenido, en el mismo candado del borrado de huérfanos.

**Cambio (S4, ir al mensaje).** `GET /v1/sessions/{id}/messages` suma `around` y `after` y
todas sus páginas suman `recientes` (`null` sin ellos); `before` y `siguiente` no cambiaron.
`IHistoryStore.load_page_after` es el método nuevo del port (las filas más cercanas después de
un id, del más nuevo al más viejo).

**Acción del operador**: ninguna. Un `IHistoryStore` propio (una extensión) debe implementar
`message_roles` y `load_page_after`. Rollback: la columna sobrante no estorba a una versión anterior (`SELECT`
nombra las columnas que lee), así que basta volver al código previo.

**Invariante que dejó**: el origen de un fichero se decide al registrarlo, nunca al listarlo.

---

### `cascada-de-audios`

*2026-12.* La app reproduce en cascada los audios de una sesión (y de su biblioteca): al terminar
uno empieza el siguiente. Necesitaba pedir "los audios que vienen después de este" sin paginar
la sesión entera, y la biblioteca necesitaba distinguir una nota de voz de un audio subido.

**Cambio.** `GET /v1/files` suma `order=newest|oldest` (default `newest`, el de siempre; el
cursor vale en los dos órdenes), `after_file=<file_id>` (empieza justo después de ese fichero;
404 si no es del usuario, 422 junto con `before`) y, en cada item, `voz` (booleano). Referencia
en [`canal-gateway.md`](canal-gateway.md).
- `ficheros.voz` (INTEGER, nullable): `1` si llegó como la parte `voz` del multipart, `0` si no.
  Se fija al registrar la fila (`FileStore.save(voice=...)`). Migración en caliente con el mismo
  `ALTER TABLE ... ADD COLUMN` de `origen`.
- Las filas anteriores quedan en `NULL` y no se reescriben: al listarlas, `is_voice_note`
  reconoce como nota de voz un audio llamado `voice.m4a` (el nombre con el que la app sube sus
  notas de voz).

**Acción del operador**: ninguna. Rollback: la columna sobrante no estorba a una versión
anterior; la app vieja ignora `voz` y no manda los parámetros nuevos.

**Invariante que dejó**: si un fichero es una nota de voz se decide al registrarlo; la regla del
nombre solo cubre las filas anteriores a la columna.

---

### `migraciones-retiradas`

*2026-12-13.* Cada cambio de formato había dejado su rutina de conversión, que corría en
cada arranque para siempre aunque la única instalación ya la hubiera aplicado. Con el
Pi migrado a mano a `app.data_dir` (nota `data-dir`) y sin otros usuarios, se retiraron
todas.

**Cambio.**
- Config: `ensure_user_config` dejó de migrar y solo creó el layout y el `global.yaml`
  inicial. Se borraron `migrate_tool_config_to_own_file`, `migrate_secrets_into_main_layers`,
  `migrate_photos_debug`, `migrate_photos_enrollment_chats`, `migrate_knowledge_token_budget`,
  `migrate_digest_filename_removed`, `migrate_voice_enabled_to_transcription`,
  `migrate_data_dir` y las de los canales (`migrate_telegram_group_fields`,
  `migrate_telegram_identity_fields`, `migrate_android_to_gateway_keys`). Con ellas se fue
  el parámetro `migrations=` de `register_channel`, que quedó sin usuarios.
- Datos: se borró `inaki/app/gateway_channel_migration.py` (reetiquetado
  `android` → `gateway` en las bases) y el guard `_check_keyless_dbs_location`, que
  abortaba si `background_tasks.db`, `faces.db` o `telegram_files.db` seguían junto al
  historial de un agente.
- Guards de forma vieja del loader: `_check_old_layout` (un YAML por agente) y
  `_check_legacy_shape` (`llm.api_key` y compañía fuera de `providers:`). Una clave
  vieja pasó a caer en la validación genérica de claves desconocidas.
- SQLite: se borraron los `ALTER TABLE` y las reconstrucciones de `identity.db`
  (roles en español), `memories` (`reconciled`), `history` (columnas de tools, output
  completo y `origin`; `agent_state` sin scope), `ficheros` de `gateway.db` (`mensaje_id`,
  `ancho`, `alto`) y el backfill del estado `disabled` del scheduler. Los `CREATE TABLE`
  ya traían la forma final: una base nueva salió con el mismo `sqlite_master` que antes
  del cambio.

**Invariante.** Una migración es para las instalaciones que existen, no para siempre:
cuando todas la aplicaron, se borra junto con sus tests. La regla de no borrar ni
renombrar un campo del schema sin migración (nota `config-limpieza-final`) siguió en
pie para el próximo cambio.

---

### `data-dir`

*2026-12-13.* Tres bases harness-global no tenían clave propia: `background_tasks.db`,
`faces.db` y `telegram_files.db`. El ensamblador las ponía junto al
`chat_history.db_filename` del PRIMER agente cargado. Una config per-agente decidía dónde
vivían datos del arnés, y con dos agentes el resultado dependía del orden de carga. Salió
a la luz al mover `~/.inaki/mem/` a `data/`: cambiar `chat_history.db_filename` en el
`global.yaml` movía en silencio esas tres bases, y si los ficheros no se movían a mano
volvían VACÍAS (delegaciones perdidas, caras enroladas, índice de ficheros de Telegram).
Además, el `global.yaml` inicial se escribía con las rutas ya resueltas (absolutas), así
que ni `--home` ni una raíz común podían reanclar las bases de una instalación nueva.

**Cambio.**
- Clave nueva `app.data_dir` (default `data`, relativa al home): la raíz de las bases
  de datos. Las tres bases sin clave pasaron a vivir ahí; `_data_db_path` dejó de mirar
  a los agentes.
- Un `db_filename` relativo de `memories`, `chat_history`, `identity`, `scheduler` y
  `listeners.gateway` pasó a anclarse en `data_dir` y no en el home (tipo `DataPath`), y
  sus defaults perdieron el prefijo `data/`. Las claves se conservaron: un agente puede
  aislarse en su propio fichero y un path absoluto sigue ganando.
- La migración `migrate_data_dir` reescribió cada `db_filename` relativo del
  `global.yaml` y de cada capa de agente a su equivalente nuevo, así que siguió
  apuntando al mismo fichero (`data/history.db` → `history.db`, `mem/context.db` →
  `../mem/context.db`). La marca es `app.data_dir`, escrita en la misma pasada y al
  final. La reescritura no es idempotente por fichero (dos pasadas convierten `x.db`
  en `../x.db`), así que antes de tocar ninguna capa se escribió un journal
  (`config/.data-dir-migration.json`) con el contenido final de todas: un proceso que
  moría a mitad se completaba en el arranque siguiente. Las capas se escribieron in
  place (permisos y enlaces intactos) y bajo `flock` sobre `global.yaml`, para que dos
  procesos que arrancaban a la vez no migraran los dos.
- Si una de las tres bases quedaba junto al historial de un agente y no en `data_dir`,
  el arranque abortó con `ConfigError` (exit 78) nombrando las dos rutas. No se movieron
  solas: otro proceso de Inaki podía tenerlas abiertas y habría seguido escribiendo en
  el fichero viejo.
- El `global.yaml` inicial pasó a escribir los campos de ruta sin resolver (`data`,
  `history.db`, `ext`).

**Invariante.** NUNCA derivar la ruta de un dato harness-global de la config de un
agente: vive en `app.data_dir` o en una clave global propia. Y NUNCA cambiar lo que
significa un path ya escrito sin migrar los valores escritos: un valor relativo que
pasa a anclarse en otro sitio apunta a un fichero vacío.

### `user-data-layout`

*2026-12-13.* Lo que un agente sabía de una persona estaba repartido en tres sitios con
tres claves distintas. La memoria caliente vivía en `~/.inaki/users/`, compartida por
todos los agentes: `users/user/<slug>.md` para un usuario vinculado y
`users/<canal>/<context_id>.md` para el resto. El digest vivía en `mem/` con un template
configurable (`memories.digest_filename`) que sí era por agente. Y las instrucciones del
canal (`users/<canal>/_common.md`) estaban mezcladas con las notas de las personas.

La ruta de la memoria caliente se calculaba en dos lugares que no se hablaban: el kernel
y el `SOUL.md` del operador, que se la dictaba al LLM con `{{CHANNEL.NAME}}` y
`{{CHANNEL.CONTEXTID}}`. Desde `identidad-de-usuario`, con un usuario vinculado el kernel
leía `users/user/<slug>.md` y el prompt mandaba escribir `users/telegram/<slug>.md`: lo
que el agente aprendía no se cargaba nunca. Además el CLI no tenía identidad, así que lo
hablado por él no se unía a Telegram ni al gateway.

**Cambio.**
- La memoria caliente y el digest pasaron a la carpeta del agente:
  `agents/main/<id>/people/<slug>/{hot.md,digest.md}` para un usuario vinculado y
  `groups/<canal>/<chat_id>/{hot.md,digest.md}` para cualquier otra identidad. Una sola
  función (`inaki/kernel/domain/entity_paths.py`) calcula esas rutas para el lector del
  turno, el digest, su regenerador y el reetiquetado. Lo que un agente sabe de alguien
  es de ese agente.
- Las instrucciones del canal pasaron a `agents/main/<id>/channels/<canal>.md`.
- El prompt recibe la ruta resuelta en `{{MEMORY.HOT_FILE}}`, la misma que el turno lee.
- `channels.cli.user` pasó a ser el slug de un usuario registrado, y el turno del CLI
  lleva su identidad `("user", slug)`; el arranque loguea un ERROR si el slug no existe.
- `memories.digest_filename` se retiró del schema y la migración
  `migrate_digest_filename_removed` lo quita del YAML con un WARNING por fichero. Los
  digests no se movieron: el arranque regenera los que faltan en la carpeta nueva.
- Se retiraron `ensure_user_channel_dirs`, el movimiento del fichero de contexto en el
  reetiquetado (un privado no vinculado no tenía turno, así que nunca escribió notas) y
  el renombrado de digests de la migración `android` → `gateway`.
- `~/.inaki/users/` dejó de leerse. Su contenido no se migró solo: con notas por agente,
  a qué agente va cada fichero lo decide el operador.

**Invariante.** NUNCA calcular la ruta de un dato de una persona en dos lugares, ni
dictársela al LLM armada con variables del canal: se calcula una vez y el prompt la
recibe resuelta. Y NUNCA indexar lo que se sabe de alguien por el canal por el que
llegó: se indexa por identidad.

### `busqueda-de-memoria-por-scope`

*2026-12-13.* La búsqueda semántica de memorias no filtraba por nada: `search_with_scores`
solo excluía las filas borradas. Los recuerdos se GUARDABAN con su agente y su
conversación, pero se LEÍAN de todos. Lo pagaban tres lectores:

- La fuente `memory` del RAG, que mete recuerdos en el prompt de cada turno sin que nadie
  los pida. En un grupo o en el privado de un invitado entraban los recuerdos del
  operador, y los de cualquier otro agente que compartiera el fichero.
- La operación `search` de la tool `memory`, que mostraba además el scope de cada
  recuerdo. `list` sí filtraba: las dos lecturas de la misma tool seguían reglas distintas.
- La reconciliación nocturna, que filtraba el cluster por scope pero no por agente.

Además `update` y `delete` aceptaban el id de un recuerdo de otro agente.

**Cambio.** `IMemoryRepository.search_with_scores` aceptó `agent_id`, `channel` y `chat_id`,
con la semántica de `get_recent`. Con algún filtro, el adapter SQLite recorre solo las filas
que lo cumplen y calcula la distancia exacta (`vec_distance_l2`). El KNN de `vec0` cortaba
el top-k antes de filtrar: diez recuerdos de un grupo más cercanos a la consulta dejaban
fuera el único de la persona.

La regla es una para todos los lectores, la de `list`: el agente propio y el scope exacto
del turno (`get_identity()`, la misma clave que el digest y la memoria caliente). Sin
identidad ni contexto (scheduler, `[bg-N]`), todo el agente. La fuente del RAG recibe
`agent_id` y `get_identity` en su constructor; la reconciliación busca con el agente y el
scope del seed, y el dedup de `create` con el agente y el scope del turno.

Leer todos los scopes del agente quedó para el operador, a pedido expreso: operaciones
`search_all` y `list_all`. La tool pasó a `requires_operator=True` con todas las demás en
`unlocked_operations` (`privilegio-por-operacion`). `update` y `delete` siguieron sin exigir
el scope del turno, para que el operador actúe sobre lo que encontró con `search_all`, y
rechazaron los ids de otro agente o sin dueño.

**Invariante.** NUNCA leer recuerdos sin filtrar por agente y por scope, y NUNCA filtrar
después del corte de top-k: el filtro va dentro de la búsqueda. Lo que una conversación
ve de otra es una decisión del operador, no un default.


### `origen-del-mensaje`

*2026-12-13.* La app del gateway mostraba cada día el prompt de una rutina `agent_send`
como si lo hubiera escrito el usuario. El scheduler persistía el prompt como fila
`user` en `history.db`, igual para todos los canales. En Telegram no se notaba porque
el canal nunca pinta el historial; la app sí lo pinta (`GET /v1/sessions/{id}/messages`).
Los resultados `[bg-N]` de las delegaciones entraban por el mismo camino y tenían el
mismo problema.

Un primer intento añadió un flag por tarea (`persist_prompt`) que dejaba de guardar el
prompt. Se descartó antes de commitear: el agente perdía la instrucción como contexto
para las respuestas siguientes, la respuesta quedaba sin su `user`, no cubría `[bg-N]`
y era una decisión de presentación escrita en el payload del scheduler.

**Cambio.** `Message` ganó `origin` (`MessageOrigin.SCHEDULER` / `BACKGROUND`; `None` =
lo escribió la persona) y `history` la columna `origin` (migración en caliente, las filas
viejas quedan `NULL`). El scheduler y la cola de delegación pasan el origen a
`dispatch()` → `execute()`, que lo pone en el mensaje del turno. El LLM lo sigue viendo
como contexto; el gateway lo omite al listar mensajes y al elegir el primer mensaje para
el título, y `is_user_message` (rewind) solo acepta filas sin origen. Las filas viejas
siguen visibles: no hay forma fiable de distinguirlas.

**Invariante.** NUNCA expresar "esto no lo escribió el usuario" dejando de persistirlo:
se persiste con su origen y cada canal decide qué mostrar.

### `scope-de-historial-por-canal`

*2026-12-12.* Un `agent_send` con `output_channel` dirigido a una sesión del gateway
avisaba en la app (notificación y contador de no leídos) de mensajes que, al abrir la
sesión, no estaban. Había dos causas encadenadas:

- El scheduler partía el `output_channel` por `:` y persistía el turno con ese
  `chat_id`. En el gateway el destino es `"<usuario>/<sesion>"` (lo que da
  `ChannelContext.routing_key`), pero la sesión guarda su historial bajo la
  `session_id` sola. El turno quedaba en un scope que nadie leía, `ProactiveDelivery`
  no encontraba su fila (`find_recent_id`) y anunciaba el `message.created` con
  `id: null`. El servidor lo contaba como no leído y la app lo descartaba.
- En una corrida manual (`scheduler run`, también la operación `run` de la tool) el
  `agent_send` corría `ephemeral=True` y no persistía nada, aunque entregara a una
  conversación real.

**Cambio.** `IChannelOutbound` ganó `history_chat_id(chat_id)` (por defecto, el mismo
`chat_id`); el gateway lo redefine y resuelve el destino con la misma lógica que la
entrega (`ProactiveDelivery._destination`, incluida la Bandeja). `ChannelRouter` lo expone
como `history_scope(target, agent_id=)` en `IChannelSender`, y el scheduler persiste el
turno ahí en vez de partir el target. Un `agent_send` con `output_channel` ya no es
efímero en una corrida manual; sin `output_channel` sigue siéndolo.

**Invariante.** NUNCA derivar el scope de historial de un destino partiendo su
dirección fuera del canal: se le pregunta al canal (`history_chat_id`). Y lo que se
entrega a una conversación real se persiste en ella: un aviso sin fila es un mensaje
que se anuncia y no se puede leer.

Queda un caso sin cubrir: si la sesión destino ya no existe, la entrega cae en la
Bandeja con `LOST_SESSION_NOTE` delante del texto, y ese contenido ya no coincide con el
del turno persistido, así que el aviso sigue saliendo con `id: null`.

### `identificadores-en-ingles`

*2026-12-12.* La convención decía que las variables iban en español, y el código
mezclaba los dos idiomas en los identificadores. Se renombraron a inglés las variables,
funciones, métodos, clases, parámetros, atributos, constantes y módulos de `inaki/` y
`tests/` (94 ficheros movidos, p. ej. `gateway/efimeros.py` → `gateway/ephemerals.py`,
`identity/domain/usuario.py` → `identity/domain/user.py`). La clase `Rol` pasó a
`UserRole` y no a `Role`, porque `Role` ya era el rol de los mensajes
(`inaki.shared.message`) y nueve ficheros importaban los dos.

Lo que es contrato no se tocó: columnas y tablas de las DB, valores de enum guardados,
claves de config (los campos del schema Pydantic), campos JSON de la API HTTP y del
gateway, flags del CLI y parámetros de las tools que ve el LLM. Donde un nombre de
Python era a la vez nombre en el cable se mantuvo el del cable: el query param
`consolidar` de `DELETE /v1/sessions/{id}` pasó a declararse con `alias`, y la tool
`users` dejó de volcar el modelo de dominio tal cual (`model_dump`) y mapea sus claves
de salida (`nombre`, `rol`, `agentes`, `creado_en`, …), que un test fija.

Lo único observable que cambió fue el campo `es_operador` de las trazas de turno de
`--debug`, que salía del nombre del kwarg y pasó a `is_operator`. No hubo migración de
datos.

### `roles-en-ingles`

*2026-12-12.* Los roles de usuario se llamaban `operador` e `invitado`, en `Rol`, en
el `CHECK` de `usuarios` en `identity.db`, en el flag `--operador` del CLI, en el
parámetro `operador` de la tool `users` y en el campo `rol` de la API del gateway.
Pasaron a `operator` y `guest` (`Rol.OPERATOR`, `Rol.GUEST`), el flag a `--operator` y
el parámetro de la tool a `operator`. El `CHECK` no se podía alterar en SQLite: al abrir
`identity.db` el store reconstruyó la tabla `usuarios` reescribiendo los valores, de
forma idempotente (detectaba el esquema viejo por el literal `'operador'`). Las
referencias de `tokens` y `vinculos` quedaron intactas porque apuntan por nombre.

### `reload-refresca-extensiones`

*Llegó a `main` el 2026-12-11; el arreglo se escribió en septiembre y quedó en una rama.*

**Contexto (2026-09-27).** La tool de extensión `mi_extension` se reescribió con
operaciones tipadas (`update_issue`, entre otras) y se copió a la Pi. Después de un
`/reload`, el agente dijo que la tool "no exponía la operación documentada
`update_issue`": veía la operación en la skill, pero no en el enum del schema.
Después de reiniciar la Pi, la usó sin problemas.

**Causa.** El reload del daemon era in-place: el runner cerraba los canales y
volvía a llamar al bootstrap dentro del mismo intérprete. `descubrir_extensiones`
re-ejecutaba cada `manifest.py` desde disco (`spec_from_file_location`), así que la
skill YAML salía nueva. Pero el import interno del manifest
(`from ext.mi_extension.tools.mi_extension import MiExtensionTool`) se
resolvía contra `sys.modules`, y la clase que se registraba era la del primer
arranque del proceso. El resultado era una extensión mitad nueva y mitad vieja,
y solo un reinicio real del proceso la refrescaba.

**Cambio.** `inaki.extensions.olvidar_modulos_de_extensiones()` saca de
`sys.modules` todo módulo cuyo `__file__` o `__path__` vive dentro de un directorio
de extensiones que el loader expuso, e invalida las caches de los finders. El
runner (`inaki/app/runner.py`) la llamaba UNA vez por ciclo de reload, antes del
re-bootstrap, y logueaba cuántos módulos se re-importaban.

Se descartó purgar dentro de `descubrir_extensiones`: esa función corría una vez
POR AGENTE (y también al armar sub-agentes efímeros en pleno turno). Purgar ahí
le hubiera dado a cada agente su propia copia de los módulos, duplicando los
singletons de nivel módulo de las extensiones, que fue el mismo tipo de bug que el
del doble `_engine` de Exchange.

**Invariante.** NUNCA purgar los módulos de las extensiones fuera del ciclo de
reload del runner: todos los agentes de un mismo ciclo comparten los mismos
módulos.

---

### `canal-gateway`

**El caso (2026-12)**: el canal de la app se llamaba `android` (`channels.android` por
agente, `listeners.android` en el global, paquete `inaki/channels/android/`, comando
`inaki android`). Pero su API `/v1` no tenía nada de Android: rutas, QR de emparejamiento,
payloads y eventos SSE servían a cualquier cliente, y una app web o iOS habría hablado con
un canal llamado `android`. Además el nombre no vivía solo en la config. Era un VALOR
guardado: el vínculo de cada dispositivo en `identity.db`, la columna `channel` del
historial, de la memoria y de las delegaciones, el destino `android:<x>` de las tareas
agendadas, y un segmento de rutas en disco (`data/android.db`, `data/android_tls/`,
`<workspace>/android/`, `users/android/`, los digests).

**Cambio**: el canal pasó a llamarse `gateway` en todas partes: `channels.gateway`,
`listeners.gateway`, `inaki/channels/gateway/`, clases `Gateway*`, `inaki gateway
fingerprint`, y defaults `data/gateway.db` y `data/gateway_tls/`. La API `/v1` no cambió:
la app emparejada siguió funcionando sin re-emparejar.

Dos migraciones lo acompañaron:

- **Config** (`migrate_android_to_gateway_keys`, registrada por el canal): renombraba
  `channels.android` → `channels.gateway` en `global.yaml` y en el `config.yaml` de cada
  carpeta de `agents/main/` y `agents/sub/`, `listeners.android` → `listeners.gateway`, y
  `"android"` → `"gateway"` dentro de `memories.consolidation.channels_infused` y en
  `scheduler.channel_fallback` (la clave de `overrides` y los destinos `android:<x>`),
  conservando lugar y comentarios. Si un mapa tenía los dos nombres, dejaba el fichero intacto y
  logueaba un ERROR; el arranque fallaba después por la clave desconocida.
- **Datos** (`inaki/app/migracion_canal_gateway.py`): al arrancar el daemon, antes de
  abrir ningún store, reescribía `android` → `gateway` en `vinculos.canal`; en `history`,
  `agent_state`, `conversation_identity` (`channel` e `identity_channel`) y
  `message_face_metadata`; en `memories.channel`; en `bg_tasks.channel`; y en los destinos
  `target` / `output_channel` de `scheduled_tasks.trigger_payload`. Movía `data/android.db`
  (con su WAL) y `data/android_tls/` a los nombres nuevos si la config no fijaba otra ruta
  (el certificado era el mismo, así que el pin de la app no cambiaba), `<workspace>/android/`
  a `<workspace>/gateway/` (y reescribía las rutas que lo citaban en `ficheros.ruta`, el
  historial, la memoria y las tareas), `users/android/` a `users/gateway/` y los digests del
  canal. Cada base cambiaba en una transacción; una fila cuya clave ya existía con
  `gateway` se quedaba como estaba, con un WARNING, y una base corrupta o bloqueada se
  saltaba con un ERROR sin frenar el arranque (se reintentaba al siguiente). Nunca pisaba
  un destino con contenido (lo
  avisaba con WARNING y dejaba el origen) y una segunda pasada no hacía nada.

El texto de las notas históricas de esta bitácora siguió diciendo `android`: describe lo
que había entonces.

**Acción del operador**: reiniciar el daemon (el deploy normal) antes de usar `inaki users …
--qr` en esa máquina: el certificado se movía al arrancar el daemon, no con la CLI.

**Invariante**: el nombre de un canal es un dato guardado, no solo una clave de config.
Renombrarlo es una migración de datos (bases y rutas), no un buscar y reemplazar.

---

### `transcription-enabled`

**El caso (2026-12)**: el interruptor de la transcripción vivía en cada canal, como
`channels.telegram.voice_enabled` y `channels.android.voice_enabled` (default `true`). El
nombre sugería que encendía la capacidad de hablar del agente, cuando solo decidía si se
transcribían los audios que llegaban. Además rompía la línea del resto de la config:
`photos.enabled`, `photos.dedup.enabled` y `knowledge.enabled` se deciden en el bloque de
la capacidad, no en el canal. Y obligaba al composition root a recorrer los canales
(protocolo `ConVoz`) para saber si construía el transcriptor; un canal con voz y sin
bloque `transcription:` era un error de arranque.

**Cambio**: el interruptor pasó a `transcription.enabled`, pisable por agente campo a
campo como el resto del bloque, y con default `false`: la transcripción manda el audio a
un servicio externo y hay que pedirla. `resolver_transcripcion` construye el
transcriptor solo si el agente tiene el bloque (propio o heredado) con `enabled: true`,
sin mirar los canales; `ConVoz` desapareció de `inaki/shared/channel_capacidades.py`. Los
canales dejaron de aceptar `voice_enabled`: el que recibe un audio y no tiene
transcriptor deja el marcador `@audio` sin turno (Telegram) o rechaza la nota de voz
(Android). Un canal con voz y sin bloque `transcription:` dejó de ser un error: no
declarar el bloque es la forma de no transcribir.

Como una clave desconocida aborta el arranque, `migrate_voice_enabled_to_transcription`
(`inaki/config/loader.py`) quitaba `voice_enabled` de todos los canales de `global.yaml` y
del `config.yaml` de cada carpeta de `agents/main/` y `agents/sub/`, y copiaba su valor
explícito a `transcription.enabled` en el mismo fichero (dentro del bloque si existía; si
no, un bloque solo con eso, que hereda el resto). Las capas se pisaban igual que antes
los canales, así que el resultado efectivo de un valor escrito no cambiaba. Con valores
distintos entre canales de un mismo fichero lo dejaba intacto y logueaba un ERROR; el
arranque fallaba después por la clave desconocida.

Dos diferencias de comportamiento quedaron sin migrar:

- **El default se invirtió**: un agente que transcribía sin haber escrito
  `voice_enabled` (el viejo default era `true`) dejó de transcribir. La migración no lo
  trasladaba porque no hay forma de distinguir un fichero viejo de uno nuevo sin el
  campo, y reescribir `enabled: true` en cada arranque contradiría a quien lo borrara
  a propósito.
- Un `false` en `channels.telegram` del global apagaba solo Telegram; tras la migración
  apagaba la transcripción del agente en todos sus canales.

**Acción del operador**: si un agente transcribía con el default (sin `voice_enabled`
escrito), agregar `transcription: {enabled: true}` en su `config.yaml` o en el global. Y
en el caso del ERROR, dejar un solo valor en `transcription.enabled`.

**Invariante**: lo que enciende una capacidad vive en el bloque de esa capacidad, no en el
canal que la usa; el canal solo pregunta si el agente la tiene.

---

### `agente-como-carpeta`

**El caso (2026-12)**: cada agente era un único YAML (`agents/<id>.yaml`, y los
sub-agentes en `agents/sub-agents/<id>.yaml`) que mezclaba el prompt (`system_prompt`, un
bloque de texto largo) con la configuración, y no había dónde poner extensiones que
fueran de un solo agente. Además el loader guardaba agentes y sub-agentes en un mismo
diccionario indexado por id: si un agente y un sub-agente compartían id, uno pisaba al
otro en silencio.

**Cambio**: la información de cada agente vive en una carpeta cuyo nombre es el `id`.
Los agentes principales en `agents/main/<id>/` y los sub-agentes en `agents/sub/<id>/`.

- **`SOUL.md`** (obligatorio): el cuerpo es el `system_prompt`; el frontmatter YAML lleva
  solo `name` (por defecto el `id`) y `description` (obligatoria en `sub/`, opcional en
  `main/`, donde es solo informativa: `/start` de Telegram, listas de agentes del CLI y de
  Android, info del admin).
- **`config.yaml`** (opcional): el resto del delta del agente sobre `global.yaml`, con el
  mismo motor (`inaki/config/merge.py`) y la misma semántica. No admite `id`, `name`,
  `description` ni `system_prompt`.
- **`main/<id>/ext/`** (opcional): extensiones privadas de ese agente, cargadas después de
  los `app.ext_dirs` compartidos. Un nombre de extensión repetido entre un `ext/` privado y
  un directorio compartido, o entre `ext/` de dos agentes, es error de arranque. Un
  `sub/<id>/ext/` es error de carga: los sub-agentes corren con las tools del caller.
- **Errores al cargar** (salen con `EXIT_CONFIG`): el mismo `id` en `main/` y en `sub/`
  (el mensaje nombra las dos carpetas); y cualquier `agents/*.yaml` o `agents/sub-agents/`
  que haya quedado del layout viejo (el mensaje nombra la ruta nueva), para que el daemon
  nunca arranque sin agentes en silencio.
- **Editores**: `inaki config web`, `/admin/config/agents` e `inaki init` escriben
  `SOUL.md` + `config.yaml`. Borrar un agente cuya carpeta tiene `ext/` se rechaza
  (`422 en_uso`).

**Acción del operador**: por cada `agents/<id>.yaml`, crear `agents/main/<id>/`;
`system_prompt` pasa al cuerpo de `SOUL.md`, `name` y `description` al frontmatter, y el
resto de las claves a `config.yaml` (se omite si no queda nada). Igual con
`agents/sub-agents/<id>.yaml` → `agents/sub/<id>/`. Mientras queden ficheros viejos, el
daemon se niega a arrancar.

Las migraciones heredadas de `ensure_user_config` solo recorren el layout viejo: una
instalación que venga de una versión anterior a ellas debe arrancar una vez con la versión
previa antes de convertir los agentes.

**Invariante**: la identidad de un agente es el nombre de su carpeta y se valida una vez,
al cargar; un mismo id no puede existir como agente y como sub-agente.

---

### `canal-android`

**El caso (2026-12)**: Inaki solo hablaba por Telegram, REST y CLI. Hacía falta un canal
para una app móvil con varias sesiones simultáneas (una sesión = un contexto), notas de voz,
ficheros, un chat efímero cuyo contexto vive solo en el dispositivo y entrega proactiva.
Ningún canal anterior tenía un listener propio con SSE, ni una sección de config global.

**Cambio**: nace `inaki/channels/android/` (referencia completa en
`canal-android.md`). Es un canal GLOBAL: un listener `/v1` por proceso
(default `127.0.0.1:6510`, nunca `/admin`) más un bloque por agente.

- **Config**: `GlobalConfig.listeners` es una sección nueva y `registrar_canal(...,
  modelo_global=)` deja que un canal registre la suya sin que `inaki.config` lo conozca;
  `inaki gen-docs` la publica en `config-reference.md`. Declarar `channels.android` en un
  agente lo hace alcanzable desde la app Y abre el listener (no hay `enabled`); sin
  `listeners.android` rigen los defaults del modelo.
- **Ensamblado**: los canales se cablean por tablas genéricas (`_CANALES_POR_AGENTE` en la
  pasada 3, `_CANALES_GLOBALES` en la pasada 5, construido UNA vez). Las capacidades que un
  bloque de canal declara por estructura (`ConVoz`, `ConTimestamp` en
  `inaki/shared/channel_capacidades.py`) las lee el ensamblador sin conocer el canal.
- **Datos**: `android.db` nuevo (dispositivos con el token guardado como sha256, sesiones,
  eventos durables, cursores de leído, ficheros). Sin migración de bases existentes.
- **Identidad**: emparejar es canjear un token de registro (`inaki users add|token`); el
  vínculo es `("android", device_id)` y `inaki users unlink` o `revoke` cortan el acceso en
  la petición siguiente.

**Acción del operador** (solo si se va a usar la app):

1. **Reinstalar el paquete** en cada máquina (`pip install -e .`): la dependencia nueva
   `python-multipart` es la que parsea las subidas. FastAPI no la trae sin su extra
   `[standard]`.
2. Declarar `channels.android: {}` en el agente (o agentes) que se quieran ver desde la app.
3. Apuntar el túnel (cloudflared) a `127.0.0.1:6510`. Un `host` distinto de loopback expone
   el servicio y deja de ser confiable la cabecera en la que se apoya el rate limit.
4. `inaki users add <id> --operador` y pasar el token a la app (el QR lleva solo el token; la
   dirección del servidor se escribe a mano en la app).

**Invariantes que dejó** (en `CLAUDE.md`): un tope de fallos por puerta no frena a quien
estrena una puerta en cada intento (`canal-android`, rate limit de canjes por IP y global);
un mensaje con `inflight.ack` nunca se pierde si el turno falla; la marca "trabajando" la
suelta solo la tarea que la puso; una conversación en borrado rechaza a los escritores
tardíos; el almacén de ficheros por sha256 y el `unlink` de huérfanos comparten un candado;
un SVG nunca se sirve inline. → `canal-android`, `logs-sin-contenido`

*Cerrado después:* el canal pasó a llamarse `gateway` y su referencia a
[`canal-gateway.md`](canal-gateway.md); el enlace a `canal-android.md` de arriba quedó roto
(nota `canal-gateway`).

### `logs-sin-contenido`

**El caso (2026-12)**: el diseño del chat efímero prometía "el servidor no guarda ni loguea
el contenido". El verificador mostró que era falso: el tool loop y los providers LLM
escribían a INFO fragmentos de 200 caracteres de los args y la salida de cada tool y de la
respuesta del modelo, en TODOS los turnos y TODOS los canales. Un `journalctl` con nivel
INFO era una copia parcial de las conversaciones.

**Cambio**: esos fragmentos pasan a DEBUG (`inaki/kernel/_tool_loop.py`, `inaki/llm/*`);
INFO conserva nombres, tiempos, tamaños y éxito. Los WARNING que imprimían el texto de una
excepción imprimen su clase, con el texto a DEBUG: el mensaje de un provider puede traer
contenido del usuario.

**Acción del operador**: ninguna. Para ver los textos al diagnosticar, `inaki --debug daemon`
(nivel DEBUG y trazas de turno en `<home>/debug/turns/`).

**Invariante que dejó**: **NUNCA** loguear contenido del usuario ni del modelo a INFO o
superior. → `logs-sin-contenido`

### `kernel-para-turnos-sin-historia`

**El caso (2026-12)**: el canal Android necesitaba cosas que el kernel no podía dar: un turno
sobre un historial que el cliente manda (el efímero), rechazar en ejecución lo que deja
rastro, avisar cuándo arranca y termina una tool, volver a la sesión de origen al entregar
un recordatorio y operar sobre UNA conversación (paginar, contar pendientes, consolidar,
borrar). Todo se resolvió en el kernel y no en el canal.

**Cambio** (ninguno altera a Telegram, REST ni CLI):

- `RunAgentUseCase.execute_inyectado(historial=, estado=, ...)`: un turno sobre un historial
  inyectado. Comparte `_execute_turn` con `execute()` mediante una fuente de historia
  (`_HistoriaPersistida` / `_HistoriaInyectada`): un solo camino. No toca `history.db`, la
  memoria queda de solo lectura y el LLM ve el grupo protocolar recortado (`ventana_por_conversacion`).
- `normalizar_grupos_protocolares` y `_drop_orphan_tool_messages` se movieron al kernel
  (`inaki/kernel/domain/historial_protocolar.py`); el adapter SQLite los importa de ahí.
- `ITool.trace_operations` / `ITool.leaves_trace(kwargs)` y `run_tool_loop(sin_rastro=)`: el
  gemelo de `requires_operator`. La tool declara qué deja rastro (`memory` create/update/delete;
  `scheduler` create/update/delete/enable/disable/run; `delegate` siempre) y el kernel lo
  rechaza al ejecutar, no al ofrecer la tool.
- `IIntermediateSink.tool_started(name)` / `tool_finished(name, ok)`, con implementación por
  defecto vacía; los wrappers del turno los reenvían solo alrededor de ejecuciones reales.
- `IInflightSource` (`ColaInflight`, `InflightDesdeHistorial`) y `run_tool_loop(inflight=)`: el
  drenaje in-flight es inyectable.
- `ChannelContext.reply_to`: destino dentro del canal adonde vuelve un aviso agendado;
  `routing_key` lo usa (`{canal}:{reply_to or user_id}`).
- `IHistoryStore.load_page` (paginación hacia atrás), `count_uninfused(agent_id, conversacion)`
  y el filtro por conversación en la lectura de pendientes.
- `ConsolidateMemoryUseCase.execute(conversacion=)` consolida UNA conversación SIN trim (el
  trim es de la consolidación general) y `pendientes()` respeta `channels_infused`.

**Acción del operador**: ninguna. Un `IHistoryStore` o `IIntermediateSink` propio (una
extensión) debe implementar los métodos nuevos del port, salvo los del sink, que tienen
default.

**Invariante que dejó**: la capacidad "no dejar rastro" se declara en la tool y la hace
cumplir el kernel en ejecución, igual que `requires_operator`: **NUNCA** decidirla en el
canal. → `canal-android`

### `identidad-de-usuario`

**El caso (2026-12)**: la identidad era lo que el canal decía: el scope de conversación
`(channel, chat_id)` servía a la vez de clave del historial, del digest, del contexto por
entidad y de los recuerdos, y quién podía hablar y quién era operador lo decidían dos listas
de la config de cada bot (`allowed_user_ids` y `operator_user_ids`). Una persona en dos
canales eran dos desconocidos, y una lista de ids en un YAML era toda la autenticación.

**Cambio (BREAKING)**: nace el módulo `inaki/identity/` (harness-global, `identity.db`) con
tres conceptos: usuario (`id`, nombre, rol `operador`/`invitado`, agentes permitidos),
token de registro (un solo uso, 15 min por autoservicio y 24 h por invitación, solo se guarda su
`sha256`) y vínculo `(canal, id_externo)` → usuario. En Telegram el `id_externo` es el
`user_id`, no el `chat_id`.

- **Compuerta**: en un privado, antes de persistir nada, `IIdentityGate.resolver`. Un
  remitente no vinculado no deja filas en `history.db`, no se transcribe ni dispara un turno:
  recibe «No te conozco. Mandame tu token de registro.» y, si manda un token válido (o
  `/start <token>`), se vincula, el mensaje se borra del chat y el bot lo saluda. Cinco
  canjes fallidos por hora y por puerta la silencian el resto de la hora.
- **Identidad del turno**: en un privado vinculado es `("user", <usuario_id>)`; la conversación
  sigue siendo `(telegram, chat_id)`. El historial se lee por conversación; el digest, el
  contexto por entidad y los recuerdos nuevos, por identidad. La tabla `conversation_identity`
  de `history.db` guarda la identidad de cada conversación vinculada (no hay una columna por
  fila). La consolidación agrupa por identidad y marca por ids de fila.
- **Operador**: privado ∧ vinculado ∧ `rol == operador` ∧ no revocado. En un grupo nunca hay
  operador. Los slash commands se autorizan por el remitente exacto: vinculado con el agente
  permitido → `/help`, `/chatid` y `/stop` `/clear` `/new` por privado; operador → además
  `/consolidate` `/reconcile` `/reload` `/scheduler` `/ratelimit`, la lectura de `/model`
  `/effort` `/temperature` y `/stop` `/clear` `/new` en grupos (el `set` de esos tres, solo por
  privado); cualquier otro, silencio.
- **Grupos**: sin cambios. `allowed_chat_ids` decide dónde habla el bot y la identidad es la
  del grupo; un token pegado en un grupo no se canjea.
- **Primer vínculo**: lo ya aprendido sigue a la persona. Los recuerdos `(telegram, <id>)` de
  todos los agentes pasan a `("user", <usuario>)`, se regenera el digest, se mueve
  `users/telegram/<id>.md` a `users/user/<usuario>.md` (si el destino existe no se pisa: ERROR
  que nombra los dos ficheros) y las demás puertas del usuario reciben un aviso. El
  reetiquetado es idempotente; `memories` y `history` viven en ficheros distintos, así que el
  vínculo guarda `reetiquetado_en` y el arranque reintenta los pendientes.
- **Migración automática**: `migrate_telegram_identity_fields` quita `allowed_user_ids` y
  `operator_user_ids` de `channels.telegram` en `global.yaml`, `global.secrets.yaml` (si
  existe) y cada YAML de agente y sub-agente, un INFO por fichero con los valores quitados.
  Idempotente, conserva comentarios. NO crea usuarios.
- **Superficies**: tool `users` (privilegiada por operación: `token_propio` libre y solo por
  privado, el resto del operador), CLI `inaki users …` (directo contra `identity.db`, anda con
  el daemon parado) y el gateway `POST /admin/tool/invoke`. `inaki init` ofrece crear el
  operador en lugar de preguntar ids. Config nueva: bloque `identity` en `global.yaml`.
- **Reservado**: `user` es un nombre de canal reservado; `registrar_canal("user", …)` lanza error.
- **Digest por agente**: el digest que lee el turno pasó a llevar al agente en su ruta; es un
  cambio aparte, ver [`digest-por-agente`](#digest-por-agente).

**Acción del operador**: tras actualizar, el bot solo responde «No te conozco» por privado.
Antes de reiniciar, anotar los ids del log INFO (o de los YAML). Después:

```
inaki users add alberto --operador   # imprime el token (vale 24 h)
# mandarle el token al bot por privado, o abrir t.me/<bot>?start=<token>
```

Con `identity.db` sin ningún operador activo el arranque loguea un WARNING que nombra ese
comando; no es un error de config, porque un daemon sin usuarios es válido. Un invitado se da
de alta con `inaki users add <id>` (opcional `--agents a,b`).

**Rollback**: respaldar `data/` y `mem/` ANTES de actualizar. El reetiquetado reescribe
`memories`, `history` y los digests, y vuelve a los recuerdos `("user", …)`: una versión
anterior no los lee. Para volver, restaurar ambos directorios, volver a escribir las listas
`allowed_user_ids`/`operator_user_ids` en `channels.telegram` con los valores del log INFO de
la migración y arrancar la versión vieja.

**Riesgo cerrado — consolidación en vuelo**: una consolidación que había leído su lote como
conversación podía, si durante la extracción la conversación se vinculaba, guardar los
recuerdos bajo el scope viejo DESPUÉS del reetiquetado, varados donde ningún turno lee. La
consolidación relee la identidad de la conversación justo antes de persistir y, si cambió,
recuerdos y digest van a la identidad nueva.

**Invariantes**: **NUNCA** un token de registro por el LLM, `history.db` ni un `ToolResult`.
**NUNCA** una identidad de conversación por fila de historial: vive en `conversation_identity`.
**NUNCA** un reetiquetado que no sea idempotente ni se reintente al arrancar. **NUNCA** un
canal que importe `inaki.identity`: consume el port del kernel `IIdentityGate`.

### `digest-por-agente`

**El caso (2026-11)**: el digest markdown (`mem/digest_<channel>_<chat_id>.md`) no llevaba
al agente en su ruta. Los agentes comparten un fichero de memoria y UN template global
(`memories.digest_filename`), y desde el chat privado de Telegram (cuyo `chat_id` es el id
del usuario, igual en todos los bots) y la identidad `("user", id)` (la misma para todos
los agentes) varios agentes terminaban con el mismo scope. `DigestWriter` filtraba el
contenido por `agent_id` pero escribía en la ruta compartida: el último en escribir
pisaba el digest del otro, y el turno de uno leía recuerdos de otro agente.

**Cambio**: el template gana el placeholder `{agent_id}` y el default pasa a
`mem/digest_{agent_id}_{channel}_{chat_id}.md` (schema y `MemorySettings`).
`MemorySettings.resolved_digest_path(agent_id, channel, chat_id)` sustituye los tres,
sanitizados igual. El turno, `inspect`, `DigestWriter` y el reetiquetado de identidad
usan la ruta de SU agente (el reetiquetado ya no puede borrar el digest viejo de otro
agente).

- **Migración automática**: el arranque reescribe `memories.digest_filename` solo cuando
  vale EXACTAMENTE el literal del viejo default (`mem/digest_{channel}_{chat_id}.md`), en
  `global.yaml` y en cada YAML de agente y sub-agente (`migrate_digest_filename_agent_id`,
  un INFO por fichero, idempotente, conserva comentarios). Un template propio NO se
  reescribe, porque puede ser deliberado.
- **Template propio sin `{agent_id}`**: se respeta, pero el arranque loguea un WARNING por
  agente (`build_digest_writer`) avisando de que los agentes que comparten un scope se
  pisarán el digest. Agregar `{agent_id}` queda a cargo del operador.
- **Digests existentes**: los ficheros viejos compartidos NO se movieron (su dueño es
  ambiguo). Al arrancar, cada agente regular regenera —con su propio `DigestWriter`, ya
  filtrado por `agent_id`— el digest de cada scope donde tiene recuerdos vivos y cuyo
  fichero nuevo no existe (`RegenerarDigestsFaltantes`, método nuevo
  `IMemoryRepository.list_scopes`). Un fallo se loguea como ERROR y no aborta el arranque.

**Acción del operador (opcional)**: los ficheros `~/.inaki/mem/digest_<channel>_<chat_id>.md`
del formato viejo quedaron huérfanos —nadie los lee— y se pueden borrar a mano.

**Invariante**: **NUNCA** un fichero derivado de datos por agente en una ruta que no
incluya al agente cuando el almacén de origen es compartido.

### `photos-scene-por-agente`

**El caso (2026-10-31)**: un agente declaraba `photos.scene` en su YAML para
describir las fotos con su propia voz, y el daemon no arrancaba: `'photos' es config de
nivel GLOBAL (harness)`. El error era fiel al schema: `photos` no tenía campo en
`AgentConfig`, y antes de `config-falla-ruidoso` ese bloque se ignoraba en silencio, así
que el override **nunca había tenido efecto**. Pero la regla era más gruesa que el tier:
el describer de escena no es un singleton, `build_photos_for_agent` ya construía uno por
agente, solo que siempre desde la escena del global.

**El cambio**:
- `AgentConfig.photos` es una VISTA parcial (`AgentPhotosConfig`) con un único campo,
  `scene`, que pisa campo a campo el `photos.scene` del global con el merge de siempre.
  El describer de cada agente sale de su escena efectiva.
- `photos.faces`, `photos.dedup` y `photos.enabled` siguen siendo del arnés. Declararlos
  en un agente (YAML u override de runtime) aborta nombrando EL CAMPO y diciendo qué sí
  se pisa. `faces` no se parte a propósito: hay UN modelo InsightFace en RAM y UN
  `faces.db`, y los tres packs (`buffalo_sc`/`s`/`l`) sacan embeddings de 512
  dimensiones, así que dos modelos compararían vectores de espacios distintos sin que la
  guarda de dimensión lo detecte. Tampoco se pisan sus umbrales: se decidió no partir
  `faces` (o es entero del arnés, o nada).
- Qué campos son del arnés se deriva del schema (`campos_solo_globales`: lo que el modelo
  global del bloque tiene y la vista del agente no). `config set` usa la misma regla para
  elegir la capa: `photos.scene.*` va al agente, `photos.faces.*` al global.
- `photos.enrollment_chats` pasó a `photos.faces.enrollment_chats`: decide si el agente
  ofrece enrolar caras desconocidas, es reconocimiento facial. `migrate_photos_enrollment_chats`
  lo mueve en `global.yaml` conservando el valor; si ya estaban las dos claves con
  valores distintos, aborta sin elegir.
- Bug encontrado en el camino: al construir `GlobalConfig`, el loader hacía `pop` de
  `faces`/`scene`/`dedup` (y de `knowledge.sources`) sobre el MISMO dict que devuelve como
  `global_raw`, la base del merge de cada agente. Mientras `photos` no se leía del lado del
  agente no se notaba; con `scene` per-agente, cada agente perdía la escena del global.
  Ahora se copia antes.

**Acción del operador**: ninguna. Un `photos.scene` que ya esté en un agente empieza a
aplicar; otro bloque de `photos` en un agente sigue abortando, con un mensaje más preciso.

**Invariante**: un bloque mixto se expresa con una vista parcial del modelo en
`AgentConfig`, nunca con una lista de campos; y lo del arnés se rechaza en la capa CRUDA
del agente, porque tras el merge lo heredado y lo declarado no se distinguen.

---

### `service-install-bajo-sudo`

**El bug (2026-10-31)**: `inaki service install` corrido con `sudo` generaba una unidad
que no arrancaba. El usuario salía bien (`SUDO_USER`, así que `User=<operador>`), pero
el home de la instancia salía del default `~/.inaki`, y bajo `sudo` `~` es `/root`
(`sudo` resetea `HOME` y descarta `INAKI_HOME`). La unidad quedaba con
`User=production`, `WorkingDirectory=/root/.inaki` e `INAKI_HOME=/root/.inaki`; `/root`
es 700, systemd no podía hacer el chdir y el servicio moría con `status=200/CHDIR`. Aunque
hubiera arrancado, apuntaba a un home vacío. Lo destapó una Pi al seguir la acción de
`config-rota-no-reinicia`, que recomendaba `sudo inaki service install`; el propio
comando, sin root, también sugería `sudo <exe> service install`. Las unidades que
funcionaban se habían generado sin `sudo`.

**El cambio**: bajo `sudo`, si el home es el default (nadie pasó `--home` ni
`INAKI_HOME`), `service install` lo resuelve contra el directorio del usuario REAL
(`pwd.getpwnam(SUDO_USER).pw_dir / ".inaki"`), el mismo que va a `User=`. Un home
elegido a mano se respeta tal cual. `inaki.config.home` expone `home_es_el_default()`
para distinguir los dos casos.

**Acción del operador**: si la unidad se instaló con `sudo` antes de este cambio, re-correr
`inaki service install` (con o sin `sudo`). Sin `sudo` sigue siendo el camino seguro en
cualquier versión: escribe la unidad en `~/.inaki/inaki.service` y dicta los tres `sudo`.

**Invariante**: lo que la unidad dice de la instancia (`User=`, `WorkingDirectory=`,
`INAKI_HOME=`) se resuelve contra el MISMO usuario. Mezclar el usuario real con el home
de root da una unidad que se instala bien y no arranca nunca.

---

### `config-rota-no-reinicia`

**El bug (2026-10-30)**: desde `config-falla-ruidoso` el daemon no arranca con el
menor parámetro mal, y `borde_de_config` salía con `sys.exit(1)`. La unidad generada
usaba `Restart=on-failure` con `RestartSec=5s` y sin `StartLimit*`: el freno por
defecto de systemd (5 arranques en 10 s) nunca saltaba con 5 s entre intentos, así
que una config rota era un loop infinito de arranques cada 5 s. El mensaje
accionable quedaba enterrado entre miles de repeticiones en `journalctl`. Para
systemd, "no puedo arrancar con esta config" y "me caí" eran el mismo exit 1.

**El cambio**:
- `borde_de_config` sale con `EXIT_CONFIG = 78` (`EX_CONFIG` de `sysexits.h`), y la
  unidad que genera `inaki service install` lleva `RestartPreventExitStatus=78`: una
  config rota deja el servicio en `failed` una vez; un crash (exit 1 o señal) se
  sigue reiniciando como antes. Lo mismo un `agents/` vacío al arrancar.
- El re-bootstrap de un `/reload` NO usa 78: sale con `EXIT_REINICIAR = 1`, como
  pedía `reload-fallido-reinicia`. El proceso puede traer overrides en memoria
  (`config set`) que el disco no tiene, y el reinicio leyendo disco puede arrancar
  sano; si el disco también está roto, ese arranque limpio sale con 78 y la unidad
  se para ahí. Un reload con config rota cuesta UN reinicio, no un loop.
- Los comandos de CLI que pasan por el borde (`inaki config show`, por ejemplo)
  también salen con 78 en vez de 1.

**Acción del operador**: la unidad instalada no cambia sola. Re-correr
`inaki service install` (o `sudo inaki service install`) en cada máquina. Con la
unidad vieja todo sigue funcionando, pero una config rota sigue en loop.

*Cerrado después:* la variante con `sudo` generaba una unidad con el home de root que
no arrancaba → `service-install-bajo-sudo`.

**Invariante**: NUNCA salir con `EXIT_CONFIG` de algo que un reinicio puede arreglar
(un reload con overrides en memoria, un fallo de una dependencia externa), ni con
exit 1 de una config que ningún reinicio arregla. El código de salida es lo único
que systemd lee para decidir.

---

### `delegation-resume`

**La decisión (2026-10-30)**: hasta acá un hijo de `delegate(wait=false)` era
*one-shot*: arrancaba con `[Message(USER, task)]`, el footer del resultado solo admitía
`success | failed` y el prompt de discovery le decía al padre que el hijo era
"stateless" y que no había ida y vuelta. Si el hijo necesitaba un dato que solo el
usuario o el padre tenían (qué cuenta usar, cuál de dos archivos), la única salida era
fallar o adivinar, y el padre tenía que re-delegar desde cero y repetir el trabajo.
El cambio le dio al hijo background UNA salida más: pausar con una pregunta y continuar
la MISMA tarea cuando llega la respuesta.

**El cambio**:

- **Pausa.** El footer del hijo background admite `status: "needs_input"` con un campo
  `question` (la fuente única sigue siendo `result_contract.py`: `con_footer(...,
  puede_pausar=True)` solo desde la cola; el path sync `wait=true` conserva el footer de
  siempre, byte a byte, y no ofrece `needs_input`). Un `needs_input` sin `question` (o
  con solo espacios) no pausa: se entrega como `result_parse_error`. Al pausar la fila
  pasa al estado nuevo `awaiting_input` y el padre recibe `[bg-N] needs_input: <pregunta>`
  con las dos vías de seguir (responder él mismo con `delegate(resume="bg-N", task=...)`
  o preguntarle al usuario y reanudar con su respuesta) y la ruta del workdir si la hay.
- **`awaiting_input`.** Estado persistido, **no terminal**: `result` guarda el mensaje
  renderizado, `result_status` queda en `needs_input`, `finished_at` marca la pausa e
  `iterations_used` el presupuesto gastado. Un `stop()`, un `/reload` o un reinicio **no**
  la pasan a `interrupted` (el hijo no estaba corriendo: esperaba), y `start()` la
  rehidrata al dict de la cola con su pregunta, recuperada del último mensaje del
  transcript. Si el dispatch de la pregunta falla, la fila sigue `awaiting_input` con
  `error` y `notified=0` (no `delivery_failed`, porque `cancel` la descartaría). Tras
  arrancar los canales, el aviso post-arranque re-despacha las preguntas con
  `notified=0`, **agrupadas por conversación** junto con lo `interrupted` (mismo criterio
  que ya tenía), respetando el return de `dispatch()` y los scopes sin canal.
- **`delegate(resume="bg-N", task=<respuesta>)`.** Reanuda la misma fila (mismo id, mismo
  transcript append-only, mismo workdir): vuelve a `queued`, limpia
  `result/error/failure/result_status/finished_at` y marca `notified=1`. El tramo 2 corre
  con el historial rehidratado más la respuesta como último mensaje `user`
  (`RunAgentOneShotUseCase.execute(historial_previo=...)`). **Siempre en background**:
  con `wait=true` se rechaza (`resume_requires_background`). También se rechazan
  `input_files` (`resume_rejects_input_files`), `system_prompt`
  (`resume_rejects_system_prompt`) y una respuesta vacía (`resume_answer_empty`), todos con
  `reason` estable y sin tocar la task. `agent_id` deja de ser `required` en el schema
  (ahora lo valida `execute`: `agent_id_required`); si se manda con `resume` y no coincide
  con el de la fila, `target_mismatch`.
- **Diez resultados posibles del resume** (`ResumeOutcome`, y `reason` = su nombre cuando
  no es `resumed`): `not_found`, `not_awaiting` (nombra el estado real),
  `already_resuming`, `transcript_incomplete`, `no_iterations_left`, `target_mismatch`,
  `target_not_allowed` (el target de la fila ya no está en `tools.allowed` del caller),
  `unknown_target` (la config cambió y el resolver ya no lo conoce) y `unavailable`
  (error de store, reintentable). Ninguno distinto de `resumed` cambia el `status` de la
  fila; la única mutación permitida es marcar `transcript_incomplete=1` cuando la
  reapertura detecta un historial inconsistente. Una `bg-N` podada, inexistente o de otro
  caller responde lo mismo ("I no longer have it"), y una `bg-m*` dice "no durable record".
- **Reapertura verificada.** `reabrir_transcript` exige `seq` contiguo 1..N, primer mensaje
  `user`, último `assistant` final (sin `tool_calls`), ningún tool call en vuelo o sin par y
  `original_chars` NULL en todas las filas. Si algo falla: `transcript_incomplete`
  (queda solo `cancel`); no se reanuda un historial truncado ni uno que el provider
  rechazaría con 400.
- **Pausa degradada, sin promesas.** Si el snapshot falla, el store está degradado
  (`bg-m*`), el recorder quedó incompleto, no queda presupuesto de iteraciones o la
  transición a `awaiting_input` no se pudo escribir (la fila seguiría `running` en disco y un
  restart la perdería), **no hay pausa**: la task termina `delivered` con `result_status='needs_input'` y el padre recibe
  `[bg-N] needs_input (NOT resumable: ...)`, que sugiere una delegación NUEVA con la
  respuesta incluida y nunca promete una continuación. Cada causa deja un ERROR que nombra
  la capacidad perdida. Lo que el padre lee es siempre texto fijo en inglés: el motivo en
  español de una reapertura inconsistente queda solo en el log.
- **El padre lo ve.** `snapshot_inflight` incluye `awaiting_input` (una línea por task: id,
  target, pregunta truncada a 120 chars y `| not resumable` cuando corresponde) y la
  sección in-flight explica el estado (no relanzar; responder o preguntarle al usuario;
  `cancel` = abandonar) solo cuando hay una pausada. `background_tasks` muestra
  `pending_question` y cómo reanudar en `list`/`inspect`; `cancel` sobre una
  `awaiting_input` la pasa a `dismissed` con texto propio, sin dispatch. El prompt de
  discovery dejó de decir "stateless" y describe la pausa.
- **Retención.** `awaiting_input` se poda **solo por edad** (14 días desde `finished_at`,
  o sea desde la pausa; `created_at` si faltara) y queda **fuera** del ranking "últimas 20
  por caller": una pregunta pendiente no puede perderse porque se terminaron otras tareas.
  Una task reanudada tiene `finished_at` NULL y no entra a esa cláusula. El workdir se
  borra con la fila, por la misma compuerta de siempre.
- **Presupuesto.** `max_iterations` y `timeout_seconds` son los de la **fila** (inmutables:
  no se refrescan desde la config del caller). `max_iterations` es acumulado
  (`iterations_used` = respuestas `assistant` del transcript, incluido el cierre
  `needs_input`) y cada tramo recibe `max - usadas`; el techo total es el de una task sin
  pausas. El `timeout` se renueva por tramo. El target y su LLM, en cambio, se reconstruyen
  con la config del momento.

**Decisiones de diseño y por qué**:

- **La MISMA fila, no una task nueva encadenada.** El id es lo que el padre y el usuario ya
  tienen, el transcript es append-only y el workdir pertenece a la fila; una fila nueva
  obligaba a copiar historial y a explicar dos ids de la misma tarea. El costo es el
  estado `awaiting_input` y los guards de abajo.
- **Snapshot al pausar, sin transacción.** El cap de 12450 chars por mensaje sigue vigente
  para todas las tasks (no se paga más escritura a las que nunca pausan), pero un
  historial recortado no sirve para reanudar. Al pausar, la cola reescribe con el
  contenido completo (desde `recorder.trace`, que nunca se recorta) solo las filas que
  el cap había acotado, del tramo actual (`fue_acotado(msg)` es el mismo predicado que usa
  el escritor). Se hace con `UPDATE`s idempotentes por fila y **sin `BEGIN/COMMIT`**: la
  conexión de `aiosqlite` es compartida con los recorders de las demás tasks, y una
  transacción explícita dejaría colarse sus `INSERT` y un `ROLLBACK` los borraría en
  silencio. La atomicidad era innecesaria: un fallo parcial deja filas ya reescritas
  (completas, inocuas) y la task como no reanudable. Antes de escribir se verifica
  `MAX(seq) == len(trace)`.
- **Orden fijo: snapshot → `awaiting_input` → dispatch.** Si el padre o el usuario
  contestan rápido, el resume no puede leer antes de que el historial esté completo.
- **La pregunta vive en memoria, no en una columna.** Se evitó un `ALTER`: se fija al
  pausar y se recupera al rehidratar parseando el último mensaje (completo gracias al
  snapshot). No pasa por `_transicionar(**campos)` porque `store.update` rechaza campos
  desconocidos.
- **Reserva síncrona y re-chequeo.** El resume decide y reserva sobre el dict antes del
  primer `await`; tras la carga del transcript re-chequea. Dos resumes simultáneos dan un
  `resumed` y un `already_resuming`; un `cancel` intercalado gana (`not_awaiting`).
- **El tramo 1 no pisa al tramo 2.** El padre puede llamar a `resume` DENTRO del dispatch
  de la pregunta, cuando el tramo 1 sigue vivo. Por eso el tramo 1 solo muta la fila si
  sigue en *esa* pausa (`status == awaiting_input` y el mismo `finished_at`), el olvido
  de handles borra únicamente el propio, y el handle del tramo 1 pasa a `_en_entrega`
  (para que `stop()` lo espere y un `cancel` de la task re-encolada no corte el turno
  del padre).
- **Restart tras el resume pierde la respuesta, con aviso.** La respuesta viaja en
  memoria; si el proceso muere con el tramo 2 en `queued`/`running`, queda `interrupted`
  (aviso agrupado) y nunca vuelve sola a `awaiting_input`.
- **Scope original.** El resultado del tramo 2 sale por el `channel/chat_id` de la fila, no
  por los de quien reanudó (un `inaki tool delegate` sin turno o el usuario respondiendo
  desde otro chat).
- **Sin migración.** `status` es `TEXT` sin `CHECK`; el esquema SQL no cambió.

**Cambios observables**:

- `delegate` acepta `resume`; `agent_id` ya no figura en `required`.
- Un hijo background puede quedar `awaiting_input` y el padre recibe `[bg-N] needs_input`.
- `background_tasks(action=list|inspect)` muestra la pregunta pendiente y cómo reanudar.
- El prompt del padre ya no afirma que el hijo es "stateless".

**Acción del operador**: ninguna. Sin migración de DB (el esquema no cambió) ni de config
(no hay campos nuevos).

**Rollback**: revertir el cambio y limpiar las pausas, que el código anterior no conoce:
`DELETE FROM bg_tasks WHERE status = 'awaiting_input';` en `background_tasks.db` (los
mensajes caen por `ON DELETE CASCADE`; los `dwss/*` huérfanos los barre el próximo arranque).

**Al cerrar la implementación quedó sin verificar en vivo**: que DeepSeek en *thinking
mode* acepte un resume con mensajes `assistant` + `tool_calls` rehidratados, que no llevan
`reasoning_content` (es transitorio y nunca se persiste). Se probó con providers
simulados, no contra el API real.

**Reglas de diseño que dejó** (no vienen de un fallo en producción, por eso viven en
[`convenciones.md`](convenciones.md) y no en `CLAUDE.md`): no reanudar un historial que no
pasó la reapertura verificada; no abrir una transacción explícita sobre la conexión
compartida del store; el tramo viejo muta estado solo si sigue siendo dueño de él.

*Cerrado después:* desde 2027-01-02 también se reanuda una delegación cortada por tiempo o
iteraciones, y cada tramo recibe el presupuesto entero. Ver
[`reanudar-delegacion-cortada`](#reanudar-delegacion-cortada).

---

### `bg-delivery-sin-routing`

**El bug (2026-10-25)**: la delegación `bg-1001` terminó bien y su resultado
renderizado (60.388 chars) quedó guardado, pero nunca llegó al padre: la task
terminó en `delivery_failed`. Entregarlo corre un turno completo del padre
(`BackgroundDelegationQueueAdapter._dispatch_result` → `ILLMDispatcher.dispatch` →
`RunAgentUseCase.execute`), y ese turno hacía semantic routing: `embed_query` con
el texto ENTERO del `[bg-1001] ...`. El provider `openai` lo mandó sin tocar a
`text-embedding-3-small` (máx. 8192 tokens), OpenAI contestó 400, el turno murió
con `EmbeddingError` y los tres reintentos del dispatch fallaron igual. Además, el
error logueado era `Client error '400 Bad Request' for url ...` sin el cuerpo de la
respuesta, así que la causa no se pudo leer desde el log: hizo falta reproducirla.

Dos defectos independientes, y cualquiera de los dos bastaba para romper:

1. **Conceptual**: un `[bg-N]` es un RESULTADO, no una intención del usuario.
   Embeberlo para elegir tools, skills y knowledge selecciona por el *tema del
   resultado*, no por lo que el padre necesita hacer con él.
2. **Robustez**: el provider de embeddings no acotaba su entrada. Cualquier mensaje
   de usuario suficientemente largo tenía el mismo destino.

**El cambio**:

- `RunAgentUseCase.execute(..., skip_routing=False)` (y `run_semantic_routing`). Con
  `True` el turno toma el camino del bypass por input corto: tools y skills
  sticky del estado previo más `tools.pinned`, sin embedding y sin pre-fetch de
  knowledge. Los TTL sticky no se consumen y el estado no se persiste (sin una
  consulta observada no hay con qué decaer ni refrescar nada). Diferencia
  deliberada con el bypass corto: sin sticky previo no se cae al catálogo entero,
  se expone solo lo pinneado; el resto llega por page-in. El re-routing de los
  mensajes drenados in-flight no cambió: esos sí son usuario.
- `ILLMDispatcher.dispatch(..., skip_routing=False)` y `LLMDispatcherAdapter` lo
  pasan al kernel. La cola de delegación lo manda en `True` en `_dispatch_al_scope`,
  o sea en la entrega de cada `[bg-N]` Y en el aviso agrupado de lo que un
  reinicio cortó: ninguno de los dos es intención del usuario.
- `OpenAIEmbeddingProvider` recorta la entrada a `MAX_CHARS_ENTRADA = 24_000`
  caracteres (sin tokenizer, no se agregó `tiktoken`): ~4 chars/token en español y
  ~3 en código/JSON dan ~8000 tokens en el peor de esos casos, bajo el tope de
  8192. Conserva la cabeza. Recortar una query se loguea en DEBUG; recortar un
  passage (indexación de memoria/knowledge) pierde contenido guardado y sale como
  WARNING con el largo original y el recortado.
- Red de seguridad: ante un 400 que dice que la entrada excede el contexto
  (`error.code == "context_length_exceeded"` o el mensaje "maximum context
  length"/"maximum input length"; OpenAI no siempre manda el `code` en embeddings)
  reintenta con la mitad del texto, hasta 2 veces. Cualquier otro 400 falla al
  instante como antes.
- El `EmbeddingError` ahora incluye el cuerpo de la respuesta de OpenAI truncado a
  300 chars. Nunca headers ni la api key.

**Cambio observable**: el turno que entrega un `[bg-N]` conserva las tools sticky
de la conversación y las pinneadas, en vez de las que matchean el tema del
resultado; si el padre necesita otra, la pagina. Un mensaje largo del usuario
deja de romper el embedding: se embebe su cabeza.

**Sin migración de DB ni de config.** Los embeddings ya guardados no cambian.

**Invariante**: NUNCA rutear (ni embeber) un turno cuyo input no es intención del
usuario: un resultado de delegación o un aviso del sistema entra con
`skip_routing`. Y NUNCA mandar texto de largo no acotado a una API externa de
embeddings.

---

### `bg-delegation-transcript`

**El bug (2026-10-25)**: Iñaki delegó una investigación en background y la tarea
murió. El mensaje que llegó al grupo fue `[bg-3] failed: TimeoutError: ` — el tipo
de la excepción y nada más, porque `asyncio.TimeoutError` no trae mensaje y el
camino de fallo del hijo hacía `str(exc)` crudo. El padre no sabía qué había hecho
el hijo antes de morir, ni si la tool que estaba corriendo (un `shell_exec`) llegó
a ejecutarse. Para peor, la cola vivía 100% en memoria: un `/reload` o un
`config set` que recarga el daemon cortaba las delegaciones en vuelo sin avisar a
nadie, y `background_tasks` devolvía una lista vacía como si nunca hubieran
existido.

**El cambio**:

- **Store durable.** Nuevo `inaki/agents/delegation/sqlite_task_store.py`
  (`background_tasks.db`, tier harness-global, filas por `caller_agent_id`). El id
  pasó a ser `bg-{rowid}` arrancando en `bg-1000`; un `bg-m{N}` es una delegación
  que NO se pudo persistir (el store estaba caído) y solo vive en el proceso. El
  dict de la cola es la proyección de lo vivo; el store es la verdad durable, y
  `_transicionar` es el único mutador (dict primero, store después).
- **Transcript.** El hijo efímero recibe un `IDelegationTranscript` (port nuevo del
  kernel) y cada mensaje (user, assistant con sus `tool_calls`, tool) se escribe en
  `bg_task_messages` a medida que ocurre, así un SIGKILL conserva lo hecho hasta ahí.
  Cada mensaje se acota a 12450 caracteres (40% cabeza, 60% cola); el `result`
  final nunca se recorta. Sensibilidad: los transcripts son contenido completo de
  tools y de prompts, en la clase `full_content`, igual que `history.db`.
- **Fallos con diagnóstico.** `failure_report.py` clasifica el fallo
  (`timeout` / `max_iterations` / `exception`) y arma un reporte con el último
  paso, las iteraciones usadas y las tool calls SIN PAR (llamadas sin resultado):
  se presentan como "outcome unknown, it may have had side effects", nunca como
  "no pasó nada". `detail` nunca queda vacío (`TimeoutError (no message)`).
- **Contrato de resultado.** `result_contract.py` es la fuente única del footer de
  formato (`RESULT_FORMAT_FOOTER`, movido desde `delegate_tool.py`) y de
  `render_resultado`; la cola lo aplica también al `system_prompt` del hijo
  background, que antes salía sin footer.
- **Estados nuevos.** `interrupted` (el daemon paró con la tarea `queued`/`running`)
  y `cancelled` / `dismissed`; `cancel` es `async` y una tarea ya terminada
  responde `finished`. El prompt in-flight explica `interrupted` y sugiere
  `inspect` para un `[bg-N] failed`.
- **Aviso post-arranque.** Al arrancar, un hook (`avisos_de_background`, compuesto
  con `componer_al_arrancar`, cada hook aislado en su `try`) programa UN aviso por
  conversación `(caller, channel, chat_id)` con lo que el reinicio cortó. Las
  `delivery_failed` barridas van en línea aparte, recuperables con
  `background_tasks(action=cancel)`. `notified=1` solo después de un dispatch
  exitoso (si falla, se reintenta en el próximo arranque). Un scope que no es un
  canal conversacional (`("", "")`, CLI/REST, canal que el router no da por vivo) no
  recibe aviso —caería en un historial que nadie lee—: se loguea en INFO y esas
  tareas quedan sin avisar (`notified=0`) y visibles en la sección in-flight del
  padre hasta que las descarte con `cancel` o la retención las pode.
- **`inspect`.** `background_tasks(action=inspect, task_id, last_n)`: estado,
  fallo, `result`, últimos `last_n` pasos (10 por defecto, máx. 50; contenido a 1500
  caracteres cabeza+cola), workdir e insumos. Es de solo lectura y acotada al
  caller: la tarea de otro agente es indistinguible de una inexistente, y una
  podada responde "I no longer have it" (nunca "doesn't exist"). Si el transcript
  no se pudo persistir entero, lo dice (`transcript_incomplete`, guardado en la
  fila para que sobreviva al reinicio). El hijo efímero no ve ni `delegate` ni
  `background_tasks`.
- **Retención.** Dos cotas simultáneas por caller: se poda lo terminado hace más de
  14 días O fuera de las últimas 20. Nunca se poda `queued`, `running`,
  `delivering` ni `delivery_failed`; una `interrupted` aún no avisada solo cae por
  edad (14 días).
  *Cerrado después:* el estado `awaiting_input` (pausa `needs_input`) tampoco se poda por el
  ranking de las últimas 20, solo por edad; ver [`delegation-resume`](#delegation-resume).
- **Red de seguridad del ciclo de vida.** Una excepción inesperada fuera de la ejecución
  del hijo (render, sink, store) ya no deja la tarea en `running`/`delivering` para
  siempre: sin resultado se entrega al padre un `[bg-N] failed (exception)` de error
  interno; con el resultado ya persistido queda `delivery_failed` conservándolo.
- **Workdir opt-in.** `delegation.grant_workdir` (default `false`, solo agentes
  regulares; en un sub-agente es `ConfigError`) le da a cada delegación background
  un directorio `<workspace>/dwss/<8 chars [a-z0-9]>`. La contención es **solo por
  prompt**: el hijo es instruido a trabajar ahí, pero `shell_exec` no arranca en ese
  directorio y nada impide escribir fuera (riesgo aceptado). No hay tope de tamaño
  del workdir. Su vida está atada a la fila: se borra al podar la fila, y al
  arrancar un barrido borra los `dwss/*` que ninguna fila referencia. El borrado
  pasa por una compuerta (ruta absoluta, padre `dwss`, nombre `^[a-z0-9]{8}$`, ni la
  ruta ni su padre son symlink, sin `..`); lo que no la cumple se loguea en ERROR y
  NO se borra.
  *Cerrado después:* dejó de ser opt-in y las tools de ficheros quedaron encerradas ahí; ver
  [`workdir-por-delegacion`](#workdir-por-delegacion).
- **`input_files`.** `delegate(input_files=[...])` copia ficheros (solo ficheros,
  hasta 20 y 50 MiB en total) al workdir ANTES de encolar, así que no hay carrera con
  el hijo. Solo con `wait=false` y con el flag activo. La contención es estricta
  siempre (`resolve_path(..., "strict")`), sea cual sea `workspace.containment`;
  una colisión de nombres (comparada con `casefold`) o cualquier rechazo aborta sin
  encolar ni dejar nada creado. Para poder usar esa resolución desde `agents`,
  `inaki/tools/path_resolution.py` se movió a `inaki/shared/path_resolution.py`
  (sin shim; las notas anteriores de este documento citan la ruta vieja porque así se llamaba entonces).
- **Degradación ruidosa.** Si el store no abre o una escritura falla, se loguea
  **ERROR** (no WARNING) una vez por tarea nombrando la capacidad perdida,
  "background task transcript/durable state unavailable"; la delegación se entrega
  igual desde memoria.

**Cambios observables**:

- Un `/reload` manual, o un `config set` que recarga, ahora AVISA al usuario de las
  delegaciones que cortó (antes las perdía en silencio).
- Los ids de delegación empiezan en `bg-1000` y no se reutilizan, ni siquiera tras
  podar todo.
- El texto de `background_tasks` ya no dice que la lista se pierde al reiniciar.

**Sin migración de config.** `delegation.grant_workdir` es opt-in y no cambia nada
si no se activa. `background_tasks.db` se crea sola en el primer arranque (esquema
con `CREATE TABLE`, sin `ALTER`); no hay datos previos que migrar porque la cola
anterior no persistía nada. El campo se documenta solo en su docstring del schema
(`docs/config-reference.md` lo regenera `inaki gen-docs`).

**Invariante**: NUNCA reportar un fallo de delegación con `str(exc)` crudo: un
mensaje vacío es una confesión fantasma. NUNCA presentar como "sin efecto" una tool
call sin resultado: no se sabe, y se dice. NUNCA hacer `rmtree` sobre una ruta leída
de la DB sin la compuerta. NUNCA copiar insumos de una delegación sin contención
estricta.

---

### `grupos-persisten-sin-turno`

**El bug (2026-10-23)**: en un grupo con `behavior: mention`, cuando por fin se
mencionaba a Iñaki, el agente no sabía de qué se venía hablando. `GroupFlow.handle_message`
decidía "¿dispara turno?" y "¿se persiste?" con el mismo `return`: un texto sin
mención salía antes de `record_user_message` y no dejaba rastro en `history.db`. Lo
mismo pasaba con `listen`, que no guardaba nada a pesar de su nombre ("solo
escucha"), y con los álbumes y documentos con caption, que entraban por el mismo
camino.

Al revisar los media apareció el bug contrario. `handle_voice` llamaba a
`TurnRunner.run` directo y `handle_photo` a `schedule_flush`, sin pasar por
`GroupFlow`, así que en `mention` (y también en `listen`) **cualquier** audio o foto
del grupo disparaba una respuesta del LLM aunque nadie hubiera mencionado al bot. Y
`detect_mention` solo leía `message.text`/`entities`: una foto con el caption
"@bot ¿qué es esto?" no contaba como mención, porque Telegram pone esas entidades en
`caption_entities`.

**El cambio**:

- `GroupFlow` separó las dos decisiones. `es_para_otro` descarta lo que menciona o
  responde a otro, igual que antes y sin persistirlo. `dispara_turno` decide el turno
  (`listen` nunca, `mention` solo si el mensaje está dirigido al bot, `autonomous`
  siempre). `disparar` hace lo que solo corresponde cuando hay turno: el snapshot de
  `last_sender`, la reacción 👀, el rate limiter y el flush. Todo lo que no es para
  otro se persiste en los tres modos.
- Audio y foto pasaron por ese mismo gate. En grupo se analizan, se transcriben y se
  persisten siempre; reaccionan, avisan errores al chat y disparan turno solo si
  `dispara_turno`. El audio de grupo dejó de correr un `execute()` propio y pasó a
  sumarse al buffer como el resto. El modo `!` de las fotos (respuesta directa del
  descriptor) quedó atado a que el mensaje dispare turno: sin turno, el caption es
  texto común.
- `detect_mention`/`hay_menciones` leen el caption y `caption_entities` cuando el
  mensaje no tiene texto. Un álbum adopta como `update` el miembro que trae el
  caption, que es donde puede venir la mención.
- **La query del turno.** Con la persistencia silenciosa, el trailing batch del flush
  pasó a ser todo lo dicho desde la última respuesta. e5 trunca a 512 tokens, así
  que el embedding del routing se habría quedado con los mensajes más viejos y la
  mención, al final, habría quedado afuera. `RunAgentUseCase.execute` sumó `query=`:
  en modo history-derived, reemplaza al trailing batch para el routing (tools,
  skills, knowledge), mientras el batch entero llega igual al LLM como historial y
  sigue siendo la condición para correr. En `mention`, `GroupFlow` acumula en
  `consultas` lo que se le dirigió desde el último flush y se lo pasa por
  `run_group(consulta=...)`. `autonomous` siguió con el trailing batch entero:
  ahí todo lo persistido dispara, incluidos los broadcasts del ingress.

**Sin migración de DB ni de config.** El costo de visión y transcripción pasó a
cubrir todo lo que llega al grupo, no solo lo dirigido al bot.

**Invariante**: NUNCA atar la persistencia de un mensaje de grupo a la decisión de
disparar turno. Lo que se dijo en el grupo es contexto aunque no se le haya hablado al
agente, y un handler de media que decide por su cuenta salteándose `GroupFlow` hace que
la misma regla diverja por tipo de mensaje.

---

### `bg-scope-del-turno`

**El bug (2026-10-23)**: Iñaki lanzó una investigación en background (`bg-1`) que
murió por un `ReadTimeout` del LLM. El `[bg-1] failed` llegó bien al grupo de
Telegram, y en ESE turno Iñaki relanzó el trabajo partido en `bg-2` y `bg-3`. A
partir de ahí, silencio: `bg-3` también falló, `bg-2` terminó con un informe de
200 líneas, el padre procesó los dos resultados y escribió sus respuestas, y no
salió ningún `sendMessage`, ningún error y ningún aviso en el log. Cuando el
usuario preguntó, Iñaki creía que las dos seguían trabajando, y `background_tasks`
devolvía una lista vacía porque la cola las había purgado como entregadas.

`history.db` lo dejó claro: `[bg-1]` estaba en `telegram / -1001234567890`, pero
`[bg-2]` y `[bg-3]` estaban en el scope `("", "")`. `delegate` sacaba el scope de la
conversación del `ChannelContext` del turno, y el turno que procesa un `[bg-N]`
se despacha con `channel`/`chat_id` pero sin ctx: no tiene remitente. Con
`ctx=None`, `delegate` encolaba con `("", "")`. El dispatch persistía el resultado
en ese historial huérfano, `is_conversational("")` daba falso y `_deliver_response`
salía por el `return` silencioso del modo headless. Los turnos `agent_send` del
scheduler tenían el mismo hueco.

**El cambio**:

- `inaki/shared/channel_context.py` sumó un segundo `ContextVar`, el
  `TurnScope(channel, chat_id)`: el scope EFECTIVO con el que el turno carga y
  persiste el historial. `RunAgentUseCase.execute` lo publica junto al ctx y lo
  limpia al terminar.
- `DelegationCaller` dejó de pedir `get_channel_context()` y pasó a pedir
  `get_turn_scope()` (`_ContextoDelTurno` en el composition root lo lee del
  `ContextVar`). `delegate` nunca había usado el ctx para otra cosa que el scope.
  De paso, una delegación desde el chat REST/CLI sin canal explícito (historial
  en `("", "")`, ctx `cli`) devolvía el resultado al scope `("cli", "")`, que esa
  conversación no leía; también pasó a usar el scope del historial.
- `_deliver_response` sigue sin enviar cuando el scope no es un canal
  conversacional, pero ahora deja un WARNING con la task, el scope y el agente.
  El return silencioso quedó solo para el modo sin sender (tests / headless).

**Sin migración de DB ni de config.** Las filas huérfanas que el bug ya había
dejado en `("", "")` se quedaron donde estaban.

**Invariante**: NUNCA derivar "a qué conversación pertenece este turno" del
remitente. El `ChannelContext` dice QUIÉN habla, y un turno sin remitente
(`[bg-N]`, `agent_send`) sigue perteneciendo a una conversación. Si una tool
necesita la conversación, la saca del scope del turno.

---

### `model-con-provider`

**La decisión (2026-10-22)**: `/model` solo cambiaba `llm.model`. Para pasar a un modelo de
otro provider hacían falta dos cambios, y el id de un modelo solo tiene sentido dentro de su
provider. Dos slash separados (`/provider` y `/model`) se descartaron: cada `config set`
valida y reinicia el daemon, así que el primero validaba (y, si pasaba, arrancaba con) un
par provider/modelo intermedio que nadie había pedido, y si no pasaba no había forma de
cambiar de provider. El operador eligió dos argumentos (`/model <provider> <modelo>`) en vez
de `provider:modelo`: hay ids de modelo que llevan `:` (`qwen3:8b` en Ollama,
`deepseek/deepseek-chat:free` en OpenRouter) y el separador habría sido ambiguo.

**El cambio**:
- `/model <provider> <modelo>` invocaba `config` con `set` sobre `llm` y el mapa
  `{provider, model}`: un solo override, una validación, un reinicio, un aviso. No hizo
  falta tocar la tool ni el motor: un mapa ya fundía solo las claves dadas.
- `/model <modelo>` seguía cambiando solo `llm.model`; sin argumentos, `/model` mostraba
  `llm.provider` y `llm.model` en un mensaje. Tres o más argumentos eran error de uso.
- Los tres atajos (`/model`, `/effort`, `/temperature`) pasaron a declararse como
  `_AtajoDeConfig` (paths que leen, aridad máxima, traducción args → `(path, valor)`) en
  `commands.py`, con un único `_config_slash` que los ejecuta.
- `GestionarOverridesUseCase.set` reportaba, para un path de bloque, TODAS sus hojas: un
  `set llm {provider, model}` habría confirmado también la temperatura, el timeout y el
  resto del bloque. Pasó a reportar (en la respuesta y en el aviso tras el reinicio) solo las
  hojas que el mapa pedido tocaba.

**Invariante**: provider y modelo se cambian JUNTOS o no se cambia el provider: un estado
intermedio que pasa por la validación y por un reinicio no es un detalle de UX.

---

### `tool-output-completo`

**El bug (2026-10-22)**: el agente (Opus en producción) no pudo verificar en un turno
posterior lo que había devuelto una tool. `persist_tool_result_max_chars` (2000)
recortaba la copia persistida del tool result conservando solo la CABEZA, con el marcador
`…[truncado]`. En ese caso la cabeza era HTML inútil, y lo que importaba (la respuesta de
`/api/stat`) estaba al final y se perdió. Lo diagnosticó el propio agente y propuso dos
cambios: truncar cabeza + cola, y guardar el output completo aparte con una referencia en
el historial.

**El cambio**:
- `RunAgentUseCase._truncate_tool_result` pasó a conservar el 40 % del presupuesto de
  la cabeza y el 60 % de la cola. El marcador del medio decía cuántos chars se omitieron
  sobre el total y nombraba la tool y la `ref` con las que recuperar el resto
  (`call tool_output with ref="…"`). Iba en inglés porque lo lee el LLM.
- El output completo viajaba como `ToolOutputArchive(ref, content)` a
  `IHistoryStore.append(..., full_output=...)` y quedaba en la MISMA fila, en las
  columnas nuevas `full_ref`/`full_content` (`ALTER TABLE` en caliente, índice parcial
  sobre `full_ref`). `full_content` quedó fuera de los `SELECT` de mensajes: al contexto
  del LLM solo llegaba el content truncado.
- La `ref` la generaba el kernel (12 hex de un uuid4). El `tool_call_id` no servía como
  clave porque hay providers que lo repiten entre turnos (`call_dsml_{idx}` de DeepSeek).
- Tool builtin nueva `tool_output` (`inaki/memory/tools/tool_output_tool.py`, junto a
  `search_history`): devolvía el output por `ref`, scopeado a `agent_id`, paginado de a
  16 000 chars con `offset`. Ante una ref ausente decía "ya no lo tengo", nunca "no
  existió". No se pinneó: el marcador la nombraba y la alcanzaba el page-in.

**Por qué en `history.db` y no en `/tmp` ni en ficheros sueltos**: se evaluó guardar en
`/tmp/inaki_tool_outputs/` para que el SO purgara solo, sin agendar una tarea en el
scheduler. Se descartó por cuatro motivos. `/tmp` se vacía con cada reboot mientras
`history.db` sobrevive, así que el historial quedaba apuntando a ficheros que ya no
existían. `read_file` no llegaba con `workspace.containment: strict`. La ruta era
predecible, en un directorio escribible por todos, y compartida entre instancias con
distinto `--home`. Y desde Debian Trixie `/tmp` es tmpfs por defecto, o sea RAM de la Pi. Guardándolo en la
fila, la retención salía gratis y era coherente por construcción: `trim` y `clear` borraban
el output junto con el marcador que lo referenciaba. Mientras el modelo viera el
marcador, el output existía.

**Invariante**: NUNCA guardar el output completo de un tool result fuera de la fila que
lo referencia. Una referencia que sobrevive a lo que apunta fuerza al modelo a confundir
"no lo tengo" con "no pasó" (ver `search-history-retention-horizon`).

---

### `slash-de-config`

**La decisión (2026-10-18)**: cambiar el modelo, el reasoning effort o la temperatura del
agente exigía pedírselo al LLM ("cambiá tu modelo a X") y confiar en que llamara a `config`
con `operation: set`. El operador quería la certeza del panel de slash: un comando
determinista, sin LLM. Al mismo tiempo, `/clear_all` (borrar el historial del agente en
todos los chats y canales desde un chat de Telegram) era un botón demasiado destructivo
para tenerlo en el menú.

**El cambio**:
- Se retiró `/clear_all` (handler, menú, `/help`). `/clear` (este chat) y `/new` quedaron;
  la limpieza total siguió disponible como `DELETE /history` en REST.
- Slash nuevos `/model [modelo]`, `/effort [nivel|off]` y `/temperature [valor]` sobre
  `llm.model`, `llm.reasoning_effort` y `llm.temperature`. Sin argumento invocaban `config`
  con `get`; con uno, `set`. `off`/`none`/`null` desactivaban el effort (`null`); la
  temperatura aceptaba coma decimal. Más de un argumento era error de uso.
- No fue una capacidad nueva: `TelegramBotPorts` ganó `tools: IToolExecutor` (el
  `ToolRegistry` del agente, vía `FuentesDelBot`) y los slash invocaban `config` como el
  gateway admin. Validación, denylist, no-op, store en memoria y reload eran los de
  `config-set-efimero`; la respuesta al operador era el `output` de la tool tal cual.
- Privilegio: leer lo podía cualquiera que usara los slash (`is_allowed`, también en
  grupos); cambiar, solo `is_operator` (privado ∧ operador). Sin turno no hay `run_tool_loop`
  que haga cumplir `requires_operator`, así que el canal rechazaba antes de invocar.
- El `set` corría con `ChannelContext(telegram, chat)` publicado en el `ContextVar` para que
  la tool agendara el aviso "volví con el cambio aplicado". El privilegio NO salía de ahí.

**Invariante**: un slash nuevo solo es aceptable como atajo de una capacidad que ya vive en
una tool, y nunca se replica en otro canal (`arquitectura.md`, excepción cerrada).

---

### `operator-user-ids`

**La decisión (2026-10-18)**: en Telegram, quién podía HABLAR por privado y quién era
OPERADOR (el que dispara las tools privilegiadas, como la operación `set` de `config`)
colgaban de la misma lista, `allowed_user_ids`. Eso hacía inexpresable el caso real:
"bot abierto para hablar, solo el dueño como operador". Con la lista vacía hablaba
cualquiera pero nadie era operador; con el dueño listado, el bot dejaba de ser abierto.
Eran dos preguntas distintas con una sola respuesta posible.

**El cambio**:
- Campo nuevo `channels.telegram.operator_user_ids: list[int]` (default vacío), junto a
  `allowed_user_ids` y con el mismo tipo. Su docstring en el schema documenta la herencia,
  la validación y que en grupos nunca hay operador (de ahí sale `config-reference.md`).
- Operadores efectivos = `operator_user_ids` si no está vacía; si está vacía, heredan
  `allowed_user_ids` (el comportamiento de antes, así que ningún YAML existente se migró).
- `TelegramAuth.is_operator`: privado ∧ operadores efectivos no vacíos ∧ usuario entre ellos.
  Con las dos listas vacías nadie es operador (siguió fallando cerrado). En grupos, nunca.
  `is_allowed`, `is_authorized` y los slash commands no cambiaron. `TelegramAuth` recibió el
  tercer parámetro `operator_user_ids` (opcional) y la herencia se resuelve ahí, en un único
  lugar; `TelegramChannelSettings` ganó el campo homónimo, mapeado en `build_telegram_channel_settings`.
- Validación al cargar (`model_validator` de `TelegramChannelConfig`): si `allowed_user_ids`
  no estaba vacía, todo id de `operator_user_ids` tenía que estar en ella, porque un operador
  que no puede ni hablar por privado es una config contradictoria. El error es un
  `ValueError` del modelo, que el loader envuelve en `ConfigError` nombrando el fichero y que
  el borde de config (`errores_del_operador()`) imprime como una línea con exit 1. Con
  `allowed_user_ids` vacía no hubo restricción.
- `inaki init` pregunta por los operadores solo cuando `allowed_user_ids` quedó vacía (bot
  abierto): "IDs de operador, separados por coma", con default vacío (= nadie), y escribe
  `operator_user_ids` solo si la respuesta no es vacía. Con `allowed_user_ids` restringida no
  pregunta nada y no escribe el campo, porque los operadores heredan la lista.

Tabla de verdad (chat privado):

| `allowed_user_ids` | `operator_user_ids` | habla | operador |
|---|---|---|---|
| vacía | vacía | todos | nadie |
| vacía | `[yo]` | todos | yo |
| `[a, b]` | vacía | a, b | a, b |
| `[a, b]` | `[a]` | a, b | a |
| `[a]` | `[c]` | — | error al cargar |

**Cambios observables**: ninguno para una config que no declara `operator_user_ids`. Quien
la declaró con `allowed_user_ids` no vacía y un id que no está en ella recibió un error de
carga en lugar de un operador que no podía hablar. Las notas `config-set-efimero` y
`privilegio-por-operacion` describen la regla anterior ("lista vacía = nadie") y quedaron
como instantánea de ese momento.

**Sin migración.**

**Invariante**: NUNCA atar el privilegio de operador a la lista de quién puede hablar, ni
dejar que una lista de operadores nombre a alguien que `allowed_user_ids` deja afuera.

---

### `privilegio-por-operacion`

**La decisión (2026-10-17)**: el privilegio de operador (`ITool.requires_operator`)
era de la tool ENTERA. Eso obligó a que cambiar la config fuera una tool aparte,
`config_set`, al lado de `config` (solo lectura): dos tools, dos descripciones, dos
entradas en el semantic routing y un nombre más que el LLM tenía que elegir para una
sola capacidad. El privilegio pasó a poder declararse por operación, de modo que
una tool multi-operación pueda dejar libre la lectura y proteger la escritura.

**El cambio**:
- `ITool` ganó `unlocked_operations` (operaciones que corren sin operador aunque
  la tool sea `requires_operator`), `operation_param` (el parámetro que despacha, casi
  siempre `operation`) y `operation_of(kwargs)`. Una tool que declara
  `unlocked_operations` despacha con esa MISMA función: despacho y autorización no
  pueden divergir. Una operación ausente o vacía nunca está desbloqueada (falla
  cerrado). `unlocked_operations` vacía con `requires_operator=True` sigue siendo la
  tool entera protegida, como antes.
- `IToolExecutor.requires_operator` pasó a recibir los kwargs de la llamada
  (`requires_operator(tool_name, kwargs)`) y siguió siendo abstracto. El rechazo de
  `run_tool_loop` nombra la operación cuando la hay y sigue sin nombrar ningún canal.
- `ToolRegistry.register` valida la declaración al registrar y falla con `ValueError`
  que nombra la tool: `unlocked_operations` sin `requires_operator`, sin
  `operation_param`, o con una operación que no está en el `enum` de ese parámetro. El
  WARNING de pisado por nombre pasó a cubrir también perder privilegio por operación
  (la tool nueva desbloquea operaciones que la anterior protegía).
- `config_set` se fusionó en `config`: una sola tool con `operation` en `get`, `list` y
  `set`; `get` y `list` corren en cualquier turno y `set` (`path`, `value`, con la
  misma semántica de `null` y los mismos mensajes que tenía `config_set`) solo en un
  turno del operador. `set` existe únicamente en agentes regulares del daemon; en un
  sub-agente o sin store de overrides la tool `config` se construye de solo lectura
  (enum `get`/`list`, sin privilegio), con el mismo criterio que antes tenía el registro
  de `config_set`. Un wiring de escritura incompleto falla ruidoso.
- `config_set` salió de `_TOOLS_EXCLUIDAS_DEL_HIJO`: el hijo de una delegación ve
  `config` y el kernel le rechaza `set`, porque un hijo nunca es turno de operador.

**Cambios observables**: el LLM ya no ve una tool `config_set`; para cambiar un
parámetro llama a `config` con `operation: set`. Un historial persistido antes de este
cambio puede traer llamadas y resultados de `config_set` que ya no existen como tool.
El hijo de una delegación sigue leyendo la config como antes y ahora ve también el
schema de `set` (que el kernel le rechaza). `inaki gen-docs` regeneró `config-reference.md`: los docstrings
del schema dicen `config set` en vez de `config_set`.

**Sin migración.**

**Invariante**: NUNCA proteger una tool entera cuando solo una de sus operaciones
escribe, ni despachar la operación con una función distinta de la que la autoriza.

*Cerrado después:* quién es operador en Telegram dejó de colgar solo de
`allowed_user_ids`; ver [`operator-user-ids`](#operator-user-ids).

---

### `config-set-efimero`

**La decisión (2026-10-17)**: el agente no tenía forma de cambiar su propia
config. La tool `config` era de solo lectura a propósito: los providers
reciben sus valores al construirse (`ResolvedLLMConfig`) y los Settings VO son
`frozen=True`, así que mutar el árbol de config habría hecho que la tool
informara un valor que el runtime no usaba. Lo que se necesitaba era "decile a
tu agente que baje la temperatura" sin que el operador abra un YAML. Se
resolvió sin mutar nada: un cambio se guarda en una capa de overrides **en
memoria** y se aplica **reconstruyendo el daemon**.

**El cambio**:
- Tool nueva `config_set` (`path`, `value`), privilegiada. Valida el candidato
  con el mismo loader del arranque (global + todos los agentes) y con
  `LLMProviderFactory.verificar` / `EmbeddingProviderFactory.verificar` (la
  primera mitad de `create`, que pasó a llamarla: verificar no es construir).
  Si lo acepta, lo guarda en `OverridesDeRuntime` y pide un reload que lo
  conserva. Un valor que ya es el efectivo es un no-op sin reload.
- Los overrides se apilan DESPUÉS de los YAML con el motor único de merge
  (`global.yaml → runtime-global → agents/{id}.yaml → runtime-agente`). El store
  lo crea `run_daemon_mode` una vez por proceso y sobrevive al loop de reload;
  nunca toca disco.
- Qué no se cambia lo dice el schema: secretos, tipos de ruta
  (`RuntimePath`/`ExpandedPath*`, marca `FIJO_EN_RUNTIME`) y los campos con
  `json_schema_extra={"fijo_en_runtime": True}` (`id`, `system_prompt`,
  `embedding`, `providers`, `channels`, `admin`, `workspace.containment`).
- Privilegio: `ITool.requires_operator`, `es_operador` por `execute()` y el
  rechazo en `run_tool_loop`, antes de ejecutar. Telegram decide con
  `TelegramAuth.is_operator` (privado, `allowed_user_ids` no vacía y usuario
  listado); REST y `inaki chat` son operador por la admin key; scheduler,
  `agent_send`, delegación y one-shot nunca. `config_set` además quedó fuera
  del schema del hijo one-shot.
- `DaemonReloader` pasó a tener dos modos. El manual (las tres puertas del
  `/reload`) descarta el store en el momento del pedido y devuelve qué
  descartó; el de `config_set` lo conserva. Gana el manual.
- `config` marca con el origen `runtime` lo que pisó un override.
- Tras el reinicio, el hook `al_arrancar` de `run_daemon` avisa por el outbound
  del agente al chat que pidió el cambio.
- El diferimiento no usa timers: `IChannel.stop()` quedó documentado como
  contrato de drenaje (espera turnos en vuelo y su entrega) y el runner lo
  fija con test. La respuesta del turno que pidió el cambio sale antes del
  corte.

**Cambios observables**: `POST /admin/reload` responde `overrides_descartados`;
`inaki reload` imprime qué descarta; el `/reload` de Telegram pide el reload
ANTES de responder (necesita la lista) y su respuesta depende del drenaje. Con
`allowed_user_ids` vacía, los slash commands siguen abiertos por privado pero
nadie es operador para `config_set` (falla cerrado). Un reload fallido
(`reload-fallido-reinicia`) pierde TODOS los overrides, también los que ya
andaban, y el aviso al chat tampoco se envía: solo queda el journal.
`IToolExecutor.requires_operator` es abstracto: un executor propio tiene que
implementarlo. `ToolRegistry.register` loguea WARNING si una tool pisa por
nombre a una privilegiada sin declararlo. La UI web de config no cambió: sigue
siendo la vista de disco y no muestra los overrides.

**Se descartó**: persistir overrides (persistir es editar la capa YAML);
`unset`/`reset`/`list` (deshacer todo es el `/reload` manual, ver lo pisado es
`config`); rollback si el reload falla, porque exigía re-ensamblar en el mismo
proceso sobre un `ensamblar` a medio hacer (SQLite y modelos huérfanos) y un
segundo camino de arranque; acotar `python-telegram-bot` en `pyproject.toml`
(si una versión nueva deja de esperar las tasks de los handlers, avisa el test
del drenaje, no un pin). Lo que ni el loader ni `verificar` ven
(transcripción, fuentes de knowledge, el arranque de un canal) falla recién al
reconstruir.

**Sin migración.** Los campos nuevos del schema son marcas, no claves de config.

**Invariantes**:
- NUNCA decidir un privilegio dentro de una tool ni por `ContextVar`: la tool
  declara, el canal decide y el kernel hace cumplir.
- NUNCA aceptar un override de runtime sin validarlo con el loader del arranque
  y el `verificar()` de las factories, ni persistirlo en disco.
- NUNCA expresar qué no se cambia en runtime como lista de strings: es una
  marca del schema.

*Cerrado después:* la tool `config_set` se fusionó en `config` (`operation: set`)
y el privilegio pasó a ser por operación; ver
[`privilegio-por-operacion`](#privilegio-por-operacion).

*Cerrado después:* "lista vacía = nadie es operador" pasó a valer solo con
`operator_user_ids` y `allowed_user_ids` vacías a la vez; ver
[`operator-user-ids`](#operator-user-ids).

---

### `reload-fallido-reinicia`

**El bug (2026-10-17)**: si el re-bootstrap de un reload fallaba en el
ensamblado, `run_daemon` hacía `logger.exception(...)` y `return`. El proceso
terminaba con **exit 0**, y como la unidad generada usa `Restart=on-failure`,
systemd no lo reiniciaba: el daemon quedaba muerto en silencio después de un
`/reload`. Solo los rechazos del LOADER reiniciaban, porque `borde_de_config`
sale con `sys.exit(1)`; lo que solo sabe el ensamblado (un `llm.provider` que
no existe, una credencial que falta) pasaba por el `return`. El caso se cayó
mientras se diseñaba `config_set`, que depende de que el reload sea confiable.

Había un agujero más en el mismo camino: `ensamblar` no estaba dentro del
borde, ni al arrancar ni al recargar, así que su `ConfigError` salía enterrado
bajo un traceback. Y el provider inexistente, el caso más típico, ni siquiera
era `ConfigError`: `LLMProviderFactory` y `EmbeddingProviderFactory` levantaban
`ValueError`, que el borde no reconoce como error del operador.

**El cambio**:
- `run_daemon` sale con `SystemExit(1)` (más un `startup_event` `reload` con
  `status=error` y el traceback) cuando el re-bootstrap falla. systemd
  reinicia leyendo disco.
- `ensamblar` va dentro de `borde_de_config`, en el arranque y en cada
  reload: el error del operador sale como mensaje limpio y exit 1. Al runner
  solo llegan los bugs, y para esos el traceback es la pista.
- El provider inexistente (LLM y embedding) pasó a ser `ConfigError`.

Se descartó hacer rollback a la última config que arrancó. Sin overrides en
memoria, eso habría significado seguir corriendo con la config vieja mientras
el disco decía otra cosa (`inaki config show` mentiría), y el próximo reinicio
igual habría fallado. El rollback quedó para `config_set`, donde sí hay una capa
efímera que revertir.

**Sin migración.** Con una config que el ensamblado rechaza, el servicio entra
en un ciclo de reinicios (`RestartSec=5s`) con el error en
`journalctl -u inaki`, en vez de quedar parado sin decir nada.

**Invariante**: NUNCA terminar el daemon con exit 0 por un fallo. Para
systemd, exit 0 significa "terminé bien", y un daemon que muere así no se
reinicia ni deja rastro de por qué. Es el mismo principio que
`broadcast-arranque-observable` aplicado al reload.

*Cerrado después:* el rollback que esta nota dejó para `config_set` se descartó
en [`config-set-efimero`](#config-set-efimero): un reload fallido sale con
exit 1 y se pierden todos los overrides.

*Cerrado después:* el "ciclo de reinicios" con una config rota terminó en
[`config-rota-no-reinicia`](#config-rota-no-reinicia): el reload sigue saliendo con
exit 1 (un reinicio), pero el arranque limpio con config rota sale con 78 y la unidad
no lo reinicia.

---

### `ventana-cuenta-conversacion`

**El bug (2026-10-12)**: `trim-cuenta-conversacion` había corregido el lado del
BORRADO (`trim`), pero la LECTURA seguía contando filas: `SQLiteHistoryStore.load()`
cortaba con `ORDER BY id DESC LIMIT max_messages` sobre todas las filas del
scope, rastro protocolar incluido (`tool` results y el `assistant` con
`tool_calls`). Con `persist_tool_calls` en `true` por default, un turno con
cinco tools consumía once filas de la ventana.

Medido con `max_messages: 64`: en la DB local, un grupo tenía 12 de sus 64
filas en rastro de tools; en producción se habían medido 19 de 59. El síntoma
era el mismo que el de `trim`, ahora en el prompt: **el agente que más usaba
tools era el que menos conversación veía**. Y si el corte caía dentro de un
grupo protocolar, `_drop_orphan_tool_messages` descartaba los results
huérfanos y el prompt quedaba todavía más corto.

**Cambio**: `load()` corta en el id del `max_messages`-ésimo mensaje
**conversacional** más reciente del scope (`role IN ('user','assistant')` con
`tool_calls IS NULL`, el mismo criterio que `trim`) y trae todo desde ahí,
rastro incluido. Con menos conversación que la ventana, no hay corte. El corte
solo puede caer dentro de un grupo si hay un mensaje intercalado (in-flight);
ese caso lo sigue normalizando `_drop_orphan_tool_messages`.

**Sin migración de DB ni cambios de config**, pero el **valor configurado cambia
de significado**: `max_messages: 64` pasaron a ser 64 mensajes de conversación
reales. Con `persist_tool_calls` activo el prompt **crece** en los scopes con
mucho uso de tools; el tamaño de cada result ya lo acotaba
`persist_tool_result_max_chars`. Si hace falta recortar tokens, bajar el número.

NUNCA expresar una ventana de lectura en filas cuando lo que se quiere acotar
es conversación: es el mismo invariante de `trim-cuenta-conversacion`, y vale
para los dos lados del store.

---

### `llm-un-solo-camino-de-construccion`

**El bug (2026-10-10)**: `ProviderConfig.type` prometía que una entrada como
`providers.groq-work: {type: groq, api_key: K2}` servía para apuntar cualquier
feature al adapter `groq` con otra cuenta. En `llm` andaba; en `memories.llm`
abortaba con `Proveedor LLM 'groq-work' no encontrado`. Había dos caminos para
construir un LLM: `LLMProviderFactory.create(llm_cfg, providers)`, que usaban
el agente y los sub-agentes, y `resolve()` + `create_from_resolved(resolved)`,
que usaba solo `resolver_llm_de_memorias`. El segundo resolvía el adapter por
la KEY del registry, porque `ResolvedLLMConfig` no lleva el `type`: se perdía
entre la composición y la instanciación.

**El cambio**: se retiró `create_from_resolved` y la memoria pasó a construir
su LLM con `create`, igual que el agente. El chequeo más estricto del camino
retirado (entrada presente pero sin `api_key` → `ConfigError`) se mudó a
`create`, así que el LLM del agente también lo ganó: antes ese caso llegaba al
`__init__` del adapter y salía como `LLMError`, sin pasar por el borde de
config.

**Invariante**: NUNCA dos caminos para construir el mismo puerto desde la
config. El que no se usa en el arranque principal es el que nadie prueba con
la config real, y diverge en silencio. Si un consumidor necesita algo
distinto, se extiende la factory única.

---

### `openai-habla-responses`

**La decisión (2026-10-10)**: había dos adapters LLM de OpenAI. `openai`
hablaba `/chat/completions` (heredaba de `OpenAICompatibleProvider`) y
`openai_responses` hablaba `/responses`. Para usar Responses en el chat y
OpenAI para el embedding había que declarar dos entradas en `providers:` con
la MISMA `api_key`: `providers.openai` para el embedding y
`providers.openai_responses` para el LLM. La duplicación no venía de los
adapters sino del nombre: los cuatro registries (LLM, embedding,
transcripción, escena) son independientes y en los otros tres el adapter ya
se llamaba `openai`, así que la entrada que los alimentaba a todos no podía
alimentar también a Responses.

Se evaluó y se descartó renombrar el embedding a `openai_embeddings`. Habría
roto exactamente lo que se buscaba, porque el embedding habría necesitado su
propia entrada con la key duplicada.

**El cambio**: se borró el adapter `/chat/completions` de OpenAI y el de
Responses pasó a ser `openai` (`inaki/llm/openai.py`, clase `OpenAIProvider`).
Todos los modelos vigentes de OpenAI estaban en Responses, y el dialecto
`/chat/completions` siguió vivo en `groq`, `openrouter`, `deepseek` y
`custom`, que nunca dependieron del adapter borrado. Se perdió el `stream()`
de OpenAI, que nadie llamaba: el turno consume el LLM vía `complete()`. Una
sola entrada `providers.openai` pasó a alimentar al LLM, al embedding, a la
transcripción y a la descripción de fotos.

En el mismo cambio se saldaron dos deudas del adapter de Responses. Pasó a
respetar `llm.timeout_seconds`: antes usaba 120 segundos fijos, así que con
el default de 60 un modelo de razonamiento puede cortar antes que en la
versión anterior. Además, el error de transporte pasó a nombrar el tipo de
excepción y el timeout, porque un `ReadTimeout` salía con el mensaje vacío.

**Acción del operador**: una config con `provider: openai_responses` en
`llm` o en `memories.llm` aborta al arrancar con
`Proveedor LLM 'openai_responses' no encontrado`. Se arregla cambiándolo por
`provider: openai` y borrando `providers.openai_responses`. Una entrada
`providers.openai_responses` que ninguna feature referencie no rompe nada,
porque la factory resuelve el adapter solo cuando alguien la usa, pero es
peso muerto. Una config que usaba `llm.provider: openai` siguió arrancando,
ahora contra `/responses`.

**Invariante**: NUNCA bautizar un adapter por su endpoint cuando el vendor
tiene uno solo vigente. El nombre del adapter es lo que la factory busca en
`providers:`, y si no coincide con el de las otras features del mismo vendor,
la credencial compartida se parte en dos.

---

### `timestamps-solo-en-user`

**Los bugs (2026-10-04)**: con `channels.telegram.add_llm_timestamp` activo,
pasaban dos cosas:

1. **El modelo contestaba con un timestamp delante.** `prepend_timestamps`
   prefijaba `[YYYY-MM-DD HH:MM:SS TZ]` también a los mensajes `ASSISTANT`.
   El LLM veía sus propias respuestas anteriores empezando con fecha y lo
   imitaba por aprendizaje en contexto. No era un capricho del modelo: el
   prompt le enseñaba que así hablaba él.
2. **En grupos, solo el primer mensaje del bloque llevaba hora.**
   `assemble_turn_messages` coalescía los `USER` consecutivos (varios
   emisores en un solo mensaje, con el `timestamp` del primero) y recién
   DESPUÉS prefijaba. El resto de las líneas perdía su hora.

**El cambio**: `prepend_timestamps` dejó de tocar `ASSISTANT`; la línea de
tiempo ya la dan los turnos del usuario. En `assemble_turn_messages` el
prefijo pasó a aplicarse ANTES de coalescer, así que cada línea del bloque
conservó la suya:
`[2026-10-04 10:00:00 CEST] @juan (Juan) said: hola`. El formato con
corchetes no cambió: es la convención de los logs de chat y el modelo la
reconoce como metadato. Nada de esto se persiste; el prefijo se arma al
construir el prompt, desde `Message.timestamp`.

**Invariante**: NUNCA mostrarle al modelo, en sus PROPIOS mensajes, un
metadato que no querés que reproduzca. Lo que ve en su rol lo aprende como
su forma de hablar. Y NUNCA aplicar una transformación por mensaje después
de coalescer: el coalescido conserva un solo valor por bloque.

---

### `rotulo-del-emisor-en-grupos`

**La decisión (2026-10-04)**: en grupos, cada mensaje humano se persistía en
`history.db` con el username pelado (`usuario_ejemplo said: ...`). El LLM no
sabía que esa persona se llamaba Juan, así que cuando otro participante decía
"Juan" no podía (o le costaba) saber a quién se referían. Los bots tenían el
mismo problema por el broadcast: su `assistant_response` se persistía como
`<agent_id> said: ...`, y un agente puede tener un username raro y jugar otro
rol en el grupo.

**El cambio**: un solo rótulo para todo emisor de grupo,
`format_sender()` en `inaki/channels/telegram/message_mapper.py`:

- username + nombre → `@usuario_ejemplo (Juan Pérez) said: ...`
- solo username → `@usuario_ejemplo said: ...`
- solo nombre (el username es opcional en Telegram) → `Juan Pérez said: ...`

El handle va primero porque es el ancla única y no se puede falsificar, y
coincide con cómo aparecen las menciones en el texto. El nombre visible es texto
libre que controla el usuario, así que se sanea: se le quitan los paréntesis,
los saltos de línea y los caracteres de control, y se trunca a 64. Sin eso, un
nombre como `Juan) said: ...\n@admin (` fabricaba un turno falso en el historial.
`extract_sender_name()` lo aplica a todo lo que rotula a un humano: `said:`,
`reply to` (la cita pasó de `(...)` a `[...]` porque el paréntesis ahora es del
nombre), `sent:`, `(foto):`, `(audio):` y el `sender` del broadcast.

Para los bots, `BroadcastEgress.fijar_identidad()` recibe el rótulo del propio
bot, sacado del mismo `get_me()` del arranque (`GroupFlow.resolve_bot_username`
pasó a devolver el `User`). Toda `assistant_response` viaja con ese `sender`, y
el ingress y el buffer lo usan con fallback al `agent_id`. Un emisor de versión
vieja manda `sender` vacío y se sigue rotulando por `agent_id`: no hubo cambio
de wire format.

**Sin migración**: las filas existentes conservaron el formato anterior. El LLM
lee las dos formas sin problema.

**Invariante**: NUNCA embeber en el historial un campo de identidad que controla
el usuario sin sanearlo. Un nombre visible no es un username: puede traer
paréntesis, saltos de línea o un `said:` propio.

---

### `knowledge-token-budget-retirado`

**El disparador (2026-09-28)**: tras arrancar, el daemon de la Pi logueó
`[knowledge] presupuesto de tokens superado (total_estimado=6356 threshold=4000
chunks_tokens=0 digest_tokens=255 skills_tokens=6101)`. Al investigarlo, el
umbral resultó no servir para nada:

- **Solo avisaba.** `warn_if_token_budget_exceeded` nunca recortaba nada (su
  docstring lo declaraba: "decisión V1: visibilidad sin poda"). No había acción
  asociada, ni para el sistema ni para el operador.
- **Medía una parte del contexto.** Sumaba chunks + digest + instrucciones de
  skills, con la heurística `len/4`. No contaba los schemas de tools, el
  historial ni el system prompt, que en un turno normal pesaban más.
- **Se etiquetaba mal.** El log decía `[knowledge]` y el campo vivía en
  `knowledge:`, pero en el caso real el 96% eran skills (6101 de 6356).
- **Se disparaba seguido.** Con `top_k: 3` más `sticky_ttl: 3`, varias skills de
  1.2k–2k tokens bastaban para pasar el umbral casi en cada turno: un WARNING
  recurrente que enseñaba a ignorar los WARNING.

**El cambio**: se retiraron `warn_if_token_budget_exceeded` del kernel, la
propiedad `token_budget_threshold` del port `IKnowledgeRetriever` y del
`KnowledgeOrchestrator`, y el campo `knowledge.token_budget_warn_threshold` del
schema. Como el bootstrap renderiza `global.yaml` desde los defaults del schema,
la clave podía estar en cualquier instalación, y con `extra="forbid"` quitarla del
schema sin más habría abortado el arranque (`config-limpieza-final`). La nueva
migración `migrate_knowledge_token_budget` la quitó de `global.yaml` al arrancar,
con el mismo patrón que `migrate_photos_debug`: idempotente, conservando el resto
del bloque y los comentarios, y con un WARNING que nombra el fichero.

En la misma sesión se borraron las skills de `treblo` y `fal_music` (las dos más
grandes de la instalación, ~2k y ~1.5k tokens). Sus tools siguieron registradas.

**Sin acción del operador.**

**Invariante**: NUNCA dejar un WARNING que no tiene acción asociada. Si nadie
puede hacer nada distinto al leerlo, no es un aviso: es ruido que entrena a
ignorar los avisos de verdad. Y una métrica que mide una parte del todo con el
nombre del todo miente dos veces.

---

### `agent-id-igual-al-fichero`

**El bug (2026-09-28)**: al arrancar en la Pi, el daemon logueó tres WARNING con
traceback de `AgentNotFoundError` desde la tool `config` ("No existe
agents/experto_b.yaml ni agents/sub-agents/experto_b.yaml"),
y aun así arrancó. Los tres sub-agentes existían, pero con un `id:` distinto del
nombre de su fichero:

| Fichero | `id:` declarado |
|---|---|
| `sub-agents/fichero_a.yaml` | `consultor_a` |
| `sub-agents/fichero_b.yaml` | `experto_b` |
| `sub-agents/fichero_c.yaml` | `experto_c` |

El `AgentRegistry` indexaba por el nombre del fichero (`_agents`,
`_sub_agent_ids`, `_sub_agent_raw`), y el resto del arranque identificaba al
agente por `cfg.id`. El WARNING de la tool `config` era solo el síntoma visible.
Lo grave estaba por detrás:

- **La delegación a esos sub-agentes estaba rota.** La tool `delegate` anunciaba
  `experto_b` como target (sale de `cfg.id`), pero
  `get_sub_agent_raw("experto_b")` devolvía `None`. La delegación
  fallaba recién cuando el modelo la intentaba.
- **Se cableaban como agentes regulares.** Los borradores de `assembly.py` se
  indexaban por `cfg.id`, así que `registry.is_sub_agent(cfg.id)` daba `False`.
  Los tres recibían el wiring de delegación, scheduler, broadcast y tools de
  Telegram como si fueran agentes principales.

**El cambio**: `load_agent_config` pasó a abortar con `ConfigError` cuando el
`id:` del YAML no coincide con el nombre del fichero. Vale para agentes y
sub-agentes. El mensaje nombra el fichero y los dos ids, y dice las dos formas de
arreglarlo. Es el mismo criterio que `config-falla-ruidoso`: el daemon arrancaba
"sano" con la delegación rota.

**Acción del operador**: antes de desplegar, alinear cada fichero con su `id:`.
Lo más simple es renombrar el fichero, como en la instalación del bug:

```bash
cd ~/.inaki/agents/sub-agents && mv fichero_a.yaml consultor_a.yaml && mv fichero_b.yaml experto_b.yaml && mv fichero_c.yaml experto_c.yaml
```

La otra opción es cambiar el `id:`. Conviene cambiarlo si algún
`delegation.allowed_targets` o `memories.*.agent_id` ya referenciaba el nombre
del fichero. Sin la corrección, el daemon no arranca y el error nombra el
fichero.

**Sin migración de DB.** Los recuerdos e historial de esos sub-agentes (si los
hubiera) quedaron bajo `cfg.id`, que no cambia al renombrar el fichero.

**Invariante**: NUNCA dejar que un agente tenga dos identidades. Si el registry
indexa por una clave y el wiring por otra, cada lookup que cruza las dos falla en
silencio y lejos de la causa. La identidad se valida UNA vez, al cargar.

---

### `bg-stuck-task`

**El bug (2026-09-28)**: Iñaki delegó una tarea en background y seis horas
después el `bg-2` seguía figurando como `running` en su system prompt, sin forma
de cerrarlo. El hijo no estaba colgado: había terminado. Lo que falló fueron los
tres intentos de `dispatch()` del resultado al padre. El FIX silent-death de
`background-delegation` dejaba la task viva a propósito para no perderla, pero
con el mismo `status: running` que una task trabajando. El padre veía una
delegación "en curso" que jamás iba a terminar, y el resultado del hijo vivía en
una variable local de `_run_task` que se perdió con el fallo. El log de producción
solo tenía la línea ERROR final: el motivo de cada intento se había logueado como
WARNING sin el tipo de excepción y sin traceback.

**El cambio**:

- `BackgroundTask.status` sumó `delivering` (el hijo terminó y su resultado se
  está entregando) y `delivery_failed` (la entrega agotó los reintentos). En
  `delivery_failed` la task guarda `result` (el `[bg-N] ...` completo) y `error`
  (tipo y mensaje del último intento). El snapshot muestra el error y la
  sección in-flight del prompt explica cómo recuperarlo.
- El port `IBackgroundDelegationQueue` sumó `cancel(task_id, caller_agent_id)`.
  Con `queued`/`running` corta la task: el adapter guarda el `asyncio.Task` de
  cada delegación, que antes se descartaba. Con `delivery_failed` la descarta y
  devuelve el resultado guardado. Con `delivering` se niega, porque cortaría el
  turno del padre a mitad. Una task de otro caller responde `not_found`.
- Tool nueva `background_tasks` (`list` / `cancel`), registrada junto a
  `delegate`. Por el gateway admin también la usa el operador
  (`inaki tool background_tasks`). El hijo efímero no la ve: el one-shot la
  excluye igual que a `delegate`.
- El log final de una entrega fallida pasó a incluir el error y el traceback.
  Cada WARNING de intento nombra el tipo de la excepción.
- `stop()` pasó a cancelar también las delegaciones lanzadas, no solo el consumer.

**Sin migración de DB ni de config.** La cola sigue siendo 100% in-memory.

*Cerrado después:* la cola dejó de ser 100% in-memory en [`bg-delegation-transcript`](#bg-delegation-transcript) (store SQLite, `inspect`, ids `bg-1000+`).

**Invariante**: NUNCA presentar como "en curso" una task cuyo hijo ya terminó.
Un estado que miente es peor que ninguno: el agente espera, no avisa y no puede
actuar. Y NUNCA dejar el único ejemplar de un resultado en una variable local
de un camino que puede fallar.

---

### `anthropic-api-actual`

**Contexto (2026-09-27).** El provider `anthropic` (`inaki/llm/anthropic.py`) se
había escrito contra el contrato de la Messages API de la generación Claude 4.x
temprana, y los tests lo validaban con httpx mockeado. Al auditarlo antes de
usarlo en serio aparecieron tres incompatibilidades con los modelos vigentes
(Opus 4.7 en adelante, Sonnet 5, Opus 5, Opus 5.5, Fable), y los 28 tests seguían
en verde porque afirmaban la forma del payload, no lo que la API acepta:

1. Mandaba siempre `temperature` (default del schema: `0.7`). Esos modelos
   devuelven 400 ante cualquier `temperature`/`top_p`/`top_k` que no sea el
   default: fallaba **toda** request.
2. El thinking iba como `{"type": "enabled", "budget_tokens": N}`, que esos
   modelos también rechazan con 400.
3. El diseño "thinking solo sin tools" asumía que omitir `thinking` apagaba el
   razonamiento. En Sonnet 5 / Opus 5 / Opus 5.5 omitirlo corre *adaptive*
   igual, y en Opus 5.5 / Fable ni siquiera se puede apagar. El adapter
   descartaba los bloques `thinking` firmados, y la API exige recibirlos de
   vuelta, sin cambios, en el assistant cuyo `tool_use` espera resultado.

**Cambio.**

- `temperature` no se manda nunca desde el provider `anthropic`. Se descartó
  detectar la familia por el nombre del modelo: ese mapeo caduca con cada
  lanzamiento.
- `reasoning_effort` se manda como `output_config.effort`; salvo `low`, activa
  `thinking: {"type": "adaptive", "display": "summarized"}`. Un valor fuera de
  `low`/`medium`/`high`/`xhigh`/`max` aborta el arranque con `ConfigError`.
- `Message` y `LLMResponse` sumaron `provider_content`: un blob **opaco** para el
  kernel, con el mismo ciclo de vida que `thinking` (vive en los
  `working_messages` del turno en vuelo, nunca se persiste). El adapter guarda
  ahí el contenido saneado del assistant y lo reenvía literal en la siguiente
  iteración del tool loop.
- El blob lleva una huella de `system` + `tools`. Con *preserved thinking*
  (Opus 5.5 / Fable 5.1, obligatorio para cuentas creadas desde el 2026-08-31),
  un thinking reenviado tras un cambio de `tools` es un 400, y el page-in y el
  re-routing in-flight agrandan `tools` a mitad de turno. Si la huella no
  coincide, el assistant se reenvía sin sus bloques thinking.
- Una request sin `tools` (wrap-up del kill-switch, fallback tras
  `max_iterations`, turno sin tools ruteadas) aplana los `tool_use`/`tool_result`
  del historial a texto.
- Ya no se emiten bloques de texto vacíos, se antepone un `user` si la ventana
  arranca en `assistant`, y `stop_reason` dejó de ignorarse: `refusal` y
  `model_context_window_exceeded` levantan `LLMError`, y `max_tokens` también
  cuando corta un `tool_use` (su input puede venir truncado); con texto solo, es
  un WARNING.

**Invariante.** NUNCA dar por bueno un adapter de provider remoto porque sus
tests mockeados pasan: el mock valida la forma que el código arma, no la que el
API acepta. Y NUNCA descartar en el adapter un bloque que el provider exige
recibir de vuelta: si el dominio no lo modela, viaja opaco en `provider_content`.

---

### `memory-tool-unificada`

**Contexto (2026-09-19).** La memoria a largo plazo se gestionaba con tres tools separadas
(`search_memory`, `delete_memory`, `update_memory`, nacidas de la nota
`memory-management-tools`) y ninguna para CREAR: el único camino para agregar
un recuerdo era el extractor nocturno (`ConsolidateMemoryUseCase`), que corría
horas después de la conversación que lo originó. Las tres tools se registraban
SIEMPRE, sin gate — la convención del repo para una capacidad con varias
operaciones (una tool con discriminador `operation`, como `scheduler` o
`knowledge_admin`) no se aplicaba a memoria. El digest markdown lo renderizaba
una única función privada dentro del consolidador (`_render_digest`), así que
un segundo escritor no tenía de dónde reusar el formato. La política de qué
vale la pena guardar (bloque SAVE/NEVER) vivía hardcodeada dentro del prompt
del extractor, sin otro consumidor.

**Cambio.** Las tres tools se reemplazan por una única tool `memory`
(`inaki/memory/tools/memory_tool.py`) con discriminador `operation`: `search`,
`list` (recuerdos recientes del scope actual del turno, con ids), `update`,
`delete` — siempre disponibles — y `create`, solo si
`memories.capture.enabled` (nueva sub-sección, sibling de `consolidation` y
`reconciliation`, default `true`). `create` permite guardar un recuerdo EN VIVO,
en el momento en que la conversación lo revela, sin esperar al extractor
nocturno. Para no duplicar contra el extractor, `create` deduplica por
similitud (`search_with_scores` contra el embedding recién calculado,
`capture.dedup_similarity` default `0.80`) y filtra el resultado a mano: el
único candidato a fusión es el primer vecino cuyo `agent_id` coincide con el
propio, porque `search_with_scores` no filtra por agente ni scope — el vecino
mejor rankeado puede ser de OTRO agente o un recuerdo "global"
(`agent_id=None`). El resultado siempre dice qué pasó (`created id=…` o
`merged into id=…`), nunca en silencio. El digest markdown pasa a tener un solo
renderer (`DigestWriter`, `inaki/memory/use_cases/digest.py`), compartido por
`ConsolidateMemoryUseCase` y por `create`/`update`/`delete` de la tool. La
política SAVE/NEVER pasa a `MEMORY_POLICY`
(`inaki/memory/policy.py`), consumida por el extractor Y por la `description`
de `create` — un solo lugar para cambiar el criterio. El extractor nocturno
sigue como red de seguridad y ahora sabe no re-extraer lo que ya se guardó en
vivo (visible en la conversación como tool calls `memory` con
`operation: "create"`). `memory` se pinnea (`tools.pinned`) cuando
`memories.capture.enabled` — mismo argumento que sostiene a `delegate` en el
pin default: es una tool que el LLM elige por razonamiento ("esto vale la pena
guardarlo"), no por el wording del usuario, así que el routing semántico solo
la traería si el usuario habla explícitamente de guardar memoria. Los sub-agentes nacieron con `memories.capture.enabled: false` en `SUBAGENT_DEFAULTS`, por el mismo principio que ya apagaba sus jobs de memoria: un one-shot no persiste memoria por su cuenta. En particular el sub-agente extractor, que sin `tools.allowed` ve todas sus tools, no debía tener un `create` a mano cuando se le pide JSON — habría guardado bajo su propio `agent_id`, invisible para el agente dueño de la conversación.

**Acción del operador.** Ninguna migración de DB ni de YAML: `memories.capture`
nace con default `true` y no reescribe filas existentes. Si un YAML propio
nombraba `search_memory`, `delete_memory` o `update_memory` en
`tools.allowed`/`tools.pinned` (del agente o de un sub-agente), renombrar a
`memory` — el nombre viejo se filtra en silencio como sticky de un nombre
desconocido (`_turn_pipeline`), no rompe el arranque, pero la capacidad deja de
estar donde se la busca. Un sub-agente con `tools.allowed` que quiera memoria
debe listar `memory` (los nombres viejos ya no existen).

**Invariante que dejó.** **NUNCA** fusionar o deduplicar recuerdos contra
`search_with_scores` sin filtrar por `agent_id`: el fichero de memoria es
COMPARTIDO entre agentes (aislamiento por columna, no por fichero) y el vecino
mejor rankeado puede pertenecer a otro agente.

### `delegation-limites-per-agente`

**Contexto (2026-09-13).** Al fijar `delegation.timeout_seconds` en `global.yaml`
—su único lugar válido según el schema— el daemon no arrancó: `AgentDelegationConfig:
clave(s) desconocida(s): 'timeout_seconds'`, culpando al fichero de un agente que
no declaraba nada de delegación. Hasta entonces nadie lo había visto porque el
`global.yaml` generado trae ese bloque comentado.

**El agujero.** Dos bloques distintos compartían la clave `delegation`:
`DelegationConfig` en el global (`max_iterations_per_sub`, `timeout_seconds`) y
`AgentDelegationConfig` en el agente (`enabled`, `allowed_targets`).
`load_agent_config` mergea el dict crudo del global ENTERO sobre el del agente, así
que los presupuestos del global caían dentro del bloque del agente, que no los
declaraba, y la carga abortaba. Un valor legítimo en el global rompía a todos los
agentes a la vez.

**Cambio.** Los presupuestos pasaron a ser per-agente con default global, igual
que `tools.tool_call_max_iterations`: `AgentDelegationConfig` hereda de
`DelegationConfig`, así que el merge que antes rompía pasó a ser la herencia. Manda
el valor del agente que DELEGA. Dos consecuencias de wiring:

1. `build_delegate_tool` recibe el `delegation` del caller en vez del
   `GlobalConfig`.
2. La cola de background es UNA para todo el arnés y recibía los límites al
   construirse. Cambiar solo la tool dejaba el camino por defecto (`wait=false`)
   corriendo con el global. `IBackgroundDelegationQueue.enqueue` y
   `BackgroundTask` pasaron a llevar `max_iterations` y `timeout_seconds` por task.

Declarar un presupuesto en `agents/sub-agents/*.yaml` aborta la carga con un error
que nombra el campo y dónde va (`_check_presupuestos_de_delegacion_en_sub`): el sub
no delega, ahí no tendría efecto. Se descartó avisar con `WARNING` e ignorar el
valor por `config-falla-ruidoso`. No rompió instalaciones: antes esa clave en un
sub ya abortaba, como clave desconocida.

**Invariante que dejó.** **NUNCA** leer de `GlobalConfig` un valor que el agente
pueda pisar: se lee de la config del agente, que ya trae el default mergeado. Y
**NUNCA** fijarle a un recurso harness-global (la cola) una política que depende
de quién lo usa: esa política viaja con cada pedido.

---

### `rate-limit-por-intervenciones`

**Contexto (2026-09-12).** Dos agentes en `behavior: autonomous` se turnaron más
de diez minutos en un grupo, sin un solo humano en el medio. La config de
producción (anacleto `rate_limiter: 2` / `rate_limiter_window: 200`, inaki `2`/`60`)
tenía el limiter puesto y activo: el limiter no estaba roto, estaba midiendo otra
cosa.

**El agujero.** `FixedWindowRateLimiter` era una **ventana fija de pared**: el
contador arrancaba con el primer mensaje que llegaba y volvía a 1 a los
`rate_limiter_window` segundos, sin que hablara nadie. El ciclo bot-a-bot
(`min_delay_response`…`max_delay_response` + turno LLM + red) rondaba los 70s, o
sea del mismo orden que la ventana: cada intercambio caía en una ventana nueva y
el presupuesto se renovaba solo. La nota `broadcast-human-reset` ya había
nombrado el mecanismo sin verle el filo —"la ventana fija tapaba el hueco por
accidente"—: lo que tapaba por accidente en aquel caso, acá era el agujero
entero. Una simulación con el limiter real y esa config daba 10 breaches y la
conversación seguía; el ciclo lo marcaba el loop, y un loop que se autoregula el
ritmo siempre le gana a una ventana de pared.

Segundo desfasaje, más chico: el contador se consumía por **mensaje entrante**,
no por respuesta emitida. Un turno que terminaba en `__SKIP__` —el freno sano del
modo autónomo— gastaba presupuesto igual, y N mensajes coalescidos en un flush
gastaban N.

**Cambio.** La política pasó a contar **intervenciones consecutivas sin humano**.
`GroupRateLimit` (que ya era el único estado mutable en runtime del bot) absorbió
el mecanismo y `FixedWindowRateLimiter` desapareció: `record_response` cuenta lo
que el agente EMITE (`TurnRunner.run_group` pasó a devolver `bool`: `False` para
batch vacío, `__SKIP__` o error), y al llegar a `rate_limiter` dispara un cooldown
de `rate_limiter_window` **contado desde esa última intervención**, no desde el
primer mensaje de una ventana. El gate (`cooldown()`) no tiene efectos: preguntar
no gasta. Los dos re-armados: un humano por cualquiera de los dos transportes
(inmediato, el de `broadcast-human-reset`) o el vencimiento del cooldown. Los
nombres de config no cambiaron —`rate_limiter` y `rate_limiter_window` siguen
siendo los mismos campos— pero su **significado** sí: de "mensajes por ventana" a
"respuestas seguidas" y "cooldown". El log `broadcast.trigger.skip.rate_limited`
pasó a `broadcast.trigger.skip.cooldown`.

**Invariante que dejó.** **NUNCA** expresar "no hablen solos" como una ventana de
pared: en un loop bot-a-bot el reloj lo controla el propio loop, así que la
ventana se le sincroniza y el presupuesto se renueva justo a tiempo para el
turno siguiente. Lo que hay que acotar son las intervenciones **consecutivas**, y
el único reset barato que no miente es el que exige una señal externa (un humano).
Y **NUNCA** cobrarle presupuesto a un silencio: si el modelo eligió `__SKIP__`,
gastar cupo por eso castiga exactamente la conducta que se quiere premiar.

---

### `kernel-plano`

**Contexto (2026-09-10, fase 12b del refactor modular).** El kernel arrastraba la
estructura de `core/`: `domain/{entities,value_objects,services}`, `ports/{inbound,outbound}`
y `use_cases/`. Tres niveles para 4.900 líneas, con `ports/inbound/agent_port.py` muerto,
`domain/utils/` vacío y los ocho `__init__.py` vacíos (nadie re-exportaba: todo se importaba
por módulo, con rutas de cinco segmentos).

**Cambio.** Se quita UN nivel, no tres: `inaki/kernel/domain/` (entidades, VOs y servicios
en un solo nivel), `inaki/kernel/ports/` (los catorce ports, sin `inbound`/`outbound`) y el
turno en la raíz del paquete (`run_agent`, `run_agent_one_shot`, `conversation_history`,
`turn_dispatch` y sus privados). `git mv` para conservar la historia; 475 reemplazos de
import en 179 ficheros; `agent_port.py` y `domain/utils/` borrados.

| Antes | Después |
|---|---|
| `inaki.kernel.domain.value_objects.X` / `.entities.X` / `.services.X` | `inaki.kernel.domain.X` |
| `inaki.kernel.ports.outbound.X` | `inaki.kernel.ports.X` |
| `inaki.kernel.use_cases.X` | `inaki.kernel.X` |

No se aplanó del todo (cuarenta ficheros sueltos): la distinción `domain` / `ports` / turno es
la que usan los docs y la ley ("un módulo conoce el kernel, sus ports"); lo que sobraba era el
nivel de abajo.

**Comportamiento observable.** Ninguno. Las extensiones no se enteran: su contrato es la
fachada `inaki.tools`, no el kernel.

**Invariante que dejó.** **NUNCA** un subpaquete por "tipo de cosa" (`value_objects/`,
`entities/`) dentro de un módulo: se agrupa por lo que el módulo ES (dominio, ports, turno),
y un nivel más solo cuando hay ficheros suficientes como para que el nombre del directorio
diga algo que el nombre del fichero no dice.

---

### `refactor-modular`

**Contexto (2026-09-08 → 2026-09-10).** Trece fases, veinte PRs (#40 a #59), un objetivo: que
el árbol diga qué hace el sistema. Antes, `core/` + `adapters/` + `infrastructure/` +
`container.py` (un dios de 1.500 líneas) + un setup TUI de 5.000 líneas que peleaba con la
semántica de merge. Después, un **monolito modular** bajo `inaki/`: kernel + un paquete por
feature (cada uno con su `wiring.py`) + un paquete por canal + un composition root que solo
decide el orden. La ley de dependencias dejó de ser un test con listas de deuda y pasó a ser
quince contratos de `import-linter`.

Esta nota es el índice. Cada fase dejó su nota con el porqué, el cambio, lo observable y la
invariante; leé la de la zona que vas a tocar.

| Fase | PR | Qué pasó | Nota |
|---|---|---|---|
| 0 | #40 | Red de seguridad: golden paths, contratos de broadcast, `lint-imports` | *(sin nota: sin cambios de comportamiento)* |
| 1 | #41 | Nacen `inaki/shared` (primitivas sin dependencias) e `inaki/observability` (un solo stack de logging, modo debug, trazas de turno) | `observabilidad-un-solo-stack` |
| 2 | #42 | Nace `inaki/config` (schema por secciones, loader, merge, home); el setup TUI se retira | `modulo-config-y-retiro-del-tui` |
| 3 | #43 | Contrato de canal en el kernel (`IChannel` + `IChannelOutbound`); un solo egress | `egress-unico` |
| 4 | #44 | Nace `inaki/channels/telegram` con el broadcast adentro; registro de canales en config | `canal-telegram-vertical` |
| 5 | #45 | `inaki/channels/{rest,cli}`, `inaki/cli` (un módulo por comando), `inaki/app` | `composition-root-y-canales-rest-cli` |
| 6 | #46 | Nace `inaki/perception` (fotos, caras, escena, transcripción como use case) | `modulo-perception` |
| 7a | #47 | Nacen `inaki/embedding`, `inaki/memory`, `inaki/knowledge`, `inaki/skills` | `modulos-embedding-memory-knowledge-skills` |
| 7b | #49 | Nacen `inaki/tools`, `inaki/llm`, `inaki/extensions`; `ext_dirs` anclado al home | `modulos-tools-llm-extensions` |
| 8 | #50 | Nacen `inaki/scheduler` (tier entero) e `inaki/agents`; `adapters/` desaparece | `modulos-scheduler-y-agents` |
| 9a | #51 | `core/` pasa a `inaki/kernel`; las factories a `wiring.py`; `infrastructure/` desaparece | `kernel-y-fachada-de-tools` |
| 9b | #52 | Cada módulo se ensambla en su `wiring.py`; `container.py` queda fino | `wiring-por-modulo` |
| 9c | #53 | `container.py` desaparece; `inaki/app/assembly.py` entrega runtimes tipados e inmutables | `runtimes-tipados` |
| 10 | #54 | El kernel corre el turno: `ConversationHistory`, thinking como capacidad del outbound, debug de fotos → trazas | `kernel-limpio` |
| 4b | #55 | `TelegramBot` deja los mixins y compone colaboradores con constructor explícito | `telegram-composicion` |
| 11a | #56 | `inaki init`, `inaki service install`, descarga del modelo, `insightface` como extra | `instalacion-como-producto` |
| 11b | #57 | `inaki config web`: la config efectiva con origen, editable por capa y validada | `config-web` |
| 11c | #58 | La UI crea y borra agentes y providers, con guards para lo que el loader no vigila | `agentes-y-providers-web` |
| 12a | #59 | Documentación y reglas reescritas sobre el layout nuevo (esta nota) | `refactor-modular` |
| 12b | #60 | `inaki/kernel` pierde un nivel: `domain/` y `ports/` planos, el turno en la raíz | `kernel-plano` |

*Cerrado después (2026-09-11, PR #62):* `main.py` se retiró una vez que la unidad
generada por `inaki service install` quedó corriendo en la Pi. No queda nada abierto del plan.

**Invariante que dejó.** La que subyace a todas las demás: **el árbol es la arquitectura**.
Un módulo nuevo es un paquete bajo `inaki/` con su `wiring.py` y su contrato en
`pyproject.toml`; una capacidad nueva es un use case + una tool; un canal nuevo es un paquete
bajo `inaki/channels/`. Si para agregar algo hay que tocar el composition root en más de un
sitio, o importar algo que la ley prohíbe, el diseño está mal — no la ley.

---

### `agentes-y-providers-web`

**Contexto (2026-09-10, fase 11c del refactor modular).** La UI de config (`config-web`)
editaba campos pero no creaba ni borraba nada. Los use cases del TUI retirado
(`CreateAgent`, `DeleteAgent`, `UpsertProvider`, `DeleteProvider`) seguían vivos, pero
escribían y borraban sin validar ni deshacer. Y dos referencias que el loader NO vigila
revientan recién al ensamblar: `app.default_agent` apuntando a un agente que ya no
existe, y `llm.provider` (o `embedding`, `transcription`, `memories.llm`) apuntando a
una entrada borrada de `providers`.

**Cambio.**

- La política "escribir, validar, deshacer" sale de `ApplyConfigChangesUseCase` a un
  helper único, `escritura_validada` (`apply_changes.py`): snapshot de la capa, mutación,
  loader; si rechaza, restaura el snapshot o BORRA lo que acaba de nacer.
- `ManageAgentsUseCase` (`manage_agents.py`): `crear` y `borrar` envuelven los use cases
  existentes en la escritura validada. Guard: no se borra el `app.default_agent`.
- `ManageProvidersUseCase` (`manage_providers.py`): `listar` (sin credenciales),
  `guardar`, `borrar`. Guard: no se borra un provider referenciado en global ni en
  ninguna capa de agente; el error nombra `capa:path`.
- Router: `POST/DELETE /admin/config/agents`, `GET/PUT/DELETE /admin/config/providers`.
  Front: panel "＋ agente" (salta a la capa del agente creado), "borrar agente" con
  confirmación que avisa que los datos quedan, y panel de providers en la vista global.

**Comportamiento observable.** Endpoints y controles nuevos. Borrar un agente borra
SOLO su YAML: historial, memoria y `users/` no se tocan (lo que el use case ya prometía).

**Invariante que dejó.** **NUNCA** un carril de escritura de config fuera de
`escritura_validada`: crear, editar y borrar pasan por el mismo snapshot → loader →
rollback. Y una referencia que el loader no vigila se vigila en el use case que la
puede romper, con un error que nombra quién la usa — nunca se deja para que reviente
al ensamblar.

---

### `config-web`

**Contexto (2026-09-10, fase 11b del refactor modular).** El setup TUI se retiró en
2026-09 (`modulo-config-y-retiro-del-tui`) con una regla: la interfaz de config que lo
reemplace se construye sobre la config EFECTIVA con origen, no sobre los ficheros
crudos (`config-show-effective`). ``ShowEffectiveConfigUseCase`` ya daba esa vista,
``Update{Global,Agent}LayerUseCase`` ya editaban por capa con tri-estado, y el admin
server ya tenía auth. Faltaban el pegamento, la validación al escribir y el front.

**Cambio.**

- ``introspection.campos_del_schema()``: por path, tipo, docstring, default y si es
  secreto — del MISMO schema que genera `config-reference.md`, así que la ayuda de la UI
  es la del doc por construcción. Los dicts indexados por el operador (`providers`,
  `channels.<canal>`) van con comodín.
- ``ApplyConfigChangesUseCase`` (`inaki/config/use_cases/apply_changes.py`): capa +
  cambios por path + paths a HEREDAR (tri-estado `INHERIT`). Aplica con los use cases de
  edición por capa y **valida con un callable inyectado** que el wiring arma con el loader
  del arranque (`load_global_config` + `AgentRegistry`). Si rechaza, restaura el snapshot
  de la capa y devuelve el mensaje accionable: en disco nunca queda algo que no arranca.
- Router `/admin/config` (`inaki/channels/rest/routers/config.py`): `agents`, `effective`,
  `layer` (PUT) y `ui`. UN router, dos modos: montado en el admin server del daemon con
  `X-Admin-Key` (la página la pide una vez y la guarda en el navegador; tras guardar
  ofrece `POST /admin/reload`), o servido solo por `inaki config web` en loopback, que
  anula la auth con `dependency_overrides` (mismo nivel de confianza que editar el YAML a
  mano). Lo que el router consume lo arma `build_config_web` en `inaki/config/wiring.py`.
- Front: un HTML en el paquete (`inaki/channels/rest/static/config.html`, package-data),
  vanilla JS, sin CDN ni build step. Capa, filtro, badge de origen, ayuda desplegable,
  inputs por tipo (bool, número, `Literal`, JSON para listas y dicts), secretos
  write-only, botón "heredar" en los overrides.

**Comportamiento observable.** Comando nuevo `inaki config web`; endpoints nuevos en el
admin server. Sin cambios en lo existente.

*Cerrado después (fase 12b, 2026-09-10):* el comando `inaki config web` nació en
`inaki/config/cli.py` importando el router de `inaki.channels.rest`, y eso rompió el
contrato "inaki/config solo conoce el kernel y shared" desde este PR hasta el #59. No se
atajó porque la verificación leía la última línea de `lint-imports` (vacía al fallar)
en vez de su exit code, y el pre-commit solo corre mypy. Un comando que MONTA un canal
es del composition root: vive en `inaki/cli/config_web.py` y se registra sobre
`config_app` desde `inaki/cli/__init__.py`. Mismo comando, misma UI.

**Invariante que dejó.** **NUNCA** escribir una capa de config sin validarla con el
loader del arranque en la misma operación, y **NUNCA** dejar escrita la capa si el
loader la rechaza: el rollback es parte del carril de escritura, no una cortesía de la
UI. Y la ayuda de un campo sale del schema (`campos_del_schema`), nunca de un texto
duplicado en el front.

---

### `instalacion-como-producto`

**Contexto (2026-09-10, fase 11a del refactor modular).** Instalar Inaki era clonar
el repo, crear un venv, `pip install -e .`, escribir los YAML a mano, bajar el modelo
de embeddings de HuggingFace a mano, y correr `sudo bash systemd/install.sh`, que
asumía `<repo>/.venv` y arrancaba `python main.py daemon`. Nada de eso servía para
`pipx`. Además, `tokenizers` (que `e5_onnx` importa en runtime) NO estaba declarado
como dependencia: en el entorno de desarrollo lo traía otro paquete, y una
instalación limpia habría fallado en el primer embedding.

**Cambio.**

- **`inaki init`** (`inaki/cli/init.py`): wizard secuencial (provider LLM y credencial,
  modelo, primer agente, Telegram opcional, descarga del modelo). Escribe por los
  use cases de config que el TUI retirado dejó huérfanos (`UpsertProvider`,
  `UpdateGlobalLayer`, `CreateAgent`) y valida al final con el MISMO loader del
  arranque. Idempotente: pregunta antes de pisar una credencial o crear otro agente.
- **`inaki service install|uninstall`** (`inaki/cli/service.py`): la unidad systemd se
  renderiza desde una plantilla DENTRO del paquete con la ruta absoluta del `inaki`
  que corre el comando (venv del repo o pipx), el usuario que invocó `sudo` y
  `Environment=INAKI_HOME=<home>`. Sin root escribe `<home>/inaki.service` y dicta
  los tres `sudo`; con root instala, habilita y arranca. `systemd/install.sh` y
  `systemd/inaki.service` desaparecen.
- **Descarga del modelo** (`inaki/embedding/download.py`): `model.onnx` +
  `tokenizer.json` de `intfloat/multilingual-e5-small` a `embedding.model_dirname`,
  a un `.part` que se renombra al terminar; idempotente.
- **Packaging**: `tokenizers` pasa a dependencia declarada; `insightface` pasa al
  extra opcional `faces` (compila en ARM y una instalación sin fotos no tiene por qué
  pagarlo). Con `photos.enabled: true` y el extra ausente, `build_photos_singletons`
  lanza y el composition root arranca SIN fotos con un `ERROR` que nombra la
  capacidad muda y el `pip install 'inaki[faces]'` (`config-falla-ruidoso`: la única
  degradación legítima es la de una dependencia externa, y con nombre).

**Acción del operador.**

- **Instalaciones existentes con la unidad vieja** (`ExecStart=... python main.py daemon`):
  siguen arrancando — `main.py` se conserva como wrapper de compatibilidad justamente
  para que un `git pull` (o el `update.sh` que dispara un agente) no tumbe el daemon.
  Cuando convenga, `inaki service install` regenera la unidad con el console script; ahí
  `main.py` sobra.
- **Con fotos activas**: `pip install -e ".[faces]"` (o el extra en `pipx`). Si no, el
  daemon arranca sin fotos y lo dice en el log.
- **El symlink `/usr/local/bin/inaki`** ya no se crea por default: `--link-cli` lo pide.
  El daemon no lo necesita (`ExecStart` absoluto) y la shell lo encuentra por pipx o el
  venv. Quien dependía de que el `shell_exec` del agente viera el CLI, lo pide con el flag.

*Cerrado después (2026-09-11, PR #62):* `main.py` se retiró; la unidad nueva ya corría en la
Pi. De paso, la instalación real en esa máquina destapó dos cosas que el README no decía: la vía
`pipx` exige un pipx moderno sobre Python 3.11+ (el de Debian 10 ni parsea el extra `[faces]` ni
puede correr Inaki), y en una máquina con el repo clonado el camino simple es un venv editable
dentro del repo. Las dos quedaron documentadas.

**Invariante que dejó.** **NUNCA** un script de instalación que asuma dónde está el
código o el intérprete: lo que arranca el daemon es el console script del entorno que
corre el instalador, con ruta absoluta. Y **NUNCA** una dependencia que "ya estaba":
si un módulo la importa, va en `pyproject.toml`.

---

### `telegram-composicion`

**Contexto (2026-09-10, fase 4b del refactor modular).** ``TelegramBot`` heredaba de
cuatro mixins (``commands``, ``media``, ``group_flow``, ``broadcast.mixin``) y cada
uno declaraba por anotaciones de clase el estado que "esperaba" que el bot hubiera
inicializado: 31 atributos en total, con cruces en todas direcciones. ``media``
llamaba a ``_run_pipeline`` (bot), ``_handle_group_message`` (group_flow) y
``_emit_event`` (broadcast); ``broadcast`` a ``_schedule_group_flush`` (group_flow);
``commands`` MUTABA ``_rate_limit_max``, que leían ``group_flow`` y ``broadcast``; y
``verificar_bot_username`` (bot) mutaba ``_bot_username``, que leía ``group_flow``.
Nada de eso lo veía un constructor: lo veía mypy si la anotación existía, y se
descubría en runtime si no.

**Cambio.** El bot pasa a ser un agregado que COMPONE colaboradores con constructor
explícito, cada uno recibiendo SOLO lo que usa, en orden de dependencia (grafo
acíclico): ``TelegramAuth`` (``auth.py``), ``Reactions`` (``reactions.py``),
``GroupRateLimit`` (``rate_limit.py``), ``TurnRunner`` (``turn.py``: ``run`` con update
y ``run_group`` para el flush, que antes eran ``_run_pipeline`` en el bot y
``_run_group_pipeline`` en group_flow), ``GroupFlow`` (``group_flow.py``),
``BroadcastIngress`` (``broadcast/ingress.py``, reemplaza a ``broadcast/mixin.py``),
``MediaHandlers`` (``media.py``) y ``SlashCommands`` (``commands.py``). Dos decisiones
que el diseño hizo visibles:

- El rate limit era CUATRO atributos sueltos (``_rate_limiter``, ``_rate_limit_max`` y
  los dos defaults) que un mixin escribía y otros dos leían, con ``if rate_limiter is
  not None`` repetido en tres sitios. Ahora es UN objeto (``GroupRateLimit``) con
  ``reset``/``check``/``set``/``restore_defaults``; sin limiter todo es no-op.
- ``bot_username`` lo muta la validación contra ``get_me()`` y lo lee la detección
  de menciones. Su ÚNICO consumidor es el flujo de grupos, así que la validación
  vive ahí (``GroupFlow.resolve_bot_username``), no en el bot.

``_emit_event`` desaparece: era un wrapper de una línea sobre ``BroadcastEgress.emit``.
La firma de ``TelegramBot(settings, ports, ...)`` NO cambia: el bot arma sus partes
adentro, así que ``wiring.py`` sigue igual. ``bot.py`` baja de 730 a 448 líneas.

**Comportamiento observable.** Ninguno. Los tests del bot se adaptaron
mecánicamente al nuevo path de cada colaborador (``bot._turns.run``,
``bot._groups.pending_tasks``, ``bot._rate_limit.max_count``…); ``TelegramAuth`` y
``GroupRateLimit`` ganan tests propios, que antes solo existían a través del bot.

**Invariante que dejó.** **NUNCA** un mixin con "contrato por anotaciones" (un
``_algo: Tipo`` declarado en la clase esperando que otro lo inicialice): lo que un
objeto necesita entra por su constructor. Si dos objetos comparten estado que uno
muta y otro lee, ese estado es un TERCER objeto que los dos reciben.

---

### `kernel-limpio`

**Contexto (2026-09-09, fase 10 del refactor modular).** Con todo lo demás ya
movido, el kernel: ``RunAgentUseCase`` con 930 líneas y 13 métodos públicos de
los que solo tres corrían el turno; un flag de canal (``thinking_indicator``)
viajando por tres constructores hasta el tool loop; un ``set_photo_debug_path``
que un canal seteaba "para el próximo ``execute()``" (estado mutable en el use
case, justo lo que la 9c erradicó) y que escribía en ``/tmp`` lo que la traza
``turn.prompt`` ya emite; y ``wire_user_timezone``, un setter que no llamaba
nadie.

**Cambio.**

- **``ConversationHistory``** (``inaki/kernel/conversation_history.py``):
  ``record_user_message``, ``record_photo_message``, ``record_assistant_message``,
  ``update_message_content``, ``get_history`` y ``clear_history`` salen de
  ``RunAgentUseCase``. Vive en el kernel (no en ``memory/``, como decía el plan)
  porque ``turn_dispatch`` lo consume. ``AgentRuntime`` y ``TelegramBotPorts``
  ganan ``history``; el store pasa a llamarse ``history_store`` en el runtime.
  ``RunAgentUseCase`` queda con ``execute``, ``inspect``, ``get_agent_info`` y
  los dos setters del ensamblado en dos pasadas.
- **El indicador de thinking es una capacidad del outbound.** ``IIntermediateSink``
  gana ``thinking()`` (no-op por defecto); el tool loop lo llama cuando
  ``llm.thinking_active``, sin flag; ``IChannelOutbound.shows_thinking`` declara
  la capacidad y ``OutboundIntermediateSink`` la honra. ``channels.thinking_indicator``
  no se mueve de la config: el ``wiring.py`` de Telegram se lo pasa a su outbound.
  El kernel pierde el parámetro en ``RunAgentUseCase``, ``RunAgentOneShotUseCase``
  y ``build_ephemeral_child``.
- **El debug de fotos muere a favor de las trazas.** ``set_photo_debug_path`` y
  ``write_debug_phase2`` (Phase 2, redundante con ``turn.prompt``) se borran; la
  Phase 1 de ``ProcessPhotoUseCase`` es ahora el evento ``photo.analysis`` del
  ``ITurnTracer`` (detecciones, matches con su top candidato, escena,
  ``text_context``), sin ficheros en ``/tmp``. ``ProcessPhotoResult.debug_path``
  y ``PhotosSettings.debug`` desaparecen.
- **BREAKING con migración automática: ``photos.debug`` se elimina del schema.**
  Como una clave desconocida aborta el arranque, ``migrate_photos_debug`` la
  quita de ``global.yaml`` al arrancar con un ``WARNING`` que dice qué usar
  (``inaki --debug daemon`` o ``app.debug: true``).

**Comportamiento observable.**

- ``"Thinking..."`` ya no se persiste en ``history.db``: al viajar por ``emit()``
  los wrappers que graban la narración lo guardaban, aunque el comentario
  dijera "no persiste". Ahora es un método aparte y de verdad es efímero.
- Sin ``/tmp/inaki.photo-debug.*.log``: el análisis de una foto está en
  ``<home>/debug/turns/<agente>.jsonl`` con el modo debug activo.

*Cerrado en el mismo PR (commit ``fix(kernel)``):* ``user.timezone`` no llegaba
al prompt. Las variables de fecha y hora del system prompt salían de
``AgentContext.timezone``, que solo seteaba ``wire_user_timezone``, y ese setter
no lo llamaba nadie: el kernel caía a la zona del sistema e ignoraba la config
(en la Pi coinciden, por eso nadie lo notó). Ahora ``RunAgentSettings.user_timezone``
llega desde el bloque global ``user`` vía ``inaki/app/settings.py`` y el setter
murió.

**Invariante que dejó.** **NUNCA** un flag de un canal en el kernel: el kernel
AVISA lo que pasa (``sink.thinking()``) y el canal decide qué mostrar. Y
**NUNCA** estado mutable en un use case que un canal setea "para el próximo
turno": lo que un turno necesita entra por ``execute()`` o por settings, y lo
que un operador quiere ver sale por el tracer.

---

### `runtimes-tipados`

**Contexto (2026-09-09, fase 9c del refactor modular).** Tras la 9b el container
era solo ORDEN: cinco pasadas implícitas en 15 métodos ``_build_*``/``_wire_*``
sobre un ``dict[str, AgentContainer]``, con flags ``_x_wired`` para no repetir,
y una bolsa de 14 atributos públicos que REST, el runner y el bot leían por
nombre, varios ``None`` "hasta que se wireen". Los tests construían containers
con ``__new__`` y leían sus privados.

**Cambio.**

- ``inaki/app/runtime.py``: ``AgentRuntime`` y ``HarnessRuntime``, dataclasses
  congeladas que se construyen UNA vez, al final, cuando todo existe. Un campo
  ``X | None`` significa "capacidad no configurada para este agente"
  (sub-agente, sin token, fotos apagadas), nunca "falta una pasada". Los nombres
  son los que ya consumían el bot (``FuentesDelBot``), REST y el dispatcher, así
  que los consumidores cambiaron lo mínimo (``_tools`` → ``tools``,
  ``scheduler_service`` → ``scheduler.service``, ``consolidate_all_agents`` →
  ``consolidate_all``).
- ``inaki/app/assembly.py``: ``ensamblar(global_config, registry, config_dir)``
  con las cinco pasadas como funciones nombradas y documentadas en el orden en
  que corren, cada una recibiendo lo de la anterior como PARÁMETROS: (0) estado
  compartido, (1) ``_construir_agente`` → ``_Borrador`` (privado y mutable, nunca
  sale del módulo), (2) harness, (3) ``_wire_*`` de cruce, (4) canales, (5)
  ``_congelar``. Las mutaciones legítimas (registrar una tool,
  ``set_background_queue``, ``set_extractor``) actúan sobre los objetos en la
  pasada 3; el runtime no las ve. Enlace tardío explícito (``_Registros``): el
  router, el dispatcher y las tools de Telegram reciben dicts vacíos que la
  pasada 5 rellena.
- ``container.py`` borrado. ``runner``, ``bootstrap``, REST (``AdminAgentRuntime`` /
  ``AdminHarness``) y el conftest dorado pasaron a los runtimes; el fixture
  dorado parchea las factories en el ``wiring.py`` de su módulo, donde viven.
- Tests: los 12 ficheros que construían containers con ``__new__`` se
  reescribieron contra lo que siempre quisieron probar: ``tests/app/
  test_assembly*.py`` (``ensamblar`` con LLM y embedding falsos: dos pasadas,
  builtins, inmutabilidad, enlace tardío, ciclo de vida; cada ``_wire_*`` sobre
  un borrador), ``tests/agents/test_wiring.py`` (hijo efímero y descubrimiento,
  puros), ``tests/agents/test_delegation_integration.py`` (los 15 escenarios
  e2e sobre borradores), y el resto contra el wiring que corresponde.

**Comportamiento observable.** Ninguno en el daemon: mismo orden de arranque,
mismos logs.

*Cerrado después (mismo PR, commit ``fix(rest)``):* ``POST /admin/scheduler/reload``
hacía ``await scheduler_service.invalidate()`` sobre un método SÍNCRONO: un
``TypeError`` y un 500 cada vez que el CLI (``inaki scheduler edit|enable|rm``)
notificaba al daemon tras una mutación; el test lo enmascaraba con ``AsyncMock``.
El handler llama ``invalidate()`` sin ``await`` y el test mockea con ``MagicMock``.

**Invariante que dejó.** **NUNCA** un runtime que se "rellena": lo que un
consumidor recibe del composition root está completo e inmutable, y un ``None``
en él es una decisión de config, no un estado intermedio. Si una pasada
necesita algo que todavía no existe, se declara un enlace tardío explícito
(un registro que se entrega vacío y se rellena al final), no un atributo
opcional que alguien tiene que acordarse de setear.

---

### `wiring-por-modulo`

**Contexto (2026-09-09, fase 9b del refactor modular).** `inaki/app/container.py`
tenía 2.203 líneas y 48 métodos: sabía cómo se arma un repo de memoria, cuándo
un LLM de memorias se comparte con el del agente, qué tools registra un agente
con token de Telegram, cómo se decide el rol del broadcast, qué adaptador de
escena corresponde a cada provider y con qué IDs se siembran las tareas builtin.
Agregar un módulo era tocar el dios; los tests del wiring construían el
container con ``__new__`` y leían sus privados.

**Cambio.** Cada módulo sabe ensamblarse a sí mismo en su `wiring.py`:

- `memory/wiring.py` (settings, repo, historial, `resolver_llm_de_memorias`,
  jobs de consolidación/reconciliación, tools, consolidate-all, sub-agentes),
  `knowledge/wiring.py` (fuentes en orden sobre UNA lista viva, orquestador,
  `manage_knowledge`, tools), `tools/wiring.py` (store del Tool Config Protocol,
  workspace, builtins), `config/wiring.py` (la tool `config`),
  `perception/wiring.py` (+ fotos: singletons del harness, `process_photo` y face
  tools por agente, describer de escena; voz), `scheduler/wiring.py` (dispatch
  ports, `SchedulerBundle`, tool, reconciliación de builtins recibiendo QUÉ
  reconciliar), `agents/wiring.py` (cola background, `build_ephemeral_child`,
  `delegate`, sección de descubrimiento), `channels/telegram/wiring.py` (los
  builders de settings y ports, broadcast + rate limiter, outbound, tools,
  repo de ficheros, `build_channel`). En el composition root: `app/settings.py`
  (config → VOs del kernel) y `app/extensions.py` (una extensión aporta a tres
  módulos, así que registrarla es del root).
- Cada `wiring.py` es el ÚNICO fichero de su módulo con permiso para importar
  `inaki.config` (y, dos de ellos, el `wiring.py` de `llm`): declarado como
  `ignore_imports` en su contrato. Es la única excepción a "nunca se resuelve
  una violación con ignore_imports", y está escrita como tal.
- `container.py` quedó en 1.139 líneas como orquestador fino con la MISMA
  superficie pública: canales, REST y runner no se tocaron. Se disuelve en la 9c.
- Tests: los del container que probaban lógica de un módulo apuntan ahora a su
  wiring (`tests/memory/test_wiring_llm.py`, `tests/channels/telegram/
  test_wiring_settings.py`), y nacen `tests/scheduler/test_wiring.py` y
  `tests/knowledge/test_wiring.py`.

**Comportamiento observable.** Ninguno: mismo orden de arranque, mismos logs.

**Invariante que dejó.** **NUNCA** instanciar un adapter, tool o repo de un
módulo fuera del `wiring.py` de ese módulo. Si el composition root "necesita"
construir algo de un módulo, el módulo expone un `build_*` y el root lo llama:
la flecha va del root al módulo, y el conocimiento de cómo se arma se queda
donde vive lo que se arma.

---

### `kernel-y-fachada-de-tools`

**Contexto (2026-09-09, fase 9a del refactor modular).** Tras la fase 8 quedaban
dos paquetes fuera del namespace: `core/` (el kernel) e `infrastructure/`
(`container.py` y las tres factories). Y el contrato de las extensiones apuntaba
a un path INTERNO del kernel: `from core.ports.outbound.tool_port import ITool,
ToolResult` en 16 manifests, más `IToolConfigStore` en otros 16. Cada mudanza
interna rompía a los terceros.

**Cambio.**

- `core/` → `inaki/kernel/`, misma estructura interna (`domain/`, `ports/`,
  `use_cases/`; aplanarlo es de la fase 10). Reescritura de imports en todo el
  árbol.
- Las factories pasaron a ser el `wiring.py` de su módulo (`inaki/llm/wiring.py`,
  `inaki/embedding/wiring.py`, `inaki/perception/wiring.py`): el único fichero de
  un módulo con permiso para importar `inaki.config`, declarado como
  `ignore_imports` en su contrato. Ahí está el borde config → módulo.
- `container.py` se mudó a `inaki/app/container.py` SIN tocarlo. Sigue siendo el
  dios, pero vive en el composition root, el único sitio donde uno es tolerable
  hasta que se disuelva (fase 9b). `infrastructure/` desapareció.
- **BREAKING para extensiones**: el contrato pasa a la fachada pública
  `from inaki.tools import ITool, ToolResult, IToolConfigStore` (también
  `IToolExecutor`). Los contratos siguen viviendo en el kernel, pero una
  extensión ya no sabe dónde: la próxima mudanza interna no la toca.
- `packages.find include = ["inaki*"]`; `root_packages = ["inaki"]`; contrato
  "el kernel no conoce ningún módulo salvo shared". De `test_architecture.py`
  sobrevive solo lo que `lint-imports` no expresa: el allowlist de terceros del
  kernel, como `tests/kernel/test_terceros_del_kernel.py` (ratchet
  `DEUDA_TERCEROS_KERNEL`).

**Acción del operador.** En cada extensión (`<ext_dir>/*/`):

```bash
sd 'from core\.ports\.outbound\.tool_port import ITool, ToolResult' 'from inaki.tools import ITool, ToolResult' <ext_dir>/*/*.py
sd 'from core\.ports\.outbound\.tool_config_port import IToolConfigStore' 'from inaki.tools import IToolConfigStore' <ext_dir>/*/*.py
```

Una extensión que siga importando `core` falla al cargar su manifest con
`WARNING` y se saltea (no tumba el arranque); el smoke test
`tests/extensions/test_loader.py` lista las que fallan en la máquina.

**Comportamiento observable.** Ninguno en el daemon. Cambian paths de import.

**Invariante que dejó.** **NUNCA** exponer a terceros un path interno como
contrato: lo que una extensión importa es una fachada del módulo que la aloja
(`inaki.tools`), y esa fachada re-exporta lo que haga falta de donde viva hoy.

---

### `modulos-scheduler-y-agents`

**Contexto (2026-09-09, fase 8 del refactor modular).** El scheduler repartido en
cinco sitios por dirección técnica (`core/domain/services/scheduler_service.py`,
`core/use_cases/schedule_task.py`, `adapters/outbound/scheduler/`,
`infrastructure/scheduler_reconciler.py`, `adapters/outbound/tools/scheduler_tool.py`)
con sus entidades y ports en `core/` aunque el turno no los consumiera; la
delegación igual (`adapters/outbound/{tools/delegate_tool,delegation,
scope_registry_adapter}.py`). Y la tool del scheduler: una clase de 1.122 líneas
con diez operaciones y la lógica de `create` copiada en `update` (nota
`scheduler-trigger-type-mutable`: la paridad dependía de acordarse).

**Cambio.**

- `inaki/scheduler/` se lleva el tier harness-global ENTERO: `domain/` (`task`,
  `task_log`, `manual_run_result`, `cron`, `time_parser`), `ports/` (`use_case`,
  `repository`, `dispatch`), `use_cases/schedule_task`, `service`, `reconciler`,
  `adapters/` (`sqlite_repo`, `dispatch`, `builtin_tasks`) y `tools/`. Regla de
  siempre: los ports y entidades que consume el kernel se quedan en `core/`; el
  turno no importa nada del scheduler, así que se mudó todo. Los canales
  (Telegram, REST) y el CLI lo importan del módulo.
- `IChannelSender` (la superficie del `ChannelRouter` que reciben los que envían
  fuera del turno) pasó a `core/ports/outbound/channel_port.py`: la consumen
  `scheduler` y `agents`, así que la posee el kernel, dueño del contrato de canal.
- `inaki/agents/`: `dispatcher` (`LLMDispatcherAdapter`, antes entre los dispatch
  adapters del scheduler: despacha un turno a un agente por scope con locks; es una
  capacidad de agentes), `scope_registry`, `delegation/{delegate_tool,
  background_queue}`. El scheduler recibe el dispatcher por `SchedulerDispatchPorts`,
  y `scheduler` y `agents` son independientes por contrato.
- **La tool `scheduler` partida por operación.** `scheduler_tool.py` es la fachada
  (`ITool`: nombre, descripción, schema) con una tabla de despacho
  (`operations.OPERACIONES`); cada operación es un objeto chico en `operations/`
  (`Crear`, `Actualizar`, `Listar`, `Obtener`, `Borrar`, `Habilitar`,
  `Deshabilitar`, `Correr`, `ListarLogs`, `ObtenerLog`) con su validación. Lo que
  `create` y `update` compartían por copia vive UNA vez en `_params.py`: schedule
  contra el kind efectivo, destino de `channel_send`, alias `self` de
  `agent_send`, payload contra el tipo efectivo. Los 90 tests de la tool pasaron
  sin cambiar su contrato (misma clase, mismos kwargs, mismas salidas); se agregó
  un test por regla compartida y otro que ata el `enum` del schema a la tabla.
- Lo que NO se movió: `build_ephemeral_child`, `wire_delegation` y la sección de
  descubrimiento del prompt. Son wiring y config-pesados (`resolver_inherit`,
  `assemble_agent_config`, la factory de LLM): en `agents/` habrían obligado al
  módulo a importar `inaki.config` e `infrastructure`. Serán `agents/wiring.py` en
  la fase 9, como las factories.
- `adapters/` desapareció (y `core/domain/utils/`). `tests/unit/test_architecture.py`
  perdió la regla 3 ("adapters no importa infrastructure") y `DEUDA_ADAPTERS_INFRA`;
  la ley entre módulos es de `lint-imports` (15 contratos).

**Comportamiento observable.** Uno, y salió de unificar las dos copias: `create`
heredaba el canal activo como `output_channel` de un `agent_send` sin él, y
`update` NO — un payload editado desde el chat mandaba el resultado del agente
a los logs en vez de a la conversación. Ahora las dos operaciones aplican la
MISMA regla que ya tenía el `target` de `channel_send`: sin dato, se conserva el
de la tarea si ya lo tenía; si no, la conversación actual. El resto no cambia:
paths de import, y la tool responde igual.

**Invariante que dejó.** **NUNCA** dos copias de una regla de validación entre
operaciones de una misma tool: cada regla compartida vive una vez en un helper,
y cada operación es un objeto que lo llama. Si dos operaciones "se parecen", lo
que se parece se extrae; lo que difiere se pasa como parámetro explícito.

---

### `modulos-tools-llm-extensions`

**Contexto (2026-09-09, fase 7b del refactor modular).** Las tools genéricas, el
registro con routing semántico y el store del Tool Config Protocol repartidos en
tres paquetes de `adapters/outbound/`; los providers LLM en
`adapters/outbound/providers/`; y el cargador de extensiones como un método de
140 líneas dentro de `AgentContainer` que descubría, instanciaba y registraba en
tres registros (tools, skills, knowledge) de una sola pasada. Encima, el default
de `app.ext_dirs` era `["ext", "~/.inaki/ext"]`: `ext` **relativo al cwd del
proceso**, es decir al árbol del código —y un producto instalado con `pipx` no
tiene árbol del código.

**Cambio.**

- `inaki/tools/` (`registry` con `ToolRegistry` e `instanciar_tool`,
  `builtin/` con `read_file`, `write_file`, `patch_file`, `edit_file` y
  `web_search`, `path_resolution`, `config_store` = `YamlToolConfigStore`),
  `inaki/llm/` (`base` + los ocho providers) e `inaki/extensions/`
  (`descubrir_extensiones` → `Extension`).
- **Qué se queda en `core/` y por qué**: `ITool`, `ToolResult`, `IToolExecutor`,
  `IToolConfigStore`, `ILLMProvider` y `LLMResponse` los consume el turno. El
  contrato de las extensiones (`from core.ports.outbound.tool_port import ITool,
  ToolResult`) siguió válido tal cual: ninguna de las 15 extensiones reales cambió.
- **Descubrir ≠ registrar.** `inaki.extensions` solo importa manifests y devuelve
  clases, paths y factories; instanciar (con el Tool Config Protocol, en
  `instanciar_tool`) y registrar lo hace el composition root, que es quien tiene
  los registros. Así el módulo no conoce a `tools`, `skills` ni `knowledge`, y el
  contrato `manifest.py` quedó cubierto por un test que carga las extensiones
  reales de la máquina (se salta en un clon limpio).
- `LLMProviderFactory` siguió en `infrastructure/factories/` (wiring), escaneando
  `inaki.llm`, igual que la de embedding en la fase 7a. `delegate_tool` y
  `scheduler_tool` siguieron en `adapters/` hasta la fase 8.
- **BREAKING `app.ext_dirs`**: pasó a `list[RuntimePath]` con default `["ext"]`,
  o sea `<home>/ext`. Un path relativo se ancla al home de instancia (se reancla
  con `--home` / `INAKI_HOME`), no al cwd; un absoluto se usa tal cual. Y un
  directorio declarado que no existe se saltea con `WARNING` (antes, `DEBUG`).
- Contratos `import-linter`: 14. `adapters/` perdió el permiso transitorio de
  importar `inaki.embedding`.

**Acción del operador.** Si `global.yaml` declaraba `ext_dirs: ["ext/", ...]`
apuntando al `ext/` del árbol del código, ese valor pasó a significar
`<home>/ext/`: escribí el path absoluto (`/home/pi/inaki/ext`) o mové las
extensiones a `<home>/ext/`. La pista en el arranque es el `WARNING` "el
directorio declarado en app.ext_dirs no existe".

**Comportamiento observable.** Solo ese `WARNING`. Los paths de import cambian.

**Invariante que dejó.** **NUNCA** un default de config relativo al cwd del
proceso: un path de runtime se ancla al home de instancia (`RuntimePath`) o es
absoluto. El cwd es un accidente de cómo se lanzó el proceso (systemd, `pipx`,
una terminal), no una parte de la instancia.

---

### `modulos-embedding-memory-knowledge-skills`

**Contexto (2026-09-09, fase 7a del refactor modular).** Cuatro capacidades del
núcleo repartidas por dirección técnica: los providers de embedding y su cache en
`adapters/outbound/embedding/` con la similitud coseno en `core/domain/services/`;
los repos SQLite de memoria e historial en dos paquetes distintos, los use cases
de consolidación/reconciliación en `core/use_cases/` y las tools de memoria entre
las tools genéricas; las fuentes de knowledge, su orquestador (`core/domain/
services/`), su use case y sus tools en cuatro sitios; el repo de skills solo.

**Cambio.**

- `inaki/embedding/` (providers `e5_onnx`/`openai`, `base`, `cache`, `similarity`,
  `resolve_provider_name`), `inaki/memory/` (`adapters/` SQLite de memoria e
  historial, `use_cases/` consolidación, consolidación de todos y reconciliación,
  `tools/` memoria e historial), `inaki/knowledge/` (`adapters/` fuentes y chunker,
  `orchestrator`, `use_cases/manage_knowledge`, `tools/`), `inaki/skills/`
  (`yaml_skill_repo`).
- **Qué se queda en `core/` y por qué**: los ports (`IEmbeddingProvider`,
  `IEmbeddingCache`, `IMemoryRepository`, `IHistoryStore`, `ISkillRepository`,
  `IKnowledgeSource`), las entidades (`Memory`, `Skill`, `KnowledgeChunk`) y
  `MemorySettings` los consume el TURNO. El kernel no puede depender de un módulo
  de feature: el que consume el port lo posee; el módulo lo implementa.
- El orquestador de knowledge lo consumía el kernel como clase concreta. Ahora el
  kernel depende de `IKnowledgeRetriever` (Protocol en `core/ports/outbound/
  knowledge_port.py`) y `inaki.knowledge.orchestrator.KnowledgeOrchestrator` lo
  satisface estructuralmente.
- Los dispatch adapters del scheduler (que se mudan en la fase 8) dejan de importar
  los use cases de memoria: tipan contra un `_Ejecutable` (Protocol con
  `execute()`), que es lo único que disparan.
- Las factories (`EmbeddingProviderFactory`) siguen en `infrastructure/factories/`
  (wiring) escaneando `inaki.embedding`.
- Contratos: `embedding` solo conoce `core` y `shared`; `memory`, `knowledge` y
  `skills` conocen además `embedding` y son independientes entre sí; nadie del
  núcleo, de `config`, `perception` ni de los canales los importa. `adapters/`
  (las tools, hasta la fase 7b) puede importar `embedding` de forma transitoria.

**Comportamiento observable.** Ninguno. Cambian paths de import.

**Invariante que dejó.** **NUNCA** el kernel importando un módulo de feature: si
el turno necesita algo de un módulo, declara un port en `core/ports/` y el módulo
lo implementa. La flecha va del módulo al kernel, jamás al revés.

---

### `modulo-perception`

**Contexto (2026-09-09, fase 6 del refactor modular).** Fotos, caras, escena,
anotación de imágenes y transcripción de voz estaban repartidas entre
`core/use_cases/process_photo.py`, `core/domain/entities/face.py`, cinco ports en
`core/ports/outbound/`, cinco paquetes de `adapters/outbound/`
(`faces`, `vision`, `scene`, `imaging`, `transcription`), `face_tools.py` entre las
tools genéricas y el repo de metadatos faciales dentro de `history/`. Y la
transcripción de voz NO tenía use case: el handler de voz de Telegram
(`media.py`) aplicaba el límite de tamaño, elegía el idioma, llamaba al provider
y decidía qué era una transcripción vacía. Un canal nuevo con audio habría
tenido que copiar todo eso — y el operador pidió que la percepción sirva para
cualquier canal.

**Cambio.**

- Nace `inaki/perception/`: `domain/face`, `ports/` (`face_registry`, `vision`,
  `scene`, `transcription`, `face_metadata`), `settings` (`PhotosSettings`, antes en
  `agent_settings.py`, y `TranscriptionSettings`), `use_cases/process_photo` y el
  nuevo `use_cases/transcribe_audio`, `adapters/` (InsightFace, registro SQLite de
  caras, describers de escena, anotador Pillow, transcripción OpenAI-compatible,
  metadatos faciales) y `tools/face_tools`.
- `TranscribeAudioUseCase(provider, TranscriptionSettings)`: `check_size()` para
  rechazar por el tamaño que declara la plataforma sin descargar, `execute()` que
  aplica límite, idioma y provider, y `EmptyTranscriptionError` para el caso
  vacío. `TelegramBotPorts.transcribe_audio` reemplaza a `transcription` (el
  provider) y desaparece `TranscriptionLimits` de los settings del bot: el canal
  decide qué decirle al usuario ante cada error, nada más.
- La factory de transcripción sigue en `infrastructure/factories/` (es wiring) y
  escanea el paquete nuevo.
- Contrato `lint-imports`: `inaki.perception` solo conoce `core` y `shared` (recibe
  su config como Settings VO desde el composition root); `core`, `adapters`,
  `shared`, `observability` y `config` no lo importan.
- **Decisión sobre las secciones de config de los módulos del núcleo**: `photos`
  y `transcription` se quedan en `inaki/config/schema/` (igual que `memories`,
  `scheduler`...). El registro dinámico es para lo opcional y plural (canales,
  extensiones); un módulo del núcleo importando `inaki.config` para definir su
  sección crearía un ciclo config ↔ módulo. La sección la POSEE semánticamente
  el módulo; la ALOJA config.

**Comportamiento observable.** Ninguno: mismos mensajes al usuario, mismos
límites, mismos flujos. Cambian paths de import.

**Invariante que dejó.** **NUNCA** una capacidad de percepción implementada
dentro de un canal: el canal entrega bytes y traduce errores a mensajes; qué se
hace con una foto o un audio es de `perception`.

---

### `composition-root-y-canales-rest-cli`

**Contexto (2026-09-08, fase 5 del refactor modular).** El composition root era un
fichero de 895 líneas (`inaki/cli.py`) que mezclaba el bootstrap del daemon, el
cliente HTTP, el manejo de errores y ocho comandos, con los sub-CLIs de scheduler y
knowledge importándole funciones privadas (`_resolve_dirs`, `_build_daemon_client`).
El admin REST y el chat interactivo vivían bajo `adapters/inbound/` como si fueran
adapters del dominio, cuando son CANALES (el contrato de la fase 3), y el cliente
HTTP del CLI bajo `adapters/outbound/` como si fuera un port del kernel.

**Cambio.**

- `inaki/cli/`: un módulo por comando (`chat`, `daemon`, `admin` con `inspect`/`reload`/
  `consolidate`/`gen-docs`, `tool`, `send`, `scheduler`, `knowledge`), `_common` con los
  helpers compartidos (los comandos los invocan como `_common.<fn>` para que un test
  pueda parchearlos en un solo sitio) y `client` (el `DaemonClient` HTTP). El entry
  point sigue siendo `inaki.cli:app`.
- `inaki/app/`: `bootstrap` (config → logging → registry → `AppContainer`), `runner`
  (el loop del daemon, antes `inaki/daemon_runner.py`) y `reloader` (antes en
  `infrastructure/`).
- `inaki/channels/rest/` (app, ports, schemas, routers) e `inaki/channels/cli/`
  (`runner` = el REPL, `ports` = `IDaemonClient`, `config` = `CliChannelConfig`, que
  sale del schema base y se registra desde el canal como Telegram).
- Desaparece `adapters/inbound/`: `adapters/` queda solo con outbound (tools,
  providers, repos, scheduler…), a la espera de las fases 7–8.
- Contratos: `inaki.channels` no conoce `infrastructure`, `inaki.cli` ni `inaki.app`;
  los tres canales son **independientes** entre sí (`independence`).

**Comportamiento observable.** Ninguno: mismos comandos, misma API, mismos YAML.
Cambian los paths de import (tests y extensiones que importaran `inaki.cli` o
`adapters.inbound.*`).

**Invariante que dejó.** **NUNCA** un sub-CLI importando privados de otro: lo
compartido vive en `_common`. Y **NUNCA** un canal bajo `adapters/`: un canal es un
paquete de `inaki/channels/` que implementa el contrato del kernel.

---

### `canal-telegram-vertical`

**Contexto (2026-09-08, fase 4 del refactor modular — la que motivó todo).** El canal
Telegram estaba repartido en OCHO paquetes cortados por dirección técnica:
`adapters/inbound/telegram` (bot y mixins), `adapters/broadcast` (transporte TCP, un
paquete que no era ni inbound ni outbound), `core/ports/outbound/broadcast_port.py`,
`core/domain/services/{broadcast_buffer,rate_limiter}.py`, `adapters/outbound/file_repo`,
`adapters/outbound/file_transport`, `core/domain/value_objects/telegram_file.py` (+ su port)
y la sección `TelegramChannelConfig` dentro del módulo config, con su migración
`broadcast→groups` y su validación de unicidad de tokens dentro del loader. El
broadcast, que nació para suplir que Telegram no deje hablar a dos bots, se trataba
como un subsistema transversal: lo arrancaba `AppContainer.startup()`, y la decisión
de emitir estaba copiada en el bot y en `/admin/send` — y AUSENTE en el scheduler,
así que un `channel_send` a un grupo era invisible para los otros bots.

**Cambio.**

- Nace `inaki/channels/telegram/`: `bot.py` + handlers, `outbound.py` (el borde),
  `tools/`, `broadcast/` (`tcp`, `buffer`, `rate_limiter`, `port`, `mixin`, y el nuevo
  `egress`), `files/` (modelo, ports, repo, downloader), `config.py` (sección +
  migración + validaciones) y `channel.py` (`TelegramChannel`, el `IChannel`).
- **El módulo config no conoce canales.** `CHANNEL_SCHEMAS` se reemplaza por un
  registro (`inaki/config/channels.py`: `registrar_canal(nombre, modelo, migraciones,
  validar_raw, validar_agentes)`) que llena `inaki/channels/registrar_canales_instalados()`
  desde el composition root (`inaki/cli.py`, antes de cargar nada) y desde
  `tests/conftest.py`. Loader, introspección y `config-reference.md` iteran el registro.
  La property `AgentConfig.telegram` desaparece: accesor genérico
  `AgentConfig.canal(nombre, Modelo)` y helper `telegram_config(cfg)` del canal.
- **Emisión de broadcast en el borde.** `BroadcastEgress` (una política) la usan el
  outbound del canal (scheduler, tools, `/admin/send`, `bg-N`) y la respuesta
  conversacional del bot. Se borra la copia de `/admin/send`, los campos `broadcast`
  y `broadcasted` de su API, el parámetro del `DaemonClient` y `inaki send --no-broadcast`.
- **Ciclo de vida.** `TelegramChannel.start()` arranca el transporte de broadcast
  (un `bind()` fallido se loguea como `startup.resource` con `status=error` y el bot
  arranca igual) y el bot (`initialize` → `start` → comandos → username → trigger →
  aviso online → polling sin descartar backlog); `stop()` deshace en orden inverso.
  `AppContainer._build_channels()` construye los bots al final del init y los expone
  en `channels: list[IChannel]`; el daemon (`_start_channels`/`_stop_channels`) los
  arranca sin saber cuál es cuál. `startup()`/`shutdown()` del container ya no tocan
  el broadcast.
- `turn_dispatch` (routing de turnos in-flight, compartido por REST y Telegram) pasa
  al kernel: `core/use_cases/turn_dispatch.py`.
- Contratos `lint-imports`: `core`, `adapters`, `shared`, `observability` y `config` no
  importan `inaki.channels`; `inaki.channels.telegram` no importa otros inbounds, el
  wiring ni el composition root.

**Comportamiento observable.**

- `POST /admin/send` ya no acepta `broadcast` ni devuelve `broadcasted`; `inaki send`
  pierde `--no-broadcast`. Un texto enviado a un GRUPO por cualquier camino
  (scheduler, tools, `/admin/send`, `bg-N`) se replica al LAN si `emit.assistant_response`
  lo permite — antes solo lo hacían el bot y `/admin/send`.
- Los bots se construyen al armar el container (no al arrancar el daemon); el transporte
  de broadcast arranca y se detiene con su canal.
- Wire format del broadcast, DB y claves YAML: sin cambios.

**Pendiente declarado (fase 4b).** Los mixins del bot (`commands`, `group_flow`,
`media`, `broadcast.mixin`) siguen siendo mixins con contrato por anotaciones de clase.
Convertirlos a composición es un refactor propio, ortogonal al movimiento, y se hace en
una fase dedicada.

*Cerrado después:* fase 4b, 2026-09-10, nota `telegram-composicion`.

**Invariante que dejó.** **NUNCA** un módulo de config que importe un canal: el canal
se registra, config lee el registro. Y **NUNCA** un `AppContainer` que arranque el
transporte de un canal: el ciclo de vida de un canal es del canal (`IChannel`).

---

### `egress-unico`

**Contexto (2026-09-08, fase 3 del refactor modular).** Había TRES ports para
"mandar algo a un canal" y CUATRO caminos de salida hacia Telegram:
`IOutboundSink` (scheduler: `TelegramSink`, `FileSink`, `NullSink`, `SinkFactory`,
`ChannelRouter` en los dispatch adapters), `IChannelOutbound` (tools y
`/admin/send`: `TelegramChannelOutbound` con registro por agente) e
`IIntermediateSink` (tool loop: `TelegramLiveIntermediateSink`,
`ChannelRouterIntermediateSink`, `BufferingIntermediateSink`). Convergían en
`TelegramBot.send_*` (el borde, ver `formato-en-el-borde-del-transporte`), pero
cada familia tenía su propia idea de qué persistir: `TelegramSink` no persistía
nada, así que `channel_send` necesitaba un `ChannelHistoryRecorderAdapter`
aparte para dejar rastro en el historial del dueño. Y el `TelegramSink` del
router resolvía "el primer bot registrado": un cronista publicando EN NOMBRE DE
otro agente salía por el bot equivocado si el suyo se registraba antes.

**Cambio.**

- **Contrato de canal** en `core/ports/outbound/channel_port.py`: `IChannel`
  (ciclo de vida `start`/`stop`; lo implementa Telegram en la fase 4),
  `IChannelOutbound` (el egress ÚNICO: texto, media, álbum, `record_history`) e
  `IIntermediateSink` como VISTA del outbound (`OutboundIntermediateSink` =
  "texto al canal sin historial", `BufferingIntermediateSink` para REST/CLI).
- **`ChannelRouter` pasa al kernel** (`core/domain/services/channel_router.py`)
  y trabaja sobre `IChannelOutbound`: resuelve el target contra los outbounds
  del kernel (`FileOutbound`, `NullOutbound`) y el **registro del agente
  DUEÑO** (`resolve_outbounds(agent_id)`), con la misma cascada de fallback
  (`overrides` → `default` → hardcoded). `send_message(target, text, agent_id,
  record_history)`; `is_conversational(channel, agent_id)`.
- El outbound de Telegram vive CON su canal (`adapters/inbound/telegram/outbound.py`)
  y se registra ANTES de las tools, tenga o no repo de ficheros. El bot construye
  su sink de intermedios sobre él (`TelegramBotPorts.channel_outbound`).
- Desaparecen `IOutboundSink`, `adapters/outbound/sinks/`,
  `adapters/outbound/intermediate_sinks/`, `adapters/outbound/messaging/`,
  `IChannelHistoryRecorder` + `ChannelHistoryRecorderAdapter` y el parámetro
  `conversational_channels` de la cola de background (lo responde el router).
- Contrato `lint-imports` nuevo: `adapters/outbound` no importa `adapters/inbound`.

**Comportamiento observable.**

- Un `channel_send` sale por el bot del agente dueño (`payload.agent_id` o
  `task.created_by`) y ESE outbound lo persiste en su historial. Sin dueño
  (tarea creada desde el CLI, `created_by=""`) sale por el primer agente con
  canales, como antes, pero NO se persiste en el historial de nadie.
- Una corrida manual (`ephemeral`) sigue sin persistir: `record_history=False`.
- El reply final de un `agent_send` y el resultado de una delegación en
  background viajan con `record_history=False`: el turno ya los persistió
  (dueño único del rastro, `outbound-send-single-owner`).
- El wire format del broadcast y el esquema de DB no cambian.

**Invariante que dejó.** **NUNCA** un segundo port para "mandar algo a un canal":
texto, media, intermedios y fallbacks pasan por `IChannelOutbound`, y la
política del transporte (formato, historial) vive en la implementación del
canal. Y **NUNCA** resolver un envío por "el primer bot que haya": el dueño del
envío decide bot e historial.

---

### `modulo-config-y-retiro-del-tui`

**Contexto (2026-09-08, fase 2 del refactor modular).** La configuración estaba
repartida en cuatro sitios sin frontera: `infrastructure/config*.py` (schema de
1.800 líneas, loader, docs, introspección), `core/domain/config_merge.py`,
`core/use_cases/config/` (12 use cases) más `core/ports/config_repository.py`,
`adapters/outbound/config_repository/`, `inaki/config_cli.py` e
`inaki/config_errors.py`. Y encima el setup TUI: 4.753 líneas en
`adapters/inbound/setup_tui/` que editaban ficheros CRUDOS reimplementando la
semántica de merge en la UI — el problema que `config-show-effective` ya había
diagnosticado — con un commit desde julio y que "nunca funcionó como se
esperaba" (palabras del operador).

**Cambio.**

- Nace `inaki/config/` como módulo con frontera: `schema/` (una sección por
  área: `app`, `llm`, `memories`, `telegram`, `scheduler`... y `root` con
  `AgentConfig`/`GlobalConfig`/`CHANNEL_SCHEMAS`), `loader`, `merge`, `home`,
  `introspection`, `docs`, `ports`, `adapters/yaml_repository`, `use_cases/`
  (con `intent.py`, antes `_merge.py`), `tools/config_tool`, `boundary` (antes
  `config_errors`) y `cli`. Contrato `lint-imports`: el módulo solo conoce
  `inaki.shared` y los ports de `core`; `adapters/` NO lo importa (sigue
  recibiendo Settings VOs y paths resueltos).
- El schema se partió en 19 ficheros para que cada bloque de config se mude con
  su módulo cuando este se extraiga (el de Telegram, en la fase 4). Los modelos,
  sus validadores y `config-reference.md` son idénticos: el drift test lo prueba.
- El setup TUI se **borró** entero (código, tests, `docs/setup-tui-smoke.md`,
  `inaki setup`, la dependencia `textual` y su override de mypy). Entre medio y
  hasta que exista la config web (fase 11), la config se edita en YAML y
  `inaki config show --origin` es el espejo de lo que el daemon ve de verdad.
  Se rescató lo único con valor de dominio: la traducción intención → primitivo
  del motor de merge (heredar / null explícito / valor), que ya vivía en el use
  case y queda como `use_cases/intent.py`.

**Pasos del operador.** Ninguno obligatorio. `inaki setup` deja de existir;
`textual` queda instalado sin uso hasta el próximo `pip install -e .` limpio.

**Invariante que dejó.** **NUNCA** volver a construir una interfaz de config
sobre los ficheros crudos (ya lo decía `config-show-effective`; el TUI fue el
caso que lo demostró con 5.000 líneas). Y **NUNCA** dejar que un bloque de
config viva lejos de su módulo: cada sección del schema tiene un fichero para
poder mudarse con el módulo que la consume.

---

### `observabilidad-un-solo-stack`

**Contexto (2026-09-08, fase 1 del refactor modular).** El proceso tenía DOS stacks
de logging: `logging_setup.py` configuraba `structlog` (procesadores, renderer de
consola, filtro por nivel) pero ningún módulo lo usaba — todo el código hacía
`logging.getLogger(__name__)`. Lo que de verdad salía por stdout era el
`basicConfig` de la stdlib con `format="%(message)s"`: sin hora, sin nivel, sin
nombre de logger, y sin NINGUNO de los campos `extra` que varios módulos
adjuntaban con cuidado. El transporte de broadcast, por ejemplo, logueaba
`broadcast.message.received` con `extra={"from_agent_id", "chat_id"}` — en
`journalctl` aparecía la etiqueta pelada, sin de quién ni para qué chat. Un log
que descarta lo que el emisor quiso decir no sirve para diagnosticar.

**Cambio.** Nace `inaki/observability/`:

- `setup_logging(level, format)` sobre la stdlib, un solo stack. `console`
  imprime `HH:MM:SS NIVEL logger: mensaje  clave=valor ...`; `json` imprime una
  línea por evento con `ts`, `level`, `logger`, `msg` y los `extra`. Idempotente
  (el reload la vuelve a llamar) y respetuosa con handlers ajenos.
- `structlog` sale de las dependencias (`pyproject.toml`). No hay que
  reinstalar: quedar instalado sin uso no rompe nada.
- Config nueva en `app:`: `log_format` (`console` | `json`, default `console`) y
  `debug` (default `false`). Flag `inaki --debug` que gana sobre el YAML para un
  arranque.
- Modo debug: nivel `DEBUG` y **trazas de turno** en
  `<home>/debug/turns/<agent_id>.jsonl` — `turn.start`, `turn.routing` (tools y
  skills elegidas), `turn.prompt` (system prompt entero + mensajes),
  `llm.response` por cada llamada, `tool.call`/`tool.result` por cada tool,
  `turn.end`. Puerto `ITurnTracer` en `core/ports/outbound/turn_tracer_port.py`
  (nulo por default: costo cero); implementación `JsonlTurnTracer` en
  observability; la inyecta `AppContainer`. Los strings largos se recortan a
  4000 caracteres.
- `startup_event(logger, resource, status, agent, reason, ...)`: una línea
  uniforme `[startup] <resource>` con `event=startup.resource` por recurso que el
  wiring construye (`ok`), saltea (`skip`) o no puede construir (`error`).
  Aplicado al broadcast, al rate limiter de grupos y al bot de Telegram; el
  resto del wiring lo adopta cuando se disuelva por módulo.

**Comportamiento observable.** Las líneas de log cambian de forma (ahora traen
hora, nivel y logger); cualquier grep sobre el journal que dependiera del
mensaje pelado sigue funcionando porque el mensaje va intacto al final del
prefijo. Las trazas de debug contienen conversaciones enteras: el modo viene
apagado y hay que encenderlo a propósito.

**Invariante que dejó.** **NUNCA** volver a un formato de log que descarte los
`extra`: si un módulo adjunta datos estructurados a un log, el formatter los
publica en los dos formatos. Y **NUNCA** dos stacks de logging: un paquete que
"configura" un logger que nadie usa es peor que no tenerlo, porque parece que
hay observabilidad.

---

### `user-timezone-default`

**Contexto (2026-09-08).** Al escribir los tests de camino dorado de la fase 0 del
refactor modular (arranque REAL desde un `global.yaml` mínimo, sin bloque `user:`),
el `AppContainer` murió construyendo el scheduler con
`ValueError: ZoneInfo keys must be normalized relative paths, got:` — una
timezone vacía. `UserConfig.timezone` tenía default `""` y un validador
`_resolve_timezone` que autodetectaba desde el host, pero pydantic **no valida
los defaults** salvo `validate_default=True`: el validador corría con
`timezone: ""` explícito (que es lo que `ensure_user_config` escribe en el primer
arranque) y NO cuando el bloque faltaba. Un operador que borrara `user:` de su
YAML se quedaba sin daemon y sin una sola pista de config en el error.

**Cambio.** `UserConfig` declara `model_config = ConfigDict(validate_default=True)`,
el mismo patrón que ya usaban los bloques con `RuntimePath`. Test unitario en
`tests/unit/infrastructure/test_user_timezone_default.py`.

**Invariante que dejó.** Un validador de campo con default "vacío que se resuelve
después" **exige `validate_default=True`**; si no, el default esquiva la
resolución y el consumidor recibe el valor crudo. Es el mismo agujero que
`config-falla-ruidoso` describe desde el otro lado: una config que no valida
igual que arranca miente.

**De paso.** Ningún test construía un `AppContainer` desde ficheros YAML: todos
inyectaban a mano con `__new__` o usaban `MagicMock`. Por eso el bug vivió
invisible. Los tests de `tests/integration/golden/` levantan el composition root
de verdad con un home temporal, y solo falsean los bordes externos (LLM,
embedder, API de Telegram).

---

### `broadcast-human-reset`

**Contexto (2026-09-02).** El rate limiter de grupos en modo `autonomous`
(`FixedWindowRateLimiter`, keyed por `(agent_id, chat_id)`) tenía dos caminos
de entrada con reglas distintas. El nativo (`_handle_group_message`) reseteaba
el contador cuando el remitente era humano y recién después incrementaba. El
de broadcast (`_on_broadcast_received`) solo incrementaba con
`assistant_response` y **nunca reseteaba**: los `user_input_voice` /
`user_input_photo`, que vienen de un humano de la otra Pi, pasaban de largo sin
consumir contador pero también sin devolver el presupuesto.

**El agujero.** Un bot saturado por las respuestas de otro bot quedaba mudo
hasta que venciera la ventana, aunque un humano interviniera por voz o foto y
esa intervención le llegara solo por broadcast. La señal "habló un humano" se
honraba en un transporte y se ignoraba en el otro. La ventana fija tapaba el
hueco por accidente (a los `rate_limiter_window` segundos el contador volvía a
1), lo que lo hacía invisible mientras nadie se preguntara qué pasaría sin ella.

**Cambio.** `_on_broadcast_received` resetea el contador ante cualquier
`event_type` que empiece por `user_input_` antes de decidir el flush. El
`assistant_response` sigue consumiendo y sin resetear. Los dos caminos quedaron
con la misma regla: humano ⇒ reset; bot ⇒ consume.

**De paso.** El Scenario C de `docs/broadcast-smoke.md` describía que 4 mensajes
humanos seguidos silenciaban al bot tras 3 respuestas. Eso no era cierto desde
que existe el reset humano nativo: el limiter solo se agota con tráfico
bot-a-bot. Se reescribió el escenario para que pruebe lo que el código hace.

**Invariante que dejó.** **NUNCA** honrar una señal de política de grupo (aquí:
"habló un humano") en un solo transporte. Telegram nativo y broadcast son dos
puertas al MISMO chat; si una regla del flujo de grupo depende de quién habló,
tiene que aplicarse igual entre en `_handle_group_message` o en
`_on_broadcast_received`.

---

### `borde-de-config`

**`config-falla-ruidoso` se cumplía en el dominio y se perdía en el último
metro.** El operador actualizó una Pi de producción, el daemon no arrancó, y lo
que leyó fueron treinta frames de traceback terminando en `cli.py`. El mensaje
que la Fase 4 prometió —fichero, bloque y clave a corregir— existía y era bueno;
salía enterrado abajo de todo.

**El diagnóstico: no era el core, era el BORDE.** `_bootstrap` envolvía en
`try/except` la carga del global y **la línea siguiente quedaba afuera**:

| Call-site desnudo | Qué dejaba escapar |
|---|---|
| `_bootstrap` → `AgentRegistry(...)` | TODO lo que valida un YAML de agente: `_check_top_level`, shape legacy, `assemble_agent_config`, unicidad de canal |
| `_build_daemon_client` → `load_global_config` | El camino de `inaki` / `inaki chat` — el primer comando que se tipea cuando algo no anda |
| `_resolve_dirs` → `ensure_user_config` | Un YAML que ni parsea (indentación, clave duplicada): revienta en ruamel antes de que ningún loader valide |

Es la misma forma que
[`formato-en-el-borde-del-transporte`](#formato-en-el-borde-del-transporte) pero
del lado de entrada, y con la misma lección: **el borde es UNO**. Por eso el fix
no fue un `try` por call-site sino un módulo, `inaki/config_errors.py`, con el
context manager `borde_de_config()` que los tres usan.

**Y `config show` era el peor de todos, porque decía que sí.** El use case mergea
los YAML **crudos** contra los defaults del schema y no validaba nada: con un
`llm.api_key` legacy devolvía **exit 0** listándolo como credencial configurada,
y con un `schedulr:` lo mostraba como `schedulr.enabled  True`. La única
herramienta de diagnóstico del operador daba luz verde sobre exactamente el campo
por el que el daemon se negaba a levantar. Ahora `show` valida con el **mismo
loader del arranque** (global + todos los agentes + unicidad de canal): no puede
discrepar del daemon por construcción. Que aborte por un agente distinto del
consultado es deliberado — el daemon tampoco levanta a medias.

**Dos mensajes que no alcanzaban a decir qué arreglar.** Un typo sobre un bloque
del tier global (`schedulr:` en `agents/{id}.yaml`) caía entre las dos ramas de
`_check_top_level` —la de bloques globales exige match exacto, y las candidatas de
`difflib` son los campos del agente, que no incluyen `scheduler`— y salía como
`'schedulr' no existe` pelado. Y un campo obligatorio ausente salía como el
`KeyError` crudo (`dev.yaml: 'description'`), que no distingue si la clave sobra,
falta o está mal escrita.

**Lo que NO se atrapa, a propósito.** El borde discrimina por tipo:
`ConfigError`, `ValidationError`, `YAMLError` (PyYAML **y** ruamel: no comparten
jerarquía) y `OSError` —permisos, esperable desde que
[`secrets-layer-eradication`](#secrets-layer-eradication) puso 600 en todas las
capas—. Un `AttributeError` nuestro sigue saliendo como traceback: ahí el
traceback ES la información, y disfrazarlo de "revisá tu YAML" manda al operador
a buscar un typo que no existe.

**Cambio observable.** `inaki config show` sobre una config que no carga pasó de
exit 0 (mostrando el dump) a exit 1 (mostrando el error). Si algo scriptea ese
comando, ahora falla — que es el punto.

**Invariante.** **NUNCA** dejar que un `ConfigError` cruce el composition root sin
handler: un mensaje accionable enterrado bajo un traceback no es un mensaje
accionable. Y **NUNCA** construir una vista de config que no valide con el mismo
loader del arranque — una herramienta de diagnóstico que puede decir "todo bien"
sobre lo que no arranca es peor que no tenerla.

---

### `docs-de-config-completas`

**El invariante de fuente única estaba escrito, respetado — y aun así la doc no
alcanzaba.** El disparador fue un operador que quiso declarar un provider a mano
y no encontró en ninguna parte qué valores acepta `llm.provider`. No era que
faltara escribirlo: el docstring del campo lista los ocho adapters
(`openrouter`, `openai`, `openai_responses`, `anthropic`, `deepseek`, `groq`,
`ollama`, `custom`) y explica que se auto-descubren por `PROVIDER_NAME`. Estaba
escrito hacía tiempo. **No se publicaba.**

`generate_config_reference()` emitía una fila de tabla por campo, y una celda no
aguanta varios párrafos: el renderer cortaba en el primero. Los docstrings de
clase —los que explican qué es un bloque y cuándo se usa— no se emitían en
absoluto. Medido sobre el schema completo:

| | Escrito en el schema | Publicado en `config-reference.md` |
|---|---|---|
| Docstrings de campo | 34.527 chars | 12.801 (**se perdía el 63%**) |
| Docstrings de clase | 10.015 chars | 0 (**se perdía el 100%**) |
| **Total** | **44.542 chars** | **12.801 — el 28%** |

**La asimetría vivía dentro del mismo módulo.** `generate_global_example()` ya
llamaba a `_docstring_de_clase()` —por eso `global.example.yaml` sí traía la
cabecera explicativa de cada bloque— y `generate_config_reference()` no. Misma
función, mismo fichero, un generador la usaba y el otro la ignoraba. Aun así
ningún artefacto cubría el caso que lo destapó: los dos recortaban los campos al
primer párrafo, así que la lista de adapters no estaba en ninguno de los dos.

**El cambio.** La referencia pasó a publicar los docstrings enteros, en tres
partes por modelo: el docstring de clase como prosa bajo el encabezado, una
tabla-índice con la forma de cada campo (`Field`/`Type`/`Default`/`Secret`, ya
sin `Description`) y las descripciones completas debajo. El fichero pasó de 375
a ~1.400 líneas. `global.example.yaml` quedó igual: es la referencia de *forma*
—qué se puede configurar y con qué default—, y la de *significado* es el `.md`.

Un detalle que costó una segunda pasada: unir las líneas de un párrafo para
deshacer el envoltorio a 88 columnas aplastaba las **listas** en un renglón
corrido de guiones. Seis docstrings del schema las usan (`workspace.containment`,
`tools`, `scheduler.channel_fallback`, `memories`, `memories.llm`,
`GlobalConfig`). El renderer distingue prosa envuelta de estructura —línea
indentada, con viñeta o numerada— y emite la segunda tal cual.

**El guard, que es la parte que importa.** El test de drift **no** cubría esto:
compara byte a byte contra el fichero committeado, así que un renderer que
recorte pasa limpio en cuanto alguien corre `inaki gen-docs`. El fichero queda
sincronizado *y* mutilado a la vez. El guard nuevo verifica que cada párrafo de
cada docstring —de campo y de clase— aparezca en el `.md`. Simulando la
regresión, reporta 137 docstrings sin publicar.

**Invariante.** **NUNCA** recortes un docstring del schema en un artefacto
generado. Su hermana [`docs-de-config-autogeneradas`](#docs-de-config-autogeneradas)
manda escribir la documentación en el docstring; esta manda que **llegue entera**.
Las dos son la misma regla: un invariante de fuente única se rompe por el lado de
la salida tanto como por el de la entrada. Y se rompe **en silencio** — nadie ve
lo que no se emitió, así que la doc parece completa mientras empuja a documentar
en otro lado, que es justo lo que la regla prohíbe.

---

### `config-limpieza-final`

Cierre del refactor de config: la deuda menor que las seis fases anteriores
fueron dejando anotada. Sin cambios observables para el operador — todo lo de
acá es interno.

**Lo que se hizo.**

1. **El adapter de config dejó de resolver el home.** `config_repository/paths.py`
   reimplementaba la resolución de `INAKI_HOME` porque `adapters/` no puede
   importar `infrastructure/home.py`: dos resoluciones sincronizadas solo por un
   comentario, y la del adapter **ni siquiera veía el override de `--home`** —
   de ahí que el CLI tuviera que reexportar la variable de entorno para
   compensar. Ahora `YamlRepository` recibe `config_dir` y `agents_dir` ya
   resueltos del composition root, y `paths.py` desapareció.
2. **La fachada `infrastructure/config.py` dejó de exponer internals.**
   Reexportaba 16 símbolos privados "para preservar el contrato histórico"; al
   revisarlos, **15 no los importaba nadie** fuera de la propia fachada. Era
   reexportación muerta que convertía privados en públicos de facto.
3. **Se documentó por qué los Settings VOs no se llaman igual que el schema.**
   Los renombrados son deliberados: o aplanan con prefijo de namespace
   (`skills.semantic_routing_top_k` → `skills_top_k`, porque el VO es de un solo
   nivel y sin prefijo colisionarían dos campos homónimos), o **nombran mejor
   que el schema** (`memories.digest_filename` no es un fichero sino un template
   con placeholders, y por eso el VO lo llama `digest_template`).

**Lo que se decidió NO hacer, y por qué.** Las dos limpiezas restantes del plan
dejaron de ser gratis cuando [`config-falla-ruidoso`](#config-falla-ruidoso)
puso `extra="forbid"` en todo el schema:

| Pendiente | Por qué no |
|---|---|
| Borrar los campos inertes `app.name` y `photos.faces.provider` | El bootstrap escribe `app:` completo en **toda** instalación. Con `extra="forbid"`, borrar el campo del schema haría que cualquier `global.yaml` existente aborte el arranque. Quedan documentados como declarativos. |
| Renombrar `channels` en global para deshacer la colisión con `AgentConfig.channels` | Mismo problema: `channels: {thinking_indicator: …}` está en todas las instalaciones. Exigiría una migración one-shot, y el beneficio es solo borrar un filtro de tres líneas. |

**Invariante.** **NUNCA** borres ni renombres un campo del schema sin migración:
desde que las claves desconocidas abortan el arranque, quitar un campo que el
bootstrap escribió alguna vez rompe todas las instalaciones existentes. El costo
de eliminar config cambió de gratis a breaking, y no hay aviso que lo recuerde
salvo este.

---

### `docs-de-config-autogeneradas`

**Había cuatro fuentes describiendo los mismos parámetros, y tres estaban
desactualizadas.** `docs/configuracion.md` (1.733 líneas de prosa),
`docs/config-reference.md` (autogenerada), `config/global.example.yaml` (607
líneas escritas a mano) y los docstrings del schema. Cuatro sitios que
mantener, y ninguna garantía de que dijeran lo mismo.

Lo que estaba roto, medido:

| Artefacto | Estado |
|---|---|
| `config-reference.md` | **100 de 184 filas sin descripción** (54%) |
| `global.example.yaml` | le faltaban **5 bloques enteros** del schema (`scheduler`, `transcription`, `delegation`, `photos`, `knowledge`) |
| `configuracion.md` | una tabla de reglas de merge que el código **no imponía**, y varias afirmaciones falsas |

**El cambio.** Una sola fuente: los docstrings del schema. Se escribieron los
100 que faltaban (más 7 docstrings de clase), y `global.example.yaml` pasó a
**autogenerarse** como ya lo hacía la referencia — cabecera de cada bloque desde
el docstring de su clase, cada campo con su default y su descripción. `inaki
gen-docs` regenera los dos artefactos y el test de drift cubre ambos.

**La tabla de "field merge rules" se borró, no se implementó.** Varias filas
eran directamente falsas, y la más grave decía que `memories.db_filename` es
"solo global porque el store es compartido" — cuando `AgentContainer` lo lee de
la capa del agente, o sea que cada agente puede tener su propia DB de memoria,
que es justo lo que declara `CLAUDE.md`. La doc contradecía al código *y* a las
reglas del proyecto. En su lugar quedó la semántica única del motor de merge
([`motor-de-merge-unico`](#motor-de-merge-unico)) más una tabla de los casos que
son genuinamente especiales, cada uno verificado contra el código.

Otras dos contradicciones corregidas: `system_prompt` figuraba como *required*
cuando tiene default `""`, y `channels` como "no existe en global" cuando sí
existe con **otro significado** (la colisión de nombre con `ChannelsGlobalConfig`).

**Un guard nuevo que vale la pena.** El drift test ya no se conforma con que el
ejemplo parsee como YAML: verifica que **el propio schema lo acepte**, bloque a
bloque. Cazó `knowledge.sources` emitido como bloque anidado cuando el schema
espera una lista. Desde [`config-falla-ruidoso`](#config-falla-ruidoso) esto
importa el doble: un ejemplo que el runtime rechazaría hace que el operador
copie el bloque y el daemon no arranque.

**Invariante.** **NUNCA** documentes un parámetro fuera de su docstring en el
schema. De ahí salen la referencia, el YAML de ejemplo y la ayuda del setup TUI;
cualquier otra copia nace condenada a divergir — y una doc que miente cuesta más
que una que falta, porque se le cree.

---

### `config-show-effective`

**No había forma de preguntarle al sistema qué config estaba usando.** Para
responder "¿de dónde sale este valor?" había que abrir `global.yaml`, abrir
`agents/{id}.yaml`, recordar la semántica del merge y, para los campos que
nadie declaró, ir a buscar el default al schema. Tres fuentes y un merge mental.

**El cambio.** `inaki config show [--agent ID] [--origin] [--json] [--secrets]`
entrega la config **efectiva** —la que ve el runtime, no la que está escrita—
campo a campo, con la capa que aportó cada valor:

```
   llm.model         modelo-propio   [agent]
   llm.provider      groq            [global]
   llm.temperature   0.7             [default]
🔒 providers.groq.api_key   ********        [global]
```

Las tres capas del dump son `default` (el schema), `global` y `agent`. La de
`default` importa más de lo que parece: sin ella el comando mostraría lo
escrito, no lo que el runtime usa. Incluye los bloques que el schema marca como
requeridos (`llm`, `memories`, …) porque el loader los materializa siempre con
`Modelo(**merged.get(x, {}))` — su obligatoriedad es estructural y nunca llega
al operador.

**Los secretos salen redactados, siempre.** El output está pensado para pegarse
en un issue, así que un valor marcado como credencial en el schema se emite como
`********` y jamás en claro. Esto tapa el agujero que dejó
[`secrets-layer-eradication`](#secrets-layer-eradication): desde que las
credenciales viven en la capa principal, `cat global.yaml` dejó de ser pegable.

**Y recupera la vista transversal de credenciales.** `--secrets` responde "qué
tengo puesto y qué me falta" sin navegar el árbol — la capacidad que se perdió
al borrar la `SecretsPage`:

```
🔒 admin.auth_key            ********           [global]
🔒 channels.telegram.token   ********           [agent]
🔒 providers.groq.api_key    ********           [global]
🔒 providers.openai.api_key  (sin configurar)   [default]
```

Solo se reportan pendientes de **secciones que el operador ya declaró**: listar
el `auth` de un broadcast que nadie configuró convierte la vista en ruido de
features no usadas. Es el mismo criterio que tenía la `SecretsPage`.

**Dónde se apoya.** En dos piezas que las fases anteriores dejaron listas: la
procedencia por hoja que devuelve `merge_capas`
([`motor-de-merge-unico`](#motor-de-merge-unico)) y la marca `kind == "secret"`
del schema, que `secrets-layer-eradication` conservó al erradicar los ficheros.
El use case no conoce el schema: el composition root (`inaki/config_cli.py`) le
pasa los defaults y el set de paths secretos ya resueltos.

**Ajustes posteriores (review adversarial).** La redacción por paths del schema
solo cubre la config VÁLIDA — y `config show` es la herramienta de diagnóstico
justo cuando la config NO valida (shapes legacy, bloques varados). Se sumó una
red por NOMBRE de hoja (`api_key`, `token`, `auth`, `password`, sufijos
`_key`/`_token`/`_secret`…) para que esas credenciales también salgan
redactadas. Además: `--agent` acepta sub-agentes, y un id inexistente da error
en vez de la vista global-only en silencio (un diagnóstico convincente y
equivocado). Límite conocido: una credencial bajo una clave con typo
(`api_ky`) no tiene red posible.

**Invariante.** **NUNCA** construyas una interfaz de configuración sobre los
ficheros crudos. Se construye sobre la **config efectiva con origen**: una UI
sobre eso es un problema simple; sobre N ficheros más la semántica de merge es
el problema que el setup TUI lleva 5.000 líneas peleando.

---

### `config-falla-ruidoso`

> **Nota para el operador**: esta es la única fase del refactor de config que
> puede impedir que el daemon arranque con una config que antes "funcionaba".
> Si el arranque falla tras actualizar, el mensaje nombra el fichero, el bloque
> y la clave a corregir. **Es a propósito**: lo que arrancaba, arrancaba mal.

**El subsistema de config tenía tres formas distintas de mentir.** Ninguna era
un bug puntual; las tres eran decisiones de "no molestar al operador" que
terminaban costándole mucho más caro que un error al arrancar:

| Mentira | Qué veía el operador |
|---|---|
| Claves desconocidas ignoradas (33 de 37 modelos) | `temperatura: 0.9` no hacía nada; el modelo corría con `temperature: 0.7` |
| Valores basura sanitizados a un default | `timeout_seconds: "sesenta"` corría con 60; creía tener 300 para thinking mode |
| Un agente inválido desaparecía con WARNING | El bot no responde y el daemon dice estar sano |

**El cambio.**

1. **`extra="forbid"` para TODO el schema**, puesto en la clase base en vez de
   modelo por modelo. Un validador propio se adelanta al genérico de Pydantic
   para nombrar el bloque, la clave sobrante y —vía `difflib`— la que se quiso
   escribir: `LLMConfig: clave(s) desconocida(s): 'temperatura' ¿Quisiste decir
   'temperature'?`. Los tres canales pierden su `extra="allow"`: existía
   mientras el bloque no se validaba al cargar, y desde
   [`channels-validados-al-cargar`](#channels-validados-al-cargar) ya no aplica.
2. **`timeout_seconds` y `request_delay_seconds` dejan de sanitizarse** —
   `gt=0` y `ge=0` declarativos, sin validador propio.
3. **Un agente con config inválida aborta el arranque** con `ConfigError`
   nombrando el fichero. Un agente que NO EXISTE sigue devolviendo `None`: no
   es lo mismo "no está" que "está roto".
4. **Cinco wirings del container pasan de degradar a ser fatales**: construcción
   del `AgentContainer`, delegación, scheduler, broadcast y tools de Telegram.
   Todos comparten la misma forma: el operador declaró una capacidad y el
   `except Exception → logger.error → continuar` la dejaba muda.

**Lo que se degrada, se degrada a propósito y lo dice.** El stack de visión
(InsightFace, modelos ONNX) es una dependencia externa pesada que puede faltar
en el host sin que la config esté mal, así que sigue degradando — pero el log
pasó de `Error en wire_photos para agente 'x'` a nombrar la capacidad perdida:
`el procesamiento de fotos QUEDA DESHABILITADO`. Ídem las extensiones de
`ext/`: código de terceros del usuario, que una rota tumbe el daemon sería peor
que saltearla con aviso.

**Reversión de un criterio anterior — leer esto.** `timeout_seconds` y
`request_delay_seconds` tenían fallback explícito por pedido del operador, con
la regla escrita en sus tests: *"nada de fail-fast acá: priorizamos que el
bootstrap del daemon no muera por un dedazo en el YAML"*. Esta nota **revierte
esa decisión**, y la razón es que la red resultó peor que el problema que
evitaba: un default silencioso que contradice lo escrito en el YAML no es
robustez, es un bug que no se puede diagnosticar. El daemon que no arranca se
arregla en diez segundos leyendo el error; el que arranca con un timeout que no
pediste puede pasar meses sin que lo notes.

**Ajuste posterior (review adversarial).** El `extra="forbid"` de los modelos
nunca veía el nivel TOP: el loader arma la config sección por sección con
`merged.get(...)`, así que un typo de sección (`schedulr:`) o un bloque entero
en el nivel equivocado seguían ignorándose. `_check_top_level` cierra ese
hueco: valida las claves top-level del global y del fichero CRUDO de cada
agente (antes del merge — después ya no se distingue lo declarado de lo
heredado), distinguiendo el typo ("¿Quisiste decir…?") del bloque de nivel
global escrito en un agente ("va en config/global.yaml, acá no tiene efecto").
El barrido sobre la instalación real encontró 16 sub-agentes declarando
`memory:` — el nombre PREVIO al refactor memory→memories — sin efecto desde
junio: exactamente la clase de mentira que este chequeo elimina.

**Invariante.** **NUNCA** sanitizar un valor de config a un default "para no
romper el arranque". Un valor mal escrito es un error del operador, y el
arranque es el único momento en que se puede señalar con precisión. La única
degradación legítima es la de una **dependencia externa** (no de la config), y
tiene que nombrar en el log qué capacidad queda muda.

*Cerrado después:* [`carga-tolerante`](#carga-tolerante) conservó el aviso y dejó de abortar, salvo
con los campos cuyo default hace daño.

---

### `motor-de-merge-unico`

**Había cinco motores de merge, y ninguno sabía de los otros.** No eran cinco
capas: eran cinco *implementaciones* de "qué significa mergear config", con
semánticas parecidas pero no idénticas, cada una nacida cuando la anterior no
alcanzaba para un caso nuevo.

| Mecanismo | Dónde vivía | Qué sabía de más / de menos |
|---|---|---|
| `_deep_merge` | `infrastructure/config_loader.py` | carril de carga; **no sabía borrar claves** |
| `_deep_merge` | `core/use_cases/config/get_effective_config.py` | copia literal del anterior, con su propio rastreo de orígenes |
| `deep_merge_con_eliminaciones` | `core/use_cases/config/_merge.py` | carril de edición; sí borra, vía sentinel |
| `resolve_inherit` | `infrastructure/config_loader.py` | herencia opt-in por bloque |
| `build_ephemeral_child` | `infrastructure/container.py` | 5ª capa en runtime, invisible a toda UI |

**El síntoma que lo delató.** El setup TUI tuvo que inventar un tri-estado
propio (`INHERIT` / `OVERRIDE_VALOR` / `OVERRIDE_NULL`) con su modal de 148
líneas para poder decir "borrá esta clave". ¿Por qué? Porque el carril de carga
**no tenía forma de expresar el borrado**: "ausente" y "borrado" se decían
distinto según el carril. El tri-estado no era complejidad de la UI; era la UI
reconstruyendo semántica que el sistema de abajo no ofrecía.

**El cambio.** Un módulo de dominio puro, `core/domain/config_merge.py`, con la
tabla de semántica documentada en un solo lugar:

| Caso | Resultado |
|---|---|
| dict ⊕ dict | merge recursivo |
| clave ausente en override | hereda de base |
| lista ⊕ lista | **reemplazo total** — nunca concatena |
| `None` explícito | pisa (es "desactivar", no "ausente") |
| `SENTINEL_ELIMINAR` | borra la clave |
| escalar ⊕ dict (o al revés) | **error ruidoso** |

Los cuatro carriles pasan a apuntar al mismo objeto: el loader y el carril de
edición vía alias que conservan sus nombres históricos, y `build_ephemeral_child`
importándolo explícitamente para que la quinta capa deje de ser un mundo aparte.
El tri-estado sobrevive, pero degradado a lo que siempre debió ser: **una
traducción** de la intención de la UI a los tres primitivos que el motor ya
entiende (sentinel / `None` / valor).

La dirección del merge queda escrita como invariante en el módulo:
`global.yaml` es la **base** y cada capa siguiente completa o pisa solo los
campos que declara. Nunca al revés, y lo mismo vale para el padre en la
herencia de sub-agentes.

**Cambios observables.**

- Una clave que cambia de forma entre capas (escalar donde antes había un
  bloque, o al revés) **aborta con su path y el nombre de la capa culpable**:
  `Conflicto de tipos en 'llm': una capa declara un bloque de config (mapa) y
  otra un valor`. Antes era un reemplazo silencioso. `None` está exento a
  propósito: apagar un bloque (`transcription: null`) es legítimo y explícito.
- `merge_capas` devuelve, además del resultado, la **procedencia de cada hoja**
  (`llm.model` → `agent`). `get_effective_config` dejó de calcularla por su
  cuenta, y es el insumo directo del `inaki config show --origin` de la Fase 5.

**Lo que NO cambió.** `merged_llm_config` (el override de `memories.llm`) queda
como **excepción única y declarada**: opera sobre modelos ya validados, no sobre
dicts crudos. Su semántica es la misma —`model_fields_set` es el equivalente
pydantic de "la clave está escrita en el YAML"— pero absorberlo obligaría a
mergear en crudo antes de validar, lo que convertiría `MemoriesConfig.llm` en un
`LLMConfig` y rompería el tri-estado que el TUI edita sobre `memories.llm.*`.
Está documentado en su docstring, con la regla: cualquier ajuste a la semántica
se hace en el motor y se replica ahí.

**Invariante.** **NUNCA** escribas un segundo merge de config. Si el que hay no
alcanza para un caso nuevo, **extendé el motor** — no nazcas otro al lado. Cinco
veces se hizo lo contrario, y el precio fue que la UI tuviera que reinventar el
borrado de claves porque el carril de carga no sabía expresarlo.

---

### `channels-validados-al-cargar`

**El 14% del schema no se validaba nunca.** `AgentConfig.channels` era un
`dict[str, dict[str, Any]]`: un dict opaco cuyos 26 campos —los de
`TelegramChannelConfig`, `TelegramGroupsConfig` y las cuatro clases de
broadcast— **no pasaban por Pydantic al cargar la config**. El tipado laxo tenía
una razón declarada en el propio código ("para sobrevivir el merge sin
validación estricta"), y esa razón se cobró tres consecuencias:

| Consecuencia | Dónde se veía |
|---|---|
| Un typo o un tipo mal puesto viajaba hasta el primer uso en runtime | cualquier campo de `channels.telegram` |
| Cada consumidor re-declaraba los defaults del schema | `bot.py` los repetía con ~30 `.get()`: tercera copia |
| El mismo campo llegaba como modelo o como dict según el camino | `hasattr(x, "model_dump")` defensivo en el bot y en el admin |
| La referencia "exhaustiva" no podía descender por el dict | 6 clases ausentes de `config-reference.md` |
| El setup TUI necesitaba un registry propio, inyectado a mano | `setup_cli.py` + un `if name == "channels"` hardcodeado |

Y una cuarta, la peor: `_wire_broadcast_for_agent` **revalidaba el bloque en un
try/except** porque no podía confiar en que estuviera validado. Cuando fallaba,
el `return` se llevaba puestos el transporte de broadcast Y el rate limiter de
grupos, con el daemon arrancando sano. Ese es literalmente el bug de
[`broadcast-arranque-observable`](#broadcast-arranque-observable), que se pudo
mitigar pero no eliminar mientras el bloque siguiera sin validarse en el borde.

**El cambio.** Un registry único, `CHANNEL_SCHEMAS`, declara qué canal existe y
con qué schema (`telegram` → `TelegramChannelConfig`, `cli` →
`CliChannelConfig`, este último tipado por primera vez). `AgentConfig.channels`
lo consume en un `field_validator(mode="before")` que valida cada bloque y lo
**coerciona a su modelo**. Vive en el schema, y no en el loader, porque así es
la ÚNICA puerta: cubre por igual los cuatro caminos que construyen un
`AgentConfig` (loader, builder efímero del flujo delegate, admin server y tests).

Con el bloque ya tipado, `AgentConfig.telegram` / `.cli` dan acceso por
atributo, y el mapeo a lo que consume el bot vive en un único builder del
composition root (`build_telegram_channel_settings` → `TelegramChannelSettings`,
VO del adapter). El bot dejó de parsear: desaparecieron sus `.get()` con
defaults y sus dos ramas `hasattr(model_dump)`.

**Cambios observables.**

- Un canal desconocido, un tipo inválido o una topología de broadcast mal
  formada **se reportan con su path exacto** (`channels.slack: canal
  desconocido. Canales soportados: cli, telegram.`) en vez de ignorarse. Un
  `broadcast:` colgado de `channels` —en vez de `channels.telegram`— ahora es un
  error de validación, no un warning sobre un bloque inerte.
- `docs/config-reference.md` pasó de 311 a 375 líneas: los canales entran como
  raíces propias del generador, porque `channels` es un dict indexado por nombre
  y la recursión por anotaciones no podía descubrirlos.

**Lo que esta nota NO cambiaba.** Al escribirse, `TelegramChannelConfig`
conservaba `extra="allow"` —un campo *desconocido* dentro de un canal conocido
pasaba sin ruido— y un agente inválido desaparecía con un WARNING.

*Cerrado después:* [`config-falla-ruidoso`](#config-falla-ruidoso) puso
`extra="forbid"` en todo el schema, `TelegramChannelConfig` incluido, y un agente
inválido aborta el arranque.

**Invariante.** **NUNCA** dejes un bloque de config sin tipar "para que el merge
no se queje": el merge opera sobre dicts crudos ANTES de validar, así que
tipar el destino no le cuesta nada — y sin tipo, ese bloque no se valida jamás,
sus defaults se duplican en cada consumidor y ninguna herramienta que lea el
schema puede verlo.

---

### `secrets-layer-eradication`

**Los `*.secrets.yaml` prometían una separación que nadie usaba, y cobraban el
precio en todas las superficies de edición.** La config eran **4 capas**:
`global.yaml` → `global.secrets.yaml` → `agents/{id}.yaml` →
`agents/{id}.secrets.yaml`. La idea original era poder compartir o commitear la
config sin arrastrar credenciales. Nunca se usó así, y no iba a usarse.

**El diagnóstico.** La premisa que sostenía el diseño era falsa: los
`*.secrets.yaml` **nunca estuvieron cifrados**. Eran YAML plano con permisos
600 — exactamente lo mismo que su capa principal. El único cifrado real del
sistema (Fernet, valores `enc:`, clave en `~/.inaki/secret.key`) vive en
`tool_config.yaml`, que ni siquiera participa del merge. Con eso, el beneficio
neto de la separación era **compartir sin credenciales**, y el costo era:

| Costo | Dónde |
|---|---|
| 6 valores de `LayerName` en vez de 3 | `core/ports/config_repository.py` |
| Una pantalla entera de la TUI (191 líneas) | `setup_tui/screens/secrets_page.py` |
| Routing `kind == "secret"` → capa, en cada persistencia | `global_page.py`, `agent_detail_page.py` |
| Poda de claves duplicada sobre dos capas | `persist_delete` de ambas páginas |
| Dos preguntas al operador que solo existían por el split | borrar agente / borrar provider |

Y sobre todo: **una decisión no obvia por cada edición** ("¿esto va al fichero
principal o al de secrets?") en un sistema que ya tenía demasiadas.

**El cambio.** Dos capas: `config/global.yaml` → `agents/{id}.yaml`. Las
credenciales viven ahí, y **todas** las capas se crean y se reparan con permisos
600 (antes solo las de secrets). La sensibilidad de un dato dejó de ser una
propiedad del *fichero* para ser lo que siempre debió ser: una propiedad del
**schema** (`kind == "secret"`), que es lo que enmascara el valor en la TUI y lo
que permitirá redactarlo en el futuro `inaki config show`.

**Migración automática, sin acción del operador.**
`migrate_secrets_into_main_layers` corre en el bootstrap y pliega cada
`*.secrets.yaml` dentro de su capa principal (el secrets **pisa**, mismo orden
de precedencia que tenía el merge eliminado), aplica `chmod 600` y recién
entonces borra el secrets. Orden deliberado — escribir lo nuevo antes de borrar
lo viejo: en el peor caso quedan duplicados (benignos, el loader ya no los lee),
nunca pérdida de datos. Alcanza a global, agentes y sub-agentes. Es idempotente.
Corre **después** de `migrate_tool_config_to_own_file`, que necesita leer
`global.secrets.yaml` antes de que desaparezca; si ese bloque sobrevive porque
`tool_config.yaml` ya existía, se descarta en vez de ensuciar la capa principal.

**Cambios observables.** Desaparece la entrada `SECRETS` del menú de `inaki
setup` (queda GLOBAL CONFIG / AGENTS / SUBAGENTS / PROVIDERS). Borrar un
provider ahora se lleva su `api_key` en la misma operación, y borrar un agente
se lleva su único YAML con las credenciales adentro: en ambos casos se acabó la
segunda pregunta, porque ya no hay un segundo fichero que dejar huérfano.

**Los dos costos que se aceptan.** Ambos conocidos, ninguno accidental:

1. **Se perdía la vista transversal de credenciales.** La `SecretsPage` listaba
   *todos* los secretos declarados por el schema marcando cuáles estaban
   configurados y cuáles pendientes (`iter_declared_secrets`, borrada con
   ella). Esa vista no dependía del split de ficheros — era una feature propia
   que cayó con la página, y había que navegar el árbol de global/agente para
   ver una credencial.
2. **`cat global.yaml` dejaba de ser pegable** en un issue sin filtrar llaves a
   mano.

*Cerrado después:* ambos huecos los tapó
[`config-show-effective`](#config-show-effective) — `inaki config show` redacta
los secretos y `--secrets` da la vista transversal. `get_effective_config` (el
use case del TUI) sigue devolviendo valores en claro a propósito: alimenta un
editor, no un dump.

**Ajustes posteriores (review adversarial).** Tres guardas que el diseño
original no tenía:

1. Un `agents/{id}.secrets.yaml` **huérfano** (su agente fue borrado — la TUI
   vieja eliminaba solo el YAML principal) NO se pliega: fundaría un agente sin
   `id` que abortaría el arranque. Queda en disco con un WARNING que dice qué
   hacer.
2. El bloque `tool_config` **nunca** se pliega a `global.yaml`: si su migración
   propia falló al escribir, el secrets se conserva SOLO con ese bloque (con
   aviso) en vez de varar credenciales donde nadie las lee.
3. `inaki setup` corre `ensure_user_config` (bootstrap + migraciones) ANTES de
   abrir. Sin eso, sobre una instalación sin migrar la TUI mostraba las
   credenciales "(sin configurar)", y una key nueva tipeada ahí era PISADA por
   el fold del siguiente arranque — pérdida silenciosa de la edición.

**Invariante.** **NUNCA** expresar "este dato es sensible" como un split de
ficheros: es metadato del schema. Un split de ficheros por sensibilidad
multiplica capas, decisiones de escritura y superficie de UI, y no cifra nada.

---

### `formato-en-el-borde-del-transporte`

**Inaki mandaba markdown crudo por Telegram y el usuario veía los asteriscos.**
Caso real (2026-08-24): una investigación larga terminaba con `**El resultado
corresponde al ensayo X**` — con los asteriscos a la vista, sin
negrita. Parecía un problema de prompt ("pedile al LLM que formatee distinto"),
y no lo era: **el renderer existía y funcionaba, pero no lo llamaba nadie en ese
camino**.

**El diagnóstico.** `format_response()` (markdown → subset HTML de Telegram) y
`send_html_or_plain()` (envío con `parse_mode=HTML`, troceo a 4096 y fallback a
texto plano) estaban bien hechos desde siempre, pero se invocaban en **tres
call-sites**, los tres del camino conversacional: `bot.py` (privado),
`group_flow.py` (grupo) y `media.py` (foto/audio). Todo el resto de las salidas
del canal mandaba el texto crudo:

| Camino | Qué entrega |
|---|---|
| `TelegramSink` | resultados del scheduler (`channel_send`) |
| `TelegramLiveIntermediateSink` | los bloques intermedios del tool loop |
| `background_queue_adapter._deliver_response` | los resultados `bg-N` de una delegación |
| `TelegramChannelOutbound._enviar_texto` | la superficie `IChannelOutbound` (tool `send_to_telegram`, gateway admin) |

**El error de diseño**, que es lo que importa: el formateo es responsabilidad
del canal y va en el **borde del transporte**, no en cada call-site. Aplicado por
call-site, cada camino de salida nuevo **nace roto por default** y nadie se
entera hasta que un usuario ve los asteriscos. Es la misma lógica del canal THIN:
la capacidad se implementa UNA vez, en el punto por el que pasan todos.

**El cambio.** El renderizado se mudó al borde:

- `TelegramBot.send_message` envuelve su envío en `send_html_or_plain`. Los
  cuatro caminos de la tabla resuelven el bot vía `get_telegram_bot()`, que
  devuelve la instancia de `TelegramBot` (no el `Bot` de python-telegram-bot):
  **todos convergen ahí**, así que el arreglo es uno solo.
- `TelegramBot.send_photo` / `send_audio` / `send_video` / `send_document`
  formatean su `caption` con el gemelo `send_caption_or_plain`.
- `TelegramChannelOutbound._enviar_media_group` hace lo propio para el álbum
  multi-foto — el único caption que NO pasa por `send_photo`, porque viaja
  dentro del primer `InputMediaPhoto`.

No hay riesgo de doble formateo: los tres call-sites conversacionales usan
`message.reply_text` o `self._app.bot` (el `Bot` de ptb), nunca
`TelegramBot.send_message`.

**Efecto colateral bienvenido**: esos caminos tampoco tenían troceo. Un resultado
`bg-N` de más de 4096 chars **rebotaba** con "message is too long" y el usuario
no recibía NADA. Ahora se parte solo.

**Los captions no son mensajes de texto** y por eso tienen su propia función
(`format_caption`) en vez de reusar la del texto:

- **No se pueden trocear**: viajan pegados al media, en el mismo request. No hay
  "segundo caption" al que mandar el sobrante.
- **El límite es 1024**, no 4096.

Como el render a HTML **expande** el texto (escapes `&amp;`/`&lt;`, tags
`<b></b>`), un caption que hoy entra crudo puede no entrar formateado. Sin la
guarda de longitud, formatear habría roto envíos que funcionaban: la regresión
sería peor que el bug. `format_caption` devuelve el crudo cuando el HTML no
entra — perder el formato es mejor que perder el envío.

**El reintento de un media exige rebobinar el handle.** `InputMediaPhoto` (y
`send_photo` y familia) leen el fichero **al construirse**, no al enviarse. Si el
fallback a texto plano re-envía sin un `seek(0)` previo, sube un fichero
**vacío**: el usuario recibe el caption bien formateado y la foto rota. De ahí el
`rebobinar()` del mapper y el `seek(0)` sobre todos los handles del álbum.

**Sin migración ni cambios de config.** Cambia el aspecto de lo que ya llegaba: lo
que antes salía en markdown crudo ahora sale con negritas, cursivas, citas y
código. Si algún texto dependía de leerse literal, ahora se renderiza.

**Invariantes**: NUNCA aplicar el formateo de un canal en los call-sites — va en
el borde del transporte, el punto por el que pasan TODAS sus salidas. NUNCA
formatear un caption con la lógica del texto: no se trocea y su límite es 1024,
así que el render necesita su propia guarda de longitud. NUNCA reintentar un
envío de media sin rebobinar el handle.

---

### `broadcast-arranque-observable`

**El server de broadcast no abría el puerto y el daemon no decía nada.** Caso real
(2026-08-15): Inaki configurado como server, Anacleto como client con IP, puerto y
`auth` correctos. El client no lograba conectarse nunca; en `journalctl` no había un
solo `ERROR`. El puerto simplemente no estaba escuchando.

Había **tres caminos que se tragaban el fallo**, y el síntoma es idéntico en los tres:

1. **`TcpBroadcastAdapter.start()` no bindeaba** — hacía
   `asyncio.create_task(self._ejecutar_server())` y retornaba. El
   `asyncio.start_server()` (el `bind()`) corría DENTRO de la tarea. Resultado:
   `start()` no podía fallar nunca, el `try/except` de `AppContainer.startup()` no
   tenía nada que atrapar, y el log de éxito —`"broadcast adapter iniciado"`— se
   emitía igual con el puerto cerrado. El `OSError` (`EADDRINUSE`, interfaz
   inexistente, permiso) quedaba retenido en una tarea que nadie awaitea; ni
   siquiera aparecía el `"Task exception was never retrieved"` de Python, porque el
   container conserva la referencia a `_tarea_principal` mientras vive el proceso.
2. **`_wire_broadcast_for_agent` se salteaba el wiring con un `WARNING`** — parsea
   `channels.telegram` con `TelegramChannelConfig.model_validate()`; si el bloque no
   valida, hace `return`. Ese `return` se lleva puestos DOS recursos: el transporte
   TCP **y** el rate limiter de grupos. El bot de Telegram levanta igual, así que
   desde afuera se ve un daemon sano con el puerto cerrado. Cae acá cualquier
   `broadcast:` en formato viejo (`port:` suelto o `remote:`, ver
   `broadcast-topology-config`), sin `auth`, o con un puerto fuera de 1024..65535.
3. **Un `broadcast:` fuera de `channels.telegram` se descartaba sin una palabra** — y
   este fue el caso real. El wiring solo lee `channels.telegram.broadcast`; un bloque
   en la raíz del agente lo tira `assemble_agent_config` (que solo copia `channels`),
   y uno en `channels.broadcast` sobrevive el filtro de adapters pero ningún canal lo
   consume. Peor que (2): el bloque **ni siquiera llega al parser**, así que tampoco
   se emite el error de topología. Silencio absoluto, en cualquier nivel de log.

**Cambios**:

1. `start()` hace el `bind()` **antes de crear la tarea** en rol server, y propaga el
   `OSError` al caller. La tarea de fondo (`_servir_para_siempre`) solo corre el
   `serve_forever()` sobre un socket ya abierto. Si el bind falla, el adapter queda
   con `_iniciado=False` — reintentable, y `stop()` sigue siendo no-op. El rol client
   NO cambia: su conexión es asíncrona por diseño (bucle de reconexión con backoff),
   así que `start()` no puede prometer upstream vivo.
2. `_tarea_principal` lleva un `add_done_callback` que loguea `ERROR` si muere con
   excepción. Cubre el transporte que revienta DESPUÉS del arranque.
3. `AppContainer.startup()` loguea el fallo con rol, host y puerto, diciendo que el
   puerto queda cerrado. El log de éxito ya no miente.
4. El parseo fallido de `channels.telegram` pasa de `WARNING` a `ERROR`, nombra los
   dos recursos que se pierden y enuncia la topología esperada.
5. `load_agent_config` avisa (`WARNING`) si encuentra un bloque `broadcast:` en la
   raíz del agente o en `channels.broadcast`, nombrando el único path que el wiring
   lee. No rompe el arranque: el agente carga igual.

Los mensajes accionables van con `%`-args y no solo en `extra=`: el formatter por
default de `journalctl` descarta el `extra`, y un log estructurado que el operador no
ve es lo mismo que no loguear.

**Sin migración de DB ni cambios de config. El wire format TCP no cambia.** Lo único
observable es que ahora hay `ERROR` en el log donde antes había silencio (o un
`WARNING` enterrado). **NUNCA dejar que el `bind()` de un puerto viva dentro de una
tarea de fondo mientras el caller loguea éxito**: un arranque que no puede fallar es
un arranque que no se puede diagnosticar. Y **NUNCA descartar en silencio un bloque
de config que el operador escribió**: si está en el lugar equivocado, decírselo es
más barato que la sesión de debugging que provoca.

---

### `search-history-retention-horizon`

El agente **confesó una mentira que no podía probar que había cometido**, y
escribió esa confesión en su memoria permanente. Caso real (2026-07-31,
`history.db` de producción, filas 6190-6219).

Cadena causal:

1. La consolidación llama `IHistoryStore.trim()`, que **BORRA filas** (`DELETE`,
   no un `LIMIT`). El historial NO es un registro completo del pasado.
2. Medido en producción: el scope `telegram:111111111` tenía **59 filas desde esa
   misma mañana** — 0.3 días de memoria. Los scopes sin filas de tool retenían
   40-60 días con las mismas ~64 filas (ver `trim-cuenta-conversacion`).
3. El usuario pregunta por unas tareas que pidió anotar ANTES de ese horizonte.
   El agente llama `search_history` cinco veces; las cinco devuelven
   `"No messages found ... for the given filters."` con **`success=True`**, y la
   `description` de la tool se vendía como *"the EXACT, verbatim text of messages
   from this agent's history database"* — el registro autoritativo del pasado.
4. **Nada le decía que el registro había sido truncado.** El agente no podía
   distinguir "nunca pasó" de "lo borré", y sus instrucciones (Honesty Above All,
   NO PHANTOM ACTIONS) lo empujan a admitir el fallo → convirtió la ausencia de
   evidencia en certeza: *"**La verdad**: te dije que las anoté, pero no lo hice"*.
5. Peor: escribió esa confesión en `users/telegram/{context_id}.md`, fichero
   permanente que se inyecta en cada turno y que la consolidación nunca toca.
   Auto-creencia envenenada, para siempre.

Es la MISMA falla que `outbound-send-single-owner` apuntando al pasado en vez de
al mundo: **afirmar sin evidencia**. Una confesión fantasma es tan grave como una
acción fantasma — y encima el usuario la creyó.

**Cambios**:

1. Port nuevo `IHistoryStore.retention_horizon(agent_id, channel, chat_id)` →
   `datetime | None`. Filtros con semántica de `search` (`None` = sin filtrar,
   NO `""`, que `_build_where_filters` trata como valor literal).
2. Devuelve el **MAX de los MIN por scope**, no el MIN global: `trim` borra por
   scope, así que cada conversación tiene su propio horizonte. Es el punto desde
   el cual la cobertura está COMPLETA en todo lo consultado. Con el MIN global la
   búsqueda real (sin `chat_id`) habría reportado *mayo* mientras el chat del
   usuario solo llegaba a esa mañana — y el agente habría concluido igual de mal.
3. `search_history` cierra **toda** respuesta —vacía o no— con la frase de
   alcance, y su `description` avisa que el historial está podado.

**Sin migración de DB ni cambios de config.** Solo cambia el texto que la tool
devuelve al LLM. NUNCA dejar que una tool responda "no existe" cuando lo que sabe
es "no lo tengo": una tool que no puede decir *no sé* fuerza al modelo a inventar
certeza.

---

### `trim-cuenta-conversacion`

`keep_last_messages` contaba **filas crudas**, así que el rastro protocolar
(`tool` results y el `assistant` que lleva `tool_calls`) consumía el presupuesto
de retención. Un turno con herramientas costaba como varios turnos de
conversación.

Medido en la `history.db` de producción (2026-07-31), con ~64 filas por scope:

| scope | filas | user | tool | memoria retenida |
|---|---|---|---|---|
| `telegram:111111111` (el chat más usado) | 59 | **10** | **19** | **0.3 días** |
| `telegram:222222222` | 64 | 30 | 0 | 47.7 días |
| `telegram:333333333` | 56 | 29 | 0 | 60.0 días |

La correlación es exacta: **el agente con el que más se hablaba era el que menos
recordaba.** Y `outbound-send-single-owner` puso `persist_tool_calls` en `true`
por default, con lo que el efecto pasaba a ser universal.

**Cambio**: `SQLiteHistoryStore.trim` cuenta solo mensajes **conversacionales**
(`role IN ('user','assistant')` con `tool_calls IS NULL`). El corte es el id del
`keep_last`-ésimo conversacional más reciente de su scope; se borra todo lo
anterior. El rastro que queda del lado nuevo del corte sobrevive íntegro y no
paga presupuesto. Un scope con menos conversación que el presupuesto no tiene
corte (la subconsulta da `NULL`, `id < NULL` es `NULL`) → no se borra nada.

**Sin migración de DB ni cambios de config**, pero el **valor configurado cambia
de significado**: `keep_last_messages: 64` ahora son 64 mensajes de conversación
reales, no 64 filas. En una instancia con `persist_tool_calls` activo eso
**aumenta** lo que se retiene en disco — que es exactamente el punto. Si hace
falta acotar, bajar el número.

NUNCA expresar una política de retención en filas cuando lo que se quiere acotar
es conversación.

---

### `outbound-send-single-owner`

Un envío por `send_to_telegram` **desaparecía del contexto del LLM**, y con él la
tool call entera. Consecuencia real (2026-07-31, `history.db` de producción,
filas 6223-6237): el agente mandó un fichero, y dos turnos después lo **reenvió**;
cuando el usuario le reclamó, contestó *"no te lo he vuelto a enviar — el bloque
que ves es un artefacto del harness, no una acción mía"*. **No estaba
alucinando: el harness le había borrado su propia tool call.**

Cadena causal — **dos escritores** sobre `history.db` en el MISMO turno, sin
saber uno del otro:

1. Turno conversacional (`skip_marker=None`) → `incremental = True` → el tool
   loop persiste el rastro EN CALIENTE, mensaje a mensaje.
2. Se persiste `assistant`+`tool_calls[send_to_telegram]`.
3. La tool ejecuta y `TelegramChannelOutbound.send()` persistía **por su cuenta**
   un `Message(role=ASSISTANT, content=caption)` — DENTRO del grupo protocolar.
4. Se persiste el `tool` result.
   → En disco: `assistant(tool_calls)` → `assistant(texto)` → `tool`.
5. Al cargar, `_drop_orphan_tool_messages` solo toleraba `role=user` intercalado;
   ante un `assistant` hacía `break` → grupo "incompleto" → **descartaba el
   assistant+tool_calls**, y después el `tool` result quedaba huérfano
   top-level → **también descartado**. El envío entero, invisible.

`write_file` NO sufría esto: el bug era específico de las tools que envían por el
canal, las únicas que se auto-persisten.

**Cambios** (los tres son una sola decisión: **un solo dueño del rastro por
envío**, y un loader que no se rompe si aparece otro):

1. **Lector** — `_drop_orphan_tool_messages` reubica tras el grupo el `assistant`
   SIN tool_calls intercalado, igual que ya hacía con `user`. Un `assistant` CON
   tool_calls sigue cortando el escaneo (abre grupo nuevo). Defensa en
   profundidad: cualquier escritor concurrente futuro deja de poder borrar un
   grupo. **Recupera los rastros ya corruptos en disco** — no hace falta tocar
   `history.db`.
2. **Escritor** — `IChannelOutbound.send()` acepta `record_history: bool = True`.
   `send_to_telegram` (destino = chat del turno) pasa `record_history=not
   persist_tool_calls`: con el flag activo el tool loop YA es dueño (los
   argumentos del envío viajan en `tool_calls` y el resultado en el `tool`), así
   que el adapter no duplica. `send_telegram_message` (destino = OTRO chat)
   **siempre** persiste: el rastro del loop vive en el scope del turno y no llega
   al scope destino. El REST admin `/admin/send` (fuera de todo turno) idem.
3. **Default** — `chat_history.persist_tool_calls` pasa de `False` a **`True`**.

**Sin migración de DB.** Ninguna columna cambia de forma; el fix (1) sana en
lectura las filas ya escritas.

**Cambio de comportamiento observable por el flip del default**: una instancia que
no declaraba `persist_tool_calls` empieza a persistir el rastro de tools →
`history.db` crece más rápido y la ventana `max_messages` se llena con filas de
tool (acotadas por `persist_tool_result_max_chars`, default 2000). Si una
instancia necesita el comportamiento viejo, declarar `persist_tool_calls: false`
explícitamente. **Al apagarlo, `send_to_telegram` vuelve a delegar el registro en
el adapter** — el rastro no se pierde, cambia de dueño.

NUNCA volver a persistir en `history.db` desde dentro de una tool sin preguntarse
quién más está escribiendo ese scope en ese mismo turno. Y NUNCA asumir que el LLM
alucina cuando niega una acción propia: primero mirar qué le entregó el loader.

### `scheduler-trigger-type-mutable`

`trigger_type` y `task_kind` NO eran editables desde la tool `scheduler`
(`_MUTABLE_FIELDS` los omitía y `_update` los **descartaba en silencio**). No era
una decisión de diseño: el dominio SIEMPRE los soportó (`_INVALIDATING_FIELDS` en
`schedule_task.py` los incluye — ese frozenset solo tiene sentido si son
editables, y `update_task` re-valida el cron cuando cambia `task_kind`) y el CLI
SIEMPRE los dejó editar (`_EDITABLE_FIELDS`). Era un gap de UNA superficie,
heredado del commit inicial de la tool (`9ace581`), sin test ni comentario que lo
justificara. Peor: el `parameters_schema` **declaraba** `trigger_type` como
parámetro sin decir "create only" → el LLM lo intentaba y chocaba.

Tres síntomas según cómo llamara el LLM: (a) solo `trigger_type` → `updates`
vacío → `"No mutable fields provided"` (lo que reportaba el usuario); (b)
`trigger_type` + `trigger_payload` → el payload se validaba contra el trigger_type
**VIEJO** → `"Invalid trigger_payload for X"`, un error que **mentía sobre la
causa**; (c) los payload models no declaran `extra="forbid"` (default pydantic =
*ignore*) → si el payload nuevo casualmente validaba contra el modelo viejo, la
tool respondía `"updated"` y la task quedaba con el trigger_type viejo →
**corrupción silenciosa**.

**Cambios**:

1. **Invariante de dominio** — `ScheduledTask._trigger_type_matches_payload`
   (`@model_validator(mode="after")`) exige `trigger_payload.type ==
   trigger_type.value`. La unión es discriminada por `payload.type` pero el
   dispatcher rutea por la columna `trigger_type`: si divergen, la task ejecuta
   un trigger distinto del que declara. Aplica a TODAS las superficies (tool,
   CLI, repo) — el estado incoherente deja de ser representable.
2. **Tool**: `trigger_type` y `task_kind` entran a `_MUTABLE_FIELDS`, pero como
   cambio **ATÓMICO** junto a su campo acoplado (`_COUPLED_FIELDS`):
   `trigger_type` exige `trigger_payload`, `task_kind` exige `schedule`. Falta el
   acompañante → error accionable que lo NOMBRA (con ejemplo de payload / formato
   de schedule esperado), nunca un drop silencioso.
3. El payload se valida contra el trigger_type **EFECTIVO** (el nuevo si viene en
   la llamada, el existente si no); ídem el schedule contra el `task_kind`
   efectivo (cron ↔ ISO). Mandar el valor ACTUAL de `trigger_type`/`task_kind` es
   un **no-op**, no un error: el LLM suele re-enviar lo que leyó con `get`.
4. Al **cambiar a** `channel_send` no hay target previo que heredar — el `assert
   isinstance(existing.trigger_payload, ChannelSendPayload)` habría reventado.
   Ahora cae a la conversación actual (misma lógica que `_create`).

**Sin migración de DB ni cambios de config.** Ninguna columna cambia de forma.
**Chequeo previo al deploy**: el validador nuevo corre también al LEER
(`_row_to_task`), así que una fila legacy incoherente (posible: el editor del CLI
la permitía) haría fallar el listado de tareas. Verificar en cada instancia antes
de reiniciar:

```bash
sqlite3 ~/.inaki/scheduler.db "SELECT id, name, trigger_type, json_extract(trigger_payload,'\$.type') FROM scheduled_tasks WHERE trigger_type IS NOT json_extract(trigger_payload,'\$.type');"
```

Salida vacía = todo coherente. (Verificado el 2026-07-26 en el home local: 18
tareas, cero incoherentes.) Si aparece alguna, corregir el `trigger_payload` con
`inaki scheduler edit <ID>` ANTES de desplegar.

NUNCA volver a hacer que `_update` descarte campos en silencio: si un campo no se
puede cambiar, el error tiene que decirlo. Y NUNCA validar un `trigger_payload`
contra un `trigger_type` que la misma llamada está cambiando.

### `write-file-explicit-mode`

`write_file` tenía `overwrite: bool = False` y ese default **appendeaba**. Cuando el
LLM quería actualizar un fichero, mandaba el contenido completo sin tocar el flag y
el tool le pegaba el texto nuevo al final del viejo → **contenido duplicado**. La
descripción llamaba a ese modo *"safe mode"*, que era exactamente al revés. El LLM
no elegía mal por falta de instrucciones: la tool producía el bug por diseño, y
además `patch_file` era el camino CARO (pide líneas 1-based y `read_file` devolvía
el contenido sin numerar → había que contar a mano). Entre una tool barata que
rompe y una cara que funciona, un LLM agarra la barata. Siempre.

**Cambios** (los tres son una sola decisión: hacer que el camino correcto sea el barato):

1. **`write_file`: `overwrite: bool` → `mode: "create" | "overwrite" | "append"`, SIN
   default.** Sobre un fichero existente y no vacío el modo es **obligatorio**: si
   falta, la tool **falla sin escribir** y el error nombra la alternativa
   (`edit_file` / `patch_file`). Si el target no existe o está vacío, `mode` ausente
   = `create`. `mode="create"` sobre fichero con contenido también falla.
2. **`read_file`: flag opt-in `line_numbers: bool = False`.** Con `true` cada línea
   sale prefijada `"  42\ttexto"`, **numeración absoluta** (respeta `offset`) para
   que los números se pasen tal cual a `patch_file`. El payload suma la clave
   `line_numbers`. Default `false` → output idéntico al anterior.
3. **Descripciones cruzadas**: `write_file` dice explícitamente que NO puede
   modificar contenido in place y deriva a `edit_file`/`patch_file`; `edit_file` se
   declara la tool **preferida** para actualizar; `patch_file` manda a leer con
   `line_numbers=true` antes de patchear. Las tres se nombran entre sí — sin eso el
   flag de (2) es invisible para el LLM.

**BREAKING del contrato de la tool (sin auto-migración)**: el parámetro `overwrite`
**ya no existe**. Si llega, la tool devuelve error explícito y **no escribe** — corte
limpio deliberado: mapearlo en silencio a un modo reintroduce el fallo que esto
elimina. `overwrite=True` → `mode="overwrite"`; `overwrite=False` → `mode="append"`
(o, casi siempre, la llamada correcta era `edit_file`).

**Sin migración de DB ni cambios de config.** Nada persistido cambia de forma. Las
tool calls viejas viven en `history.db` pero no se re-ejecutan. NUNCA volver a darle
a `write_file` un modo por default sobre ficheros con contenido: el default ES el bug.

### `persist-tool-calls`

Por diseño histórico, el rastro de tool calls de un turno (el mensaje
`assistant` con `tool_calls` + los `tool` results) vivía SOLO en el
`working_messages` del tool loop y se **descartaba** al terminar — a `history.db`
llegaban únicamente `user`/`assistant` de texto. Consecuencia real reportada por
el usuario: el agente escribía una investigación con `write_file`, y un par de
turnos después **no tenía registro de en qué path la guardó** → recomenzaba de
cero. Se generaliza: el agente era amnésico de TODA su actividad con
herramientas entre turnos (web_search, read_file, RAG, etc.).

**Fix**: flag **global** `chat_history.persist_tool_calls` (default `False`).
Con `True`, el agente principal persiste el par protocolar completo
(assistant+tool_calls ↔ tool results) y recupera **memoria episódica de sus
acciones**. Descartado el enfoque original (persistir la cadena de pensamiento):
el problema no era el reasoning sino el tool result perdido. `thinking` queda
FUERA (Anthropic exige `signature` para reconstruirlo del historial y el dominio
no la modela).

**Por qué global y no per-tool**: el protocolo (OpenAI y Anthropic) exige que
cada `tool_call_id` de un `assistant` tenga su `tool` result emparejado, o el
provider tira **400**. La unidad atómica es el GRUPO (assistant+tool_calls +
TODOS sus results): no se puede persistir uno y descartar otro. Un flag per-tool
rompería el pairing en batches mixtos. El costo se acota con truncación, no con
selección per-tool.

**Componentes**:
- `chat_history.persist_tool_calls: bool` y `persist_tool_result_max_chars: int`
  (default 2000; `0` = sin truncar) → `RunAgentSettings` (VO del use case, NO del
  store: decidir/truncar es semántica del turno) vía `build_run_agent_settings`.
- `history.db`: columnas nuevas `tool_calls TEXT` (JSON), `tool_call_id TEXT`.
  Migración **en caliente** idempotente (`_ensure_history_columns`, ALTER TABLE
  ADD COLUMN vía `PRAGMA table_info`, patrón de `_ensure_agent_state_schema`).
  **Sin borrar la DB**: filas viejas quedan con `NULL` (mensajes de texto).
- `append` acepta `Role.TOOL` (además de USER/ASSISTANT); `SYSTEM`/`TOOL_RESULT`
  siguen ignorados.
- **Windowing group-aware** (`_drop_orphan_tool_messages`, aplicado en `load`):
  cuando la ventana `max_messages` (o un `trim`) deja un `tool` result sin su
  `assistant`, ese huérfano se descarta ANTES de mandarlo al provider — es LA
  garantía contra el 400. Escaneo lineal que cubre huérfanos al inicio y en el
  medio. No-op cuando no hay mensajes `tool` (flag off). `trim` no se tocó: si
  deja un huérfano, `load` lo filtra.
- `search` oculta `role=tool` salvo que se pida `role="tool"` explícito; y
  `RunAgentUseCase.get_history` (vista humana REST/CLI) filtra los `tool`.
- **Tool loop**: `run_tool_loop` recibe un acumulador opcional `tool_trace`
  (mismo patrón que `RecordingIntermediateSink`); el caller (`RunAgentUseCase`)
  es dueño de la lista y la persiste tras el loop (queda completa aun si corta
  por `ToolLoopMaxIterationsError`). El one-shot (subagentes) pasa `None` → sin
  persistencia, por eso el feature es **solo del agente principal, gratis**.

**Reconciliación con `intermediate-persist`**: el mensaje assistant+tool_calls YA
lleva la narración en su `content`, así que con el flag ON se persiste el
`tool_trace` y NO además `recording_sink.messages` (evita duplicar la narración);
con el flag OFF, comportamiento legacy intacto (narración como texto plano).

**Truncación**: `persist_tool_result_max_chars` recorta SOLO la copia persistida
del tool result (marcador `…[truncado]`); el turno en curso siempre ve el output
completo. Acota contexto de turnos futuros y disco (web_search/RAG dumps).

**Sin cambios de config obligatorios.** Default `False` → comportamiento idéntico
al actual. Backward-compat total. NUNCA volver al enfoque per-tool ni persistir
`thinking` sin resolver antes el problema de la `signature` de Anthropic.

### `attachment-grammar`

Los 4 dialectos ad-hoc de media en `history.db` (`__PHOTO__ <caption>`,
`__ALBUM__ (N photos):`, `__FILE__/__VIDEO__ <name> at <path>`, y el audio que
persistía la transcripción plana SIN marcador) se reemplazan por **una gramática
unificada de attachments** definida UNA vez en
`core/domain/value_objects/attachment.py` (`IncomingAttachment` +
`format_attachment`/`format_album`) y explicada al LLM por la sección estática
`ATTACHMENTS_SECTION` (`_turn_pipeline.py`, siempre inyectada, como la de
in-flight):

```
@photo at /abs/path.jpg                       ← línea principal: tipo + path local
@audio voz.ogg (audio/ogg) at /abs/path.ogg
@file informe.pdf (application/pdf) at /abs/path.pdf
@album (8 items):                             ← + una línea @<tipo> por miembro
@transcription: ... / @analysis: ... / @caption: ...   ← auxiliares, orden fijo
@audio pending (id: X) — retrieve with download_from_telegram  ← modo degradado
```

El token accionable es el **path local** (pre-descarga obligatoria para todos los
tipos; los bytes ya en memoria — fotos, audios — se escriben directo al cache del
workspace vía `_save_bytes_to_workspace`, sin segunda descarga). El
`telegram_file_id` NUNCA va al historial: es transporte y vive en
`telegram_files.db`. `file_unique_id` = basename del path.

**Principio nuevo — persistencia simétrica**: TODO media deja su bloque en
`history.db`, con o sin caption, dispare o no turno. Cierra tres agujeros reales:
(1) documento sin caption era 100% invisible para el LLM (bug del "audio viejo":
mp3 enviado como document → `_handle_silent_media` silencioso → el LLM adivinaba
con `download_from_telegram(content_type=audio)` y traía OTRO audio); (2) las
salidas tempranas de voz (disabled/too-large/transcripción fallida) no dejaban
rastro; (3) en grupos, `_handle_group_message` DESCARTABA el `user_input`
pre-formateado del media y persistía `format_group_message(update.message)` →
`"marta said: "` vacío (fix: param `preformatted=True`). Decisión del usuario:
depósito sin caption = persistir SIN disparar turno (cero tokens; el bloque queda
visible para el próximo turno).

**Otros cambios**: (a) document con mime `audio/*` rutea al pipeline de voz
(`_extract_file_metadata` y `extract_audio_payload` lo tratan como audio); (b) la
ventana FIJA de álbum (`ALBUM_GATHER_DELAY_SEC=2s` desde el PRIMER miembro, bug
7-de-8-fotos) se reemplaza por **debounce por `media_group_id`**
(`ALBUM_DEBOUNCE_SEC=1.5s` desde el ÚLTIMO; cada miembro resetea el timer), y se
generaliza a documentos/videos enviados juntos (Telegram también les pone
`media_group_id`); un miembro tardío post-flush persiste su bloque sin re-turno
(`_record_straggler`); (c) port nuevo `IFileRecordRepo.query_by_media_group`
(todos los tipos, `received_at ASC`); (d) la description de
`download_from_telegram` ahora dice "usá el path del bloque; llamame solo ante
`pending` o para media viejo".

**Extensión `format_analysis_delta` (2026-08-01)** — análisis TARDÍO de un
attachment ya persistido:

```
@analysis (for /abs/path.jpg): se ve a una persona en una terraza...
```

Motivo: en el camino in-flight de foto (llegó una foto con un turno ya corriendo
en ese scope), `media.py` persistía el placeholder `@photo` al principio
—obligatorio: `ProcessPhotoUseCase` necesita el `history_id` para la side-table
`message_face_metadata`, y la persistencia simétrica exige dejar rastro— y
después persistía el bloque **enriquecido completo** como fila nueva. Las dos
filas tienen `id > cursor`, así que **el drain devolvía las dos**: el LLM veía la
misma foto dos veces (una sin `@analysis`, otra con) y el duplicado quedaba en
`history.db` para siempre. El camino normal ya evitaba exactamente eso con
`update_message_content`.

La fila nueva sigue siendo necesaria (el drain busca `id > cursor`, NO detecta
ediciones in-place), pero ahora lleva **solo el delta**: referencia al bloque
original por su `ref_token()` (el path local, o `id: <file_ref>` en modo
degradado) y aporta únicamente el análisis. Sin caption — ya viaja en el bloque
original; duplicarla reintroduciría el problema por otra puerta. Sin análisis no
hay segunda fila. `ATTACHMENTS_SECTION` explica la forma al LLM, incluyendo que
**no** significa que llegó media nueva.

Trade-off aceptado: en `history.db` el análisis queda en una fila separada de la
foto. Si la ventana `max_messages` corta entre ambas, sobrevive un `@analysis
(for /p)` sin su bloque — el path sigue siendo accionable.

**Sin migración de DB ni cambios de config.** Las filas viejas con prefijos
`__X__` conviven con las nuevas (el LLM ve historia mixta unos días — aceptable).
NUNCA volver a inventar un formato de persistencia por tipo de media o por canal:
la gramática se extiende en `attachment.py` o no se extiende.

### `groups-vs-broadcast`

La **política de respuesta en grupos** (`behavior`, `bot_username`, `rate_limiter`,
`rate_limiter_window`) se movió de `channels.telegram.broadcast` a
`channels.telegram.groups`. Razón: esos campos describen *cómo responde el bot en un
grupo* — aplican con o sin broadcast TCP —, pero vivían en `BroadcastConfig`, cuyo
validador exige `port XOR remote`. Eso **obligaba a levantar el transporte LAN solo
para configurar el comportamiento**: no podías tener `behavior: mention` en un bot
sin broadcast. Ahora `groups` cubre timing (`min/max_delay_response`, `reactions`) +
política, y `BroadcastConfig` queda como **transporte puro** (`port`/`remote`/`auth`/`emit`;
la forma de esos campos fue rediseñada después — ver `broadcast-topology-config`).

**Cambio de wiring clave**: el `FixedWindowRateLimiter` ya **no** se instancia dentro
de `_wire_broadcast_for_agent` atado a la presencia de `broadcast:`. Ahora se crea cuando
`groups.behavior == "autonomous"` (independiente de broadcast) y se guarda en
`AgentContainer.group_rate_limiter` (renombrado desde `broadcast_rate_limiter`). Un bot
autónomo sin LAN ahora tiene rate limiting real — antes el limiter quedaba en `None`.
El `group_flow` y el receiver bot-to-bot comparten esa misma instancia.

**Migración automática en caliente** (`migrate_telegram_group_fields` en `config_loader.py`,
llamada desde `ensure_user_config` ANTES de cargar la config, por eso surte efecto en la
sesión actual): al arrancar, mueve los 4 campos de `broadcast` a `groups` en `global.yaml`,
`global.secrets.yaml` y todos los `agents/*.yaml` (ruamel, preserva comentarios). Idempotente;
`groups` gana ante conflicto; si `broadcast` queda sin transporte tras mover, se elimina el
bloque (no dispara el validador port-XOR-remote). El setup TUI deriva los campos por
introspección del schema → `behavior` aparece solo bajo la sección GROUPS, sin tocar el TUI.

**Sin migración de DB ni pasos manuales del operador.** Backward-compat: configs viejas se
migran solas. El corte es limpio (el bot lee SOLO de `groups`, sin fallback a `broadcast`):
si por un path raro la migración no corriera, un bot caería al default `behavior: mention`.

### `broadcast-topology-config`

La config de `channels.telegram.broadcast` abandonó el formato **implícito** (`port`
presente = server, `remote` presente = client, `auth` duplicado en dos paths según el
rol, `remote.host` como string `"ip:port"` parseado a mano en el container con fallo
silencioso) por un formato de **rol explícito**:

```yaml
broadcast:
  enabled: true            # kill-switch (default true); false relaja topología y auth
  auth: "shared-secret"    # HMAC único para AMBOS roles (client debe matchear server)
  server: { port: 6499 }   # XOR client — el rol se LEE en el YAML
  client: { host: "192.168.1.50", port: 6499 }
  emit: { ... }            # sin cambios
```

Modelos nuevos `BroadcastServerConfig` / `BroadcastClientConfig` (rangos de puerto
1024..65535 vía `Field(ge/le)`, validados al CARGAR — muere el parseo de `"ip:port"` y
sus dos paths de skip silencioso en `_wire_broadcast_for_agent`). `RemoteBroadcastConfig`
eliminado. El validador pasa de `port XOR remote` a `server XOR client` + `auth`
obligatorio, y con `enabled: false` no exige nada (el bloque puede quedar incompleto
mientras está apagado). `_validate_channel_uniqueness` chequea `server.port` (ignora
bloques `enabled: false` — no hacen `bind()`).

**Sin migración automática**: todas las instancias del operador se migraron a mano al
formato nuevo, así que NO se dejó una `migrate_*` en `config_loader.py` (sería código
muerto — el corte fue manual, cerrado). Si en el futuro reaparece config vieja en una
instancia, el mapeo es mecánico: `port` → `server.port`; `remote.host "ip:port"` →
`client.host`+`client.port`; `remote.auth` → `auth`.

**Sin migración de DB. El wire format TCP no cambia** — esto es SOLO config; el cambio
no toca la red. Corte limpio: el código lee SOLO el formato nuevo, sin fallback — un
bloque viejo sin migrar falla al cargar con error de validación explícito. NUNCA volver
al rol implícito por presencia de campo ni duplicar `auth` por rol.

### `channel-send-history-persist`

El trigger `channel_send` ahora **persiste el texto enviado en el historial**
(`history.db`) del agente dueño, no solo en `task_logs.metadata`. Antes era el
único canal por el que el asistente "hablaba" sin dejar rastro en su propia
conversación — asimetría con `agent_send`, que ya persistía su intercambio vía
`llm_dispatcher`. Si el usuario respondía a un `channel_send`, el agente no
tenía contexto de lo que había mandado.

**Cuándo persiste**: solo si el `resolved_target` (tras la cascada del router)
apunta a un **canal conversacional vivo** — su prefijo está entre los sinks
nativos (`native_sinks`, hoy `{telegram}`) — **y** hay un agente dueño. El dueño
se resuelve `payload.agent_id or task.created_by`: por default es quien agendó la
tarea (`created_by`), pero un **`agent_id` explícito en el `ChannelSendPayload`
permite publicar EN NOMBRE DE otro agente** (un cronista dedicado que manda como
`anacleto` para que el agente conversacional conserve el contexto cuando le
respondan). Se persiste un `Message(role=ASSISTANT)` en el scope
`(dueño, channel, chat_id)` parseado del `resolved_target` (donde el usuario
REALMENTE vio el mensaje, no el target original). **Cuándo NO**: cayó al fallback
de archivo (no es canal real), no hay agente dueño (origen CLI sin `created_by` ni
`agent_id`), o corrida manual (`run_task_now`/`ephemeral=True`, para no ensuciar la
conversación real al testear). `created_by` sigue siendo siempre quien agendó
(hard-injected) — el `agent_id` solo redirige el HISTORIAL, no el bookkeeping.

**Componentes nuevos**:
- `IChannelHistoryRecorder` (port en `scheduler_dispatch_port.py`) — campo nuevo
  en `SchedulerDispatchPorts`. El `SchedulerService` solo delega; el recorder es
  el único que conoce qué canales son conversacionales y cómo resolver el
  historial por `agent_id`.
- `ChannelHistoryRecorderAdapter` (`adapters/outbound/scheduler/dispatch_adapters.py`)
  — sigue el patrón de `LLMDispatcherAdapter`: recibe el dict de agentes
  duck-typed (`adapters` no importa `infrastructure`) y resuelve `agent.history`
  por id. Recibe el set de canales conversacionales (= `set(native_sinks)`).
- `AgentContainer.history` (property pública nueva) para que el recorder acceda
  al `SQLiteHistoryStore` del agente, igual que `run_agent`.

**Sin migración de DB ni cambios de config**. La columna `(channel, chat_id)` de
`history.db` ya existía. El mensaje persistido fluye por memoria como cualquier
otro `assistant` message (se consolidará en su scope). Backward-compat: tareas
sin `created_by` (CLI) y canales no nativos se comportan igual que antes. El campo
`ChannelSendPayload.agent_id` es **opcional** (ausente → cae a `created_by`), así
que configs y tareas existentes no cambian de comportamiento. Aviso de seguridad:
con `agent_id` libre, cualquier agente puede escribir en el historial de otro —
aceptable para uso doméstico; si se abre a terceros, validar que el `agent_id` sea
un destino permitido.

### `subagent-inheritance`

El flujo `delegate` dejó de ejecutar el `run_agent_one_shot` pre-built del
sub-agente (que corría con la config resuelta contra `global`). Ahora cada
delegación construye una **instancia efímera resuelta contra el CALLER**
(`AgentContainer.build_ephemeral_child`): el hijo hereda el `llm` del padre por
default (primitivo `inherit` + `SUBAGENT_DEFAULTS`), opera con las tools/recursos
del padre (`caller._tools`), y puede acotar el subset visible con el campo nuevo
`tools.allowed`. La misma definición de sub delegada por P y por Q hereda LLMs
distintos (per-caller, no per-definición).

**Sin migración de DB ni cambios de config obligatorios.** Es 100% in-memory y
backward-compat para configs existentes: un sub sin `tools.allowed` ve todo el
toolkit del caller; sin override de `llm` hereda la instancia del padre. El campo
`tools.allowed` (lista de nombres; `None`/ausente = sin restricción) SOLO tiene
efecto en el flujo `delegate` (one-shot sin RAG) — en el turno normal es inerte.

**Behavior shift observable**: un sub-agente que antes corría con el `llm` /
`workspace` declarados en SU YAML (resueltos contra `global`) ahora hereda los del
caller. Si un sub necesita un `llm` propio, debe declararlo en su delta (override)
→ se construye vía `LLMProviderFactory` con los `providers` (credenciales)
heredados del caller. El `run_agent_one_shot` pre-built de cada container sigue
existiendo pero ya NO se usa en el path `delegate`.

### `tool-config-own-file`

El store del Tool Config Protocol dejó de vivir dentro de `global.secrets.yaml`
y pasó a su **propio archivo daemon-owned**: `config/tool_config.yaml`. Razón:
`global.secrets.yaml` lo escribe el operador a mano (api keys de providers,
tokens) pero el daemon le reescribía el bloque `tool_config:` en runtime — dos
dueños en un archivo, dolor para quien despliega. Ahora el operador recupera
`global.secrets.yaml` como archivo de SOLO credenciales que el daemon no toca.

**Fix de bug incluido**: `load_global_config` construía `GlobalConfig` SIN pasar
`tool_config=`, así que `global_config.tool_config` salía SIEMPRE `{}` y el store
(que se sembraba de ahí vía `initial=`) nunca leía el disco al arrancar → tras
cualquier reinicio del daemon TODA la config de tools (exchange, web_search…) era
invisible en memoria hasta reconfigurar. Se resuelve por diseño: el store ahora
**lee su propio `tool_config.yaml`** en `__init__` (sin `initial`, sin depender
del loader). El campo `GlobalConfig.tool_config` se eliminó (estaba muerto).

**Migración automática en caliente** (`migrate_tool_config_to_own_file` en
`config_loader.py`, llamada desde `ensure_user_config` y desde
`AppContainer._init_shared_state`): al arrancar, si existe el bloque `tool_config:`
en `global.secrets.yaml` y no existe `config/tool_config.yaml`, mueve el bloque al
archivo nuevo y lo limpia del secrets (preserva el resto + comentarios, ruamel).
Orden seguro: escribe el archivo nuevo ANTES de limpiar el viejo — peor caso,
duplicado benigno (el store solo lee `tool_config.yaml`), nunca pérdida. La
`secret.key` NO cambia → los `enc:` siguen descifrándose, sin reconfigurar.

**Sin pasos manuales del operador.** Si se desea, tras verificar que
`config/tool_config.yaml` quedó poblado, el bloque viejo ya no está en
`global.secrets.yaml`. No tocar el `secrets_path` del store de vuelta a
`global.secrets.yaml`: el archivo propio es la decisión.

### `tool-config-protocol`

Se eliminaron las 4 islas de configuración per-tool (`web_search_config.yaml`,
`exchange_config.yaml`, `fal_music_config.yaml`, `replicate_music_config.yaml` —
cada una con su propio YAML + `CryptoService`), `CryptoService` mismo (Fernet +
`~/.inaki/.env`, único habitante de `core/services/`), el wizard
`inaki setup secret-key` (`setup_wizard.py`) y la dependencia `python-dotenv`.
El wizard escribía la clave en `{repo}/.env` mientras `CryptoService` la leía
de `~/.inaki/.env` — nunca fueron el mismo archivo.

Reemplazo: **Tool Config Protocol** (`core/ports/outbound/tool_config_port.py`,
`IToolConfigStore` sync). La función de configurar credenciales conversando con
el agente (`operation=configure` / `show_config`) se PRESERVA — lo que cambia
es el storage: todo va al bloque `tool_config.{namespace}` de
`global.secrets.yaml` (sistema de 4 capas), con campos sensibles cifrados
(Fernet, prefijo `enc:`, clave auto-generada en `~/.inaki/secret.key` 0600).
`YamlToolConfigStore` (adapters — `cryptography` NO vuelve al core) escribe con
ruamel preservando comentarios; los writes son efectivos al instante sin
reiniciar. Una tool adopta el protocolo declarando `config_namespace` (class
attr de `ITool`) — el container la instancia con `config_store=...` (aplica
también a tools de `ext/`, cuyo contrato deja de ser estrictamente zero-arg).
Ver `docs/tool-config-protocol.md`.

**Pasos del operador**: borrar los archivos huérfanos
(`~/.inaki/config/{web_search,exchange,fal_music,replicate_music}_config.yaml`,
`~/.inaki/.env`). Las credenciales viejas cifradas no son recuperables — basta
decirle la key al agente por chat (ej: "configurá web_search con la key tvly-...")
o escribirla a mano bajo `tool_config:` en `global.secrets.yaml`.
`DEUDA_TERCEROS_CORE` en `test_architecture.py` quedó vacía y debe mantenerse así.

### `drop-per-agent-rest`

La superficie REST per-agente (`channels.rest`: un puerto uvicorn por agente,
auth `X-API-Key`) se eliminó. Toda la superficie HTTP vive en el **admin server**
(un puerto global, ruteo por `agent_id`, auth `X-Admin-Key`). Equivalencias:

| Per-agente (eliminado) | Admin server |
|---|---|
| `POST /chat` | `POST /admin/chat/turn` |
| `GET /info` | `GET /admin/agent/info?agent_id=X` |
| `GET /history` / `DELETE /history` | `GET`/`DELETE /admin/chat/history?agent_id=X` |
| `POST /consolidate` | `POST /consolidate` con body `{"agent_id": "X"}` (sin agent_id consolida todos) |

Bloques `channels.rest` en YAML existentes se ignoran silenciosamente (el dict
de channels admite claves arbitrarias). La validación de colisión de puertos
REST entre agentes se eliminó de `config.py` junto con la superficie.

### `multi-agent-telegram-broadcast`

The `history` table was extended with native `channel` and `chat_id` columns. No
auto-migration exists — the DB must be dropped and rebuilt.

Operator steps: stop daemon → `rm ~/.inaki/data/history.db ~/.inaki/data/inaki.db` → add
`channels.telegram.broadcast` config (optional) → restart. See `docs/broadcast-smoke.md`
for the full bootstrap walkthrough.

### `telegram-photo-recognition`

La tabla `message_face_metadata` se agrega como side-table en `history.db`. No hay
auto-migración — la DB debe borrarse y reconstruirse.

Pasos del operador: detener daemon → `rm ~/.inaki/data/history.db ~/.inaki/data/inaki.db` →
agregar bloque `photos:` en `~/.inaki/config/global.yaml` (o dejar `photos: null` para
desactivar) → reiniciar. La DB `faces.db` se crea automáticamente al primer uso.

**Cambio de modelo facial** (`faces.model`): invalida `faces.db` → borrar
`~/.inaki/data/faces.db` y re-enrolar todas las personas. Ver `docs/face-recognition.md`.

### `broadcast-cross-agent-events`

El wire format del broadcast TCP cambió: el `BroadcastMessage` ahora carga `event_type`
(Literal de 3 valores), `sender` y `content` (renombre desde `message`). El HMAC canonical
incluye los nuevos campos, por lo que **versiones viejas y nuevas no son compatibles** —
mensajes con formato distinto se descartan por mismatch silenciosamente.

**Pasos del operador**: detener el daemon en TODOS los Pis del LAN broadcast
simultáneamente → actualizar código → reiniciar. No hay migración de DB. Si un solo Pi
queda atrás, los broadcasts entre él y los actualizados se pierden silenciosamente
(visible en logs como `broadcast.message.dropped.hmac_mismatch`).

**Nuevos flags `broadcast.emit.*`**: defaults backward-compat (`assistant_response=true`,
otros `false`) — sin cambios en config existente, comportamiento idéntico al previo. Para
broadcastear transcripciones de voice o descripciones de fotos, activar `user_input_voice`
y/o `user_input_photo` en UN bot del grupo (ver `docs/config-reference.md`).

### `agent-state-scoped-by-channel-chat`

La tabla `agent_state` en `history.db` pasa de PK `agent_id` a PK compuesta
`(agent_id, channel, chat_id)` y agrega columna `updated_at` para purga futura.
Esto elimina el bleed de sticky skills/tools entre conversaciones distintas del
mismo agente (ej: un grupo de Telegram vs un chat privado ya no comparten estado).

La migración es **automática en caliente** — `_ensure_agent_state_schema()` detecta
el schema legacy en el primer arranque post-deploy y migra los registros existentes
al scope `(agent_id, '', '')` sin pérdida de datos. No se requiere intervención manual.

`save_state` y `load_state` ahora aceptan `channel` y `chat_id` (default `""`).
`clear(channel, chat_id)` borra también el `agent_state` del scope limpiado
(antes solo borraba el historial scoped y dejaba el state intacto).

### `memory-management-tools`

Se exponen al LLM tres tools nuevas (`search_memory`, `delete_memory`,
`update_memory`) y se añaden los métodos `IMemoryRepository.delete()` y
`update()` con soft-delete reversible. Resuelve el caso "borrá esa memoria
errónea" que antes el agente no podía cumplir.

`memories` recibe una columna `deleted INTEGER NOT NULL DEFAULT 0` y el índice
de scope se reescribe como **partial index** sobre `deleted = 0` (más compacto:
solo indexa entries activas). `search`, `search_with_scores` y `get_recent`
filtran `deleted = 0` automáticamente; el `update` y el `delete` operan solo
sobre entries activas (no se permite editar o re-borrar una soft-deleted).

Migración en caliente:

```bash
sqlite3 ~/.inaki/data/inaki.db <<'SQL'
ALTER TABLE memories ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0;
DROP INDEX IF EXISTS idx_memories_scope;
CREATE INDEX idx_memories_scope
  ON memories(agent_id, channel, chat_id, created_at DESC)
  WHERE deleted = 0;
SQL
```

**Bug fix en `store`/`update`**: la tabla virtual `vec0` (`memory_embeddings`)
NO soporta `INSERT OR REPLACE` — el path REPLACE rompe con UNIQUE
constraint. Se reemplaza por `DELETE` + `INSERT`. Esto siempre fue un latent
bug en `store` cuando el mismo id se reescribía.

*Cerrado después:* las tres tools se unificaron en `memory` →
[`memory-tool-unificada`](#memory-tool-unificada).

### `memory-scoped-by-channel-chat`

La tabla `memories` se extiende con columnas `channel TEXT` y `chat_id TEXT` (ambas
nullable) más un índice `(agent_id, channel, chat_id, created_at DESC)`. Cada
`MemoryEntry` extraído ahora se persiste con el scope de la conversación de origen y
el digest markdown se aísla por scope (`mem/digest_{channel}_{chat_id}.md`). Esto evita
que recuerdos de un grupo de Telegram se filtren a un chat privado del mismo agente.

A diferencia de las migraciones previas, **no hace falta borrar `inaki.db`** —
las filas existentes quedan con `channel = NULL` y `chat_id = NULL` (recuerdos
"globales" pre-migración) y siguen siendo recuperables por `search`. Se migra en
caliente con `ALTER TABLE`:

```bash
sqlite3 ~/.inaki/data/inaki.db <<'SQL'
ALTER TABLE memories ADD COLUMN channel TEXT;
ALTER TABLE memories ADD COLUMN chat_id TEXT;
CREATE INDEX IF NOT EXISTS idx_memories_scope
  ON memories(agent_id, channel, chat_id, created_at DESC);
SQL
```

**Cambios de config**: el default de `memories.digest_filename` pasa de
`mem/last_memories.md` a `mem/digest_{channel}_{chat_id}.md`. Si tenés un override
explícito en tu YAML, actualizalo al template — sin placeholders el sistema vuelve a
escribir un único archivo (comportamiento legacy, recuerdos cruzados).

**Cambio semántico de `memories.consolidation.delay_seconds`**: ahora también se respeta entre
scopes `(channel, chat_id)` dentro del mismo agente, no solo entre agentes en la
consolidación global.

### `background-delegation`

La tool `delegate` ahora es **async por defecto**. El parámetro `wait` controla
el modo: `wait=true` preserva el comportamiento sincrónico legacy
(bloquea hasta que el hijo responde con DelegationResult parseado); `wait=false`
(default) encola la delegación en una cola in-memory bajo un semáforo de 3 y
devuelve `bg-N` al instante. Cuando la delegación termina, el resultado se
inyecta en el `(channel, chat_id)` original via `LLMDispatcherAdapter.dispatch`
como un mensaje `Role.USER` con prefijo `[bg-N] ...`. El agente padre tiene una
sección del system prompt (en inglés) que le explica cómo procesar esos
mensajes — sin saludo, sin preámbulo.

**FIX bg-result-delivery (2026-07-12)**: el turno que procesa el `[bg-N]` era
*headless* — `_dispatch_result` descartaba el return del `dispatch()` (la
respuesta digerida del padre) y no pasaba `intermediate_sink`. La respuesta
quedaba en `history.db` pero JAMÁS llegaba al canal: el usuario esperaba un
anuncio que no veía mientras el agente creía habérselo dado. Lo "aceptado como
diseño" (Defecto 2, ver `intermediate-persist`) era no entregar el JSON CRUDO
del sub — nunca tragarse también el digest del padre. Ahora la cola recibe
`result_sender` (el `ChannelRouter` vía el port `IChannelSender`) +
`conversational_channels` (= sinks nativos): si el scope original es un canal
vivo, la respuesta se envía a `channel:chat_id`, la narración intermedia fluye
en vivo por `build_intermediate_sink`, y el turno recibe `skip_marker=__SKIP__`
(la sección in-flight del prompt ahora explica que la respuesta llega al
usuario y que puede optar por silencio deliberado). La entrega es best-effort:
un fallo del send NO reintenta el dispatch — re-correría el turno completo del
LLM y duplicaría historial; se loguea y la respuesta queda en el historial. El
`ChannelRouter` se construye en `AppContainer._build_channel_router()` ANTES de
la cola (antes nacía dentro de `_build_scheduler`, demasiado tarde). Origen no
conversacional (CLI/REST sin canal vivo) o respuesta vacía → comportamiento
anterior (solo historial). NUNCA volver a descartar el return del dispatch: es
la única vía por la que el anuncio de un bg-result llega al usuario.

**Sin migración de DB ni cambios de config**. El feature es 100% in-memory: si
el daemon reinicia con tasks in-flight, se pierden silenciosamente (decisión
explícita para uso doméstico Pi 5 — sin retries ni persistencia).

*Cerrado después:* en [`bg-delegation-transcript`](#bg-delegation-transcript) las delegaciones se persisten, un reinicio las marca `interrupted` y el usuario recibe un aviso (se mantiene sin retries automáticos).

**Lock-per-scope en `LLMDispatcherAdapter`**: la misma instancia se comparte
entre `BackgroundDelegationQueueAdapter` y `SchedulerService` para que ambos
serialicen turnos sobre el mismo `(agent_id, channel, chat_id)`. Resuelve un
race pre-existente latente entre user message + scheduled trigger que el
proyecto reconocía con `extra_sections_snapshot` pero no mitigaba a nivel del
historial.

**IMPORTANTE para mantenedores del scheduler**: el adapter
`LLMDispatcherAdapter` se construye **una sola vez** en `AppContainer.__init__`
y se almacena en `self._llm_dispatcher`. El `SchedulerService` (vía
`SchedulerDispatchPorts.llm_dispatcher`) y el `BackgroundDelegationQueueAdapter`
(vía su param `dispatcher`) reciben **la misma instancia** — por eso comparten
el dict interno de locks-por-scope. Si en el futuro alguien refactoriza esto
construyendo instancias separadas, el lock-per-scope deja de serializar entre
los dos paths y vuelve a aparecer el race condition que mitigamos.

**Breaking para callers que asumían sync**: tests que construyen tool_calls
de `delegate` deben pasar `wait=true` explícitamente para preservar el path
legacy. Tests existentes ya actualizados en `tests/unit/use_cases/test_delegation_integration.py`.

### `per-user-context-files`

> **Superseded por `channel-contextid`**: la resolución por `{username}.md` →
> `{user_id}.md` que describe esta nota se reemplazó por una clave única
> `context_id` (`chat_id or user_id`), idéntica en privado y grupo — el `username`
> ya NO nombra el archivo. Se conserva como registro histórico.

El archivo global `~/.inaki/USER.md` se reemplaza por archivos per-user scopeados
por canal. `RunAgentUseCase._read_user_context` ahora resuelve contra el
`ChannelContext` del turno:

```
~/.inaki/users/{channel_type}/{username}.md   ← preferente
~/.inaki/users/{channel_type}/{user_id}.md    ← fallback
(nada)                                        ← si ninguno existe
```

**Razón**: el bot va pisando dirección multiusuario (Telegram con varios
remitentes humanos), y un único `USER.md` global mezclaba contexto. Ahora cada
`(channel, identidad)` carga su propio archivo.

**Sin auto-detección de legacy**. El soporte a `~/.inaki/USER.md` se borra sin
warning ni fallback — coherente con "no sobreingeniar" para uso doméstico.
Migración manual del operador:

```bash
mv ~/.inaki/USER.md ~/.inaki/users/telegram/{tu_username}.md
# Para chat por CLI/REST opcionalmente:
cp ~/.inaki/users/telegram/{tu_username}.md ~/.inaki/users/cli/{tu_user}.md
```

**Auto-creación de subdirs por canal**: el daemon, al arrancar, ejecuta
`ensure_user_channel_dirs(home, registry.list_all())` y crea
`~/.inaki/users/{channel}/` por cada canal configurado en cualquier agente.
Idempotente, errores de OS loguean WARNING sin abortar arranque. Se invoca
también en cada reload (`bootstrap_fn` del daemon) para captar canales nuevos.
Sin sentido detectar "canal con humanos" vs "canal interno" — el costo es
nulo y simplifica.

**Wiring CLI/REST**: el admin chat router (`/admin/chat/turn`) lee
`channels.cli.user` del YAML del agente y lo inyecta como `username` en el
`ChannelContext`. Sin esa entrada, el lookup cae al fallback por `user_id`
(`session_id` del cliente) que normalmente no tiene archivo → sin contexto.

**Telegram ya estaba listo**: el bot pobla `username` y `user_id` en el
`ChannelContext` desde `update.message.from_user` (privados).

> **Superseded (grupos)**: este párrafo originalmente decía "en grupos no se
> carga contexto per-user". Eso fue cierto solo hasta `081144b`/`#34`, el MISMO
> día, ~1h después: ese commit agregó el heurístico de último-emisor para
> resolver `{{CHANNEL.SENDER}}` y reutilizó el mismo `ChannelContext` que ya
> alimentaba `_read_user_context` — sin actualizar esta nota. Ver
> `group-context-by-chat-id` para el comportamiento real/actual.

**Defensa contra path traversal**: si `username` o `user_id` contienen `/`, `\`
o `..`, ese candidato se descarta. Paranoia barata — los valores vienen del
canal, pero no costaba nada chequear.

### `turn-kill-switch`

Comando `/stop` de Telegram: aborta **mecánicamente** el turno en curso del
chat. Escribir "para" depende de que el LLM lea el mensaje drenado y obedezca
(compliance probabilística); `/stop` es el pedal de freno: marca un flag de
cancelación en el `IScopeRegistry` (`request_cancel(scope)` — solo si el scope
está busy; `mark_idle` lo limpia SIEMPRE para que un /stop tardío no envenene
el próximo turno) y `run_tool_loop` lo chequea en el checkpoint A y **antes de
cada tool del batch**. Al detectar la cancelación: las tools restantes del
batch reciben un resultado sintético (`_CANCELLED_TOOL_RESULT` — preserva el
pairing protocolar assistant↔results, sin esto el provider tira 400), el loop
corta, y una última llamada SIN tools con la instrucción `_CANCEL_WRAPUP_INSTRUCTION`
(user sintético, solo en working_messages, jamás persistido) produce el resumen
de dónde quedó el trabajo. Si esa llamada falla, cierre fijo ("🛑 Tarea
detenida..."). Wiring: `RunAgentUseCase` recibe `scope_registry` del container
y lo pasa al loop; los one-shot NO lo reciben (al subagente lo corta su padre, ver
[`stop-interrumpe-tools`](#stop-interrumpe-tools)).
El comando es admin-only (`_is_allowed`) como el resto de los slash commands.

**Sin migración de DB ni cambios de config.**

### `incremental-persist`

La persistencia del rastro del turno (narración + tool calls) ahora es **en
caliente, mensaje a mensaje**, para los turnos que NO pueden terminar en
`__SKIP__` — y la decisión se toma AL INICIO del turno: `incremental = not
ephemeral and skip_marker is None`. Un turno conversacional (Telegram privado,
CLI/REST) jamás skipea → cada assistant+tool_calls, tool result y bloque de
narración se persiste al generarse. Un turno skip-capaz (grupos autonomous,
scheduler `agent_send`, bg-results) conserva el batch post-loop legacy porque
su persistencia depende del desenlace (`__SKIP__` = no persistir nada — la
semántica original de skip queda INTACTA donde cumple su función: evitar que
los turnos-ruido autónomos contaminen el historial).

Qué gana: (1) un crash/restart del daemon a mitad de un research de minutos ya
no evapora el rastro completo (caso real: restart-loop de anacleto vía
update.sh); (2) `history.db` es observable en vivo durante el turno; (3) los
mensajes in-flight del usuario quedan intercalados en su orden real de llegada.

**Componentes**: `run_tool_loop` acepta `persist_message` (callback por mensaje
del trace — assistant+tool_calls, results, circuit-open, cancelados); con flag
`persist_tool_calls` OFF la narración se persiste vía `PersistingIntermediateSink`
(`_turn_pipeline.py`, hermano incremental de `RecordingIntermediateSink`). El
mapeo decisión→mecanismo vive en `RunAgentUseCase._execute_turn`; el guard
post-loop `not ephemeral and not skip_persist` queda SOLO para los turnos batch.

**Normalización de grupos protocolares** (`_drop_orphan_tool_messages`,
reescrita): además de los tool results huérfanos (ventana/trim), ahora cubre
los dos casos que la persistencia incremental vuelve cotidianos — (a) **grupo
incompleto** (assistant+tool_calls cuyos results faltan: crash a mitad de
batch) → se descarta el grupo entero; (b) **users intercalados dentro de un
grupo** (in-flight injection persistió mientras las tools corrían) → se
reubican inmediatamente después del grupo completo (coincide con lo que el LLM
vio en vivo y respeta la contigüidad que exigen los providers). El matching es
por `tool_call_id` (antes solo posicional). NUNCA persistir un grupo confiando
en que "el load lo arregla" sin esta normalización.

**Sin migración de DB ni cambios de config.** Filas idénticas a las del batch,
solo cambia CUÁNDO se escriben.

### `in-flight-message-injection`

Mensajes nuevos del usuario sobre un scope `(agent_id, channel, chat_id)` que ya
tiene un `execute()` corriendo ahora se persisten en `history.db` vía
`record_user_message` y el tool loop del turno en curso los drena entre
iteraciones (checkpoints A: antes de `llm.complete`; B: después del batch
completo de `tool_calls`). El LLM ve los mensajes drenados como `role=user`
en `working_messages` en la siguiente llamada y decide la semántica — enriquecer,
corregir, o abortar la tarea. No hay señales especiales: una sección del system
prompt (`_INFLIGHT_CLARIFICATIONS_SECTION` en `run_agent.py`, en inglés) le
explica al LLM cómo interpretarlos.

Cuando el drain devuelve mensajes no-vacíos, el contador `tool_call_max_iterations`
resetea a 0 — sin esto, un enriquecimiento en iter 4/5 dejaría solo 1 iteración
para incorporar el cambio. El `circuit_breaker` NO se resetea (fallos reales de
tools siguen acumulando).

**Componentes nuevos**:
- `core/ports/outbound/scope_registry_port.py` — `IScopeRegistry` con
  `try_mark_busy(scope) -> bool` y `mark_idle(scope) -> None`. Type alias
  `Scope = tuple[str, str, str]`.
- `adapters/outbound/scope_registry_adapter.py` — `InMemoryScopeRegistryAdapter`
  con `set` protegido por un `asyncio.Lock` global. Una sola instancia compartida
  entre todos los agentes (los scopes ya están aislados por `agent_id`).
- `_tool_loop.py` recibe params opcionales `history_store` y `scope`; con
  `None` el comportamiento es legacy (backward-compat 100%).

**FIX drainage-por-cursor (2026-07-12)**: el drain original CONTABA los mensajes
`role=user` sobre `load()` — que aplica la ventana `chat_history.max_messages`.
Con la ventana LLENA (toda conversación madura), cada mensaje nuevo expulsa una
fila vieja del borde: si la expulsada era `user`, el conteo no crece y el drain
quedaba CIEGO — el "para" del usuario jamás llegaba al LLM (bug real cazado con
journalctl vacío de `[in-flight]`: no era el modelo desobedeciendo, el mensaje
nunca se inyectó). También rompía con `merge_chats` (baseline sin scope vs drain
scoped) y necesitaba el workaround `initial_db_user_count` para el coalesce.
Reemplazo: **cursor por rowid monotónico** — `IHistoryStore.last_row_id` +
`load_user_messages_since(after_id)` (filas `role=user` con id > cursor, query
por índice, sin ventana). El baseline es el id que devuelve el `append` del
user_msg (o `MAX(id)` del scope en los flujos history-derived/ephemeral); el
loop lo bootstrapea solo si el caller no lo pasa. `initial_db_user_count` se
eliminó — el coalesce ya no necesita workaround (el cursor no cuenta nada).
NUNCA volver a un drain por conteo sobre una vista ventaneada.

**Routing en inbound adapters** (`bot.py:_run_pipeline`, `chat.py:chat_turn`,
`agents.py:chat`):
```
if try_mark_busy(scope):
    try: execute() finally: mark_idle(scope)
else:
    record_user_message(message, channel, chat_id)
    return ACK "📝 incorporando a la tarea en curso..."
```

**Sin migración de DB ni cambios de config**. El feature es 100% in-memory: si
el daemon reinicia con scopes marcados busy, todos vuelven a estar libres
(mismo trade-off que `background-delegation` — uso doméstico Pi 5).

**Behavior shift observable**: dos mensajes seguidos del usuario sobre el mismo
scope ahora producen **UNA respuesta combinada** en vez de dos turnos secuenciales.
Antes M2 esperaba a que M1 terminara y disparaba un turno nuevo desde cero
(perdiendo el trabajo previo). Ahora M2 se incorpora al loop en curso.

**Grupos de Telegram EXCLUIDOS**. `_run_group_pipeline` mantiene el flow legacy
con `_schedule_group_flush` + buffer-delay-coalesce + `_extract_trailing_user_batch`.
Razón: durante el delay random NO hay `execute()` corriendo, así que la
"injection in-flight" no aplica. El delay ES su ventana de coalescencia natural.
En `_run_pipeline` el branch in-flight se activa solo cuando `not es_grupo and
user_input is not None` (también skip cuando `user_input=None` para no romper
el path history-derived de fotos enriquecidas).

**FIX checkpoint C (2026-08-01)**: los checkpoints A y B dejaban un agujero en
la SALIDA del loop. Cuando el LLM devolvía una respuesta sin `tool_calls`,
`run_tool_loop` hacía `return` **sin drenar**: todo lo que el usuario mandó
mientras se generaba ESA respuesta quedaba huérfano — nadie lo drenaba y
`mark_idle` no re-chequea nada, así que el mensaje dormía en `history.db` hasta
el próximo turno. Pero el usuario YA había recibido el ACK *"Lo incorporo a lo
que estoy haciendo"*. **El ACK mentía.**

Esta nota describía ese agujero como *"race window narrow — microsegundos entre
`mark_idle` y `try_mark_busy`"*. **Era falso**: la ventana real era toda la
generación de la respuesta final (segundos con un provider remoto en la Pi).

**Checkpoint C** drena justo antes del `return`. Si aparece algo, la respuesta
deja de ser final y pasa a ser un **borrador de contexto**: queda en
`working_messages` (el LLM no pierde el trabajo redactado), el loop reentra, y
el usuario recibe UNA respuesta que ya contempla las dos cosas. Recién ahora la
ventana residual es la que este párrafo declaraba: los pocos ms entre el
checkpoint y `mark_idle`.

El borrador **NO se emite al sink y NO se persiste**: el usuario nunca lo vio.
Misma regla que `__SKIP__` — *no entregado ⇒ no persistido*. Y no contradice
`intermediate-persist`: esa nota persiste la narración PORQUE el usuario la vio.

El bookkeeping de resets es el mismo de A y B (extraído a
`_account_inflight_drain` — con tres checkpoints, tres copias era garantía de
divergencia). **De esa contabilidad depende que el loop termine**: pasado
`_MAX_INFLIGHT_ITER_RESETS` el contador avanza, o un usuario que escribe en cada
respuesta mantiene el turno vivo para siempre.

**Grupos**: el párrafo de arriba dice que están excluidos, y es cierto para el
*routing* inbound (no hay `try_mark_busy`; el buffer-delay hace de coalescencia).
Pero el drain SÍ corre en el flush de grupo — `_execute_turn` siempre pasa
`history_store` + `scope` al loop —, así que el checkpoint C también cierra ahí
la fuga equivalente: un mensaje que llegaba mientras `_run_group_pipeline`
generaba su respuesta no lo veía nadie, y `_schedule_group_flush` no crea flush
nuevo mientras el task corre (ni hay ACK que delate la pérdida).

**Re-routing in-flight de tools (2026-08-01)**: el semantic routing corre UNA
vez por turno, con la query del PRIMER mensaje. Un in-flight que cambia de tema
no traía sus tools (el page-in solo salva si el LLM ADIVINA el nombre de una que
no ve). Ahora, tras cada drain no vacío, el loop llama el callback opcional
`reroute_tools` y **UNE** el resultado al set visible. Nunca reemplaza: el turno
tiene trabajo en vuelo con las tools viejas. La política vive en
`RunAgentUseCase` (bypass por input corto, routing inactivo, respeto a
`tools_override`); el loop solo une, acotado por `reroute_max_extra_tools`
(= `tools_top_k`) porque un set visible sin techo degrada la selección del LLM.
Un fallo del re-routing se loguea y el turno sigue.

**Alcance deliberado: SOLO tools.** Skills y knowledge chunks NO se recalculan —
viven en el system prompt, que se arma una vez por turno; rehacerlos obligaría a
reconstruirlo entre iteraciones e invalidaría el prompt caching del provider. Es
otra feature, no un olvido.

**Costo I/O**: cada iteración del tool loop hace 2 queries adicionales a SQLite
(checkpoints A y B), más una en la salida (checkpoint C). Con el drainage por
cursor son deltas por índice (`WHERE id > ?`), aún más baratas que el load
completo original — overhead despreciable en la Pi 5.

### `telegram-group-auth`

La matriz de autorización del canal Telegram se separó por contexto. El guardián
único es `TelegramBot._is_authorized(update)`, que compone los dos building blocks
existentes según el tipo de chat:

- **Privado**: filtra por `allowed_user_ids` (lista vacía = todos). Sin cambios.
- **Grupo**: filtra SOLO por `allowed_chat_ids`. `allowed_user_ids` ya **no aplica**
  en grupos — cualquier miembro de un grupo autorizado puede interactuar.
- **`allowed_chat_ids` vacío**: el bot **NO responde en grupos** (solo privados).

**Breaking change de comportamiento** (sin migración de DB ni de config): antes,
`allowed_chat_ids: []` significaba "todos los grupos aceptados" — el código
contradecía su propio docstring. Ahora vacío = ningún grupo. Configs que tenían
`allowed_chat_ids: []` y dependían de responder en grupos **dejan de hacerlo**.

**Paso del operador**: para seguir respondiendo en un grupo, agregar su `chat_id`
a `channels.telegram.allowed_chat_ids` (obtenible con `/chatid` dentro del grupo).

La matriz aplica uniforme a los 4 handlers de mensaje (texto, foto, voz, media
silenciosa). Los **comandos slash** (`/start`, `/clear`, `/scheduler`, etc.) quedan
fuera: siguen siendo admin-only por `allowed_user_ids` vía `_is_allowed`, incluso
en grupos autorizados (`/chatid` mantiene su bypass de `allowed_chat_ids`).

### `group-context-by-chat-id`

> **Superseded por `channel-contextid`**: el campo `is_group` y la dicotomía
> `is_group ? chat_id : username→user_id` de esta nota se eliminaron. Todos los
> canales (privado y grupo) resuelven ahora por `context_id` (`chat_id or user_id`).
> Se conserva como registro histórico.

`RunAgentUseCase._read_user_context` resolvía el archivo de contexto en chats
grupales por **el último emisor humano que escribió antes del flush**
(heurística "last sender wins" de `group_flow.py`, pensada originalmente solo
para resolver `{{CHANNEL.SENDER}}`, ver nota de doc drift en
`per-user-context-files`). Eso era sorpresivo: el contexto inyectado podía
cambiar de turno a turno según quién hubiera hablado último, y el fallback sin
`@username` caía a `ctx.user_id` — que en el path de grupos es el **id del
agente** (`TelegramBotSettings.id`), no un id de usuario real, así que en la
práctica casi nunca resolvía nada.

**Cambio**: un grupo ahora se trata como su propia entidad, identificada por su
`chat_id` (estable), igual que ya hacían el digest de memoria y `agent_state`
(ver `memory-scoped-by-channel-chat` / `agent-state-scoped-by-channel-chat`).
`ChannelContext` suma el campo `is_group: bool = False`
(`core/domain/value_objects/channel_context.py`). `_read_user_context` resuelve:

```
~/.inaki/users/{channel_type}/_common.md      ← siempre, sin cambios
# is_group=True (grupo):
~/.inaki/users/{channel_type}/{chat_id}.md    ← único candidato, SIN fallback
# is_group=False (resto):
~/.inaki/users/{channel_type}/{username}.md   ← preferente
~/.inaki/users/{channel_type}/{user_id}.md    ← fallback
```

Sin fallback a `username`/`user_id` en grupos a propósito: esos campos siguen
poblados (heurística de último emisor) pero ahora SOLO alimentan
`{{CHANNEL.SENDER}}` y afines — no la identidad del grupo. El único lugar que
construye `ChannelContext` para turnos grupales es `group_flow.py:213`
(`_run_group_pipeline`); ahí se setea `is_group=True`. `bot.py:407`
(`_run_pipeline`) es privado-only en la práctica — todo mensaje de grupo (texto,
foto, voz, álbum) pasa por el buffer de `group_flow.py`.

**Sin migración de DB ni cambios de config obligatorios.** `is_group` tiene
default `False` — call sites existentes (CLI/REST, privados) no cambian de
comportamiento. **Paso opcional del operador**: para darle contexto propio a un
grupo, crear `~/.inaki/users/telegram/{chat_id}.md` (chat_id negativo en
Telegram, obtenible con `/chatid` dentro del grupo — ver `telegram-group-auth`).
Sin ese archivo, un grupo solo recibe `_common.md` (si existe).

### `intermediate-persist`

> **Actualizado por `incremental-persist` (2026-07-12)**: el mecanismo de
> acumular-y-persistir-al-final que describe esta nota quedó SOLO para los
> turnos skip-capaces (skip_marker seteado). Los turnos conversacionales
> persisten la narración EN CALIENTE vía `PersistingIntermediateSink`.

Los textos que el LLM emite junto con `tool_calls` durante el tool loop (narración
en vivo — "ok, dejame revisar esto...") se entregaban al canal (Telegram en vivo,
REST/CLI, scheduler) vía `IIntermediateSink.emit()` pero **jamás quedaban en
history.db**: `_execute_turn` solo persistía la respuesta final del turno (la
última llamada del LLM sin `tool_calls`). El usuario veía varios mensajes en el
chat; el agente, en el próximo turno, solo tenía el último en su propio contexto
— podía creer que no había hecho el trabajo que ya había narrado y repetir el
loop completo. Reportado por el usuario 2026-07-01.

Es la imagen especular de `background-delegation` (Defecto 2, aceptado como
diseño): ahí el resultado de una delegación bg-N se persiste pero no se
entrega crudo al usuario. Acá era al revés — se entregaba pero no se
persistía — y a diferencia de ese caso, esto sí era un defecto: nadie decidió
deliberadamente que la narración en vivo debiera perderse.

**Fix**: `RunAgentUseCase._execute_turn` envuelve el `intermediate_sink` recibido
con `RecordingIntermediateSink` (`core/use_cases/_turn_pipeline.py`) antes de
pasarlo a `run_tool_loop`. El wrapper reenvía cada `emit()` al sink real (la
entrega en vivo no cambia) y además lo acumula en `.messages`, en orden. Tras el
loop, bajo el mismo guard `not ephemeral and not skip_persist` que ya gateaba la
respuesta final, `_execute_turn` persiste cada intermedio acumulado como
`Message(role=ASSISTANT)` — en orden, ANTES de la respuesta final.

Cubre los tres canales con un solo cambio: el turno conversacional en vivo
(`TelegramLiveIntermediateSink`), REST/CLI (`BufferingIntermediateSink`,
`adapters/inbound/rest/admin/routers/chat.py`) y los turnos que dispara el
scheduler — `agent_send`, resultados de delegación bg-N — porque
`LLMDispatcherAdapter.dispatch` invoca el mismo `agent.run_agent.execute(...)`
(`adapters/outbound/scheduler/dispatch_adapters.py:150`), no un one-shot.
`RunAgentOneShotUseCase` (subagentes de delegación) queda afuera a propósito:
no pasa `history_store`/`scope` a `run_tool_loop`, no tiene historial propio
que resolver.

**Sin migración de DB ni cambios de config.** No hay cambio de schema — son más
filas `Role.ASSISTANT` de las que ya se escriben hoy. `_tool_loop.py` y
`ToolLoopMaxIterationsError` quedan intactos: como el wrapper acumula en vivo
durante el loop, `.messages` está completo tanto si el turno termina normal
como si corta por `ToolLoopMaxIterationsError` — no hizo falta tocar el
contrato de `run_tool_loop` ni propagar nada a través de la excepción.

### `channel-contextid`

`RunAgentUseCase._read_user_context` resolvía el archivo de contexto per-entidad
con una dicotomía: en grupos por `chat_id` (vía `is_group`), en el resto por
`{username}.md`→`{user_id}.md` (ver `per-user-context-files` y
`group-context-by-chat-id`, ambas superseded). El problema: ese archivo es una
**memoria caliente que el LLM edita a voluntad** — el operador le indica el path en
el system prompt con una variable `{{CHANNEL.*}}`. Y NINGUNA variable existente
coincidía con la clave de LECTURA en todos los contextos: con `{{CHANNEL.USERNAME}}`
divergía en grupos (usaba el último emisor), con `{{CHANNEL.CHATID}}` divergía en
privado (leía por `username`→`user_id`). El LLM escribía en un path y el agente
leía de otro.

**Cambio**: una clave canónica única. `ChannelContext.context_id`
(`@computed_field` = `chat_id or user_id`) es la fuente ÚNICA para la LECTURA
(`_read_user_context` → `candidates = (ctx.context_id,)`) y la ESCRITURA (el LLM,
vía la variable de prompt nueva `{{CHANNEL.CONTEXTID}}`). Misma resolución en
privado y grupo:

```
~/.inaki/users/{channel_type}/_common.md       ← siempre, sin cambios
~/.inaki/users/{channel_type}/{context_id}.md  ← único candidato (context_id = chat_id or user_id)
```

Se **eliminó el campo `is_group`** (quedó huérfano al sacar su único lector). El
`username` sigue poblado pero SOLO alimenta `{{CHANNEL.USERNAME}}`, no el nombre del
archivo. `context_id` nunca es vacío (el validador garantiza `user_id`), así que la
variable siempre resuelve salvo en turnos sin `ChannelContext` (scheduler).

**BREAKING de DATOS (sin auto-migración)**: los archivos privados nombrados por
`@username` (`alberto.md`) dejan de leerse. Paso del operador: `mv
~/.inaki/users/telegram/alberto.md ~/.inaki/users/telegram/<chat_id>.md` y cambiar
la variable del system prompt a `{{CHANNEL.CONTEXTID}}`. En CLI/REST, `context_id`
deriva de `channels.cli.user` (identidad estable) cuando el cliente no manda
`chat_id`; sin ese config, del `session_id` efímero (sin archivo pre-escribible) —
por eso el router usa `user_id = cli_user or session_id`. Sin cambios de DB ni de
config. Ver `docs/contexto-por-entidad.md` y
`docs/prompt_builder.md` (tabla de variables).
