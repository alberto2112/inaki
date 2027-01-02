# Admin API — superficie HTTP del daemon

Referencia de los endpoints que expone el admin server en
`http://{admin.host}:{admin.port}/`. Los campos de config (`admin.host`,
`admin.port`, `admin.auth_key`) están en [`config-reference.md`](config-reference.md).

Por defecto escucha en `127.0.0.1:6497` y habla HTTP sin cifrar: si se expone a la red, la
key y los cuerpos viajan en claro.

Los endpoints exigen la cabecera `X-Admin-Key`: `401` si falta o no coincide, `403` si
`admin.auth_key` no está configurada (el default). Quedan abiertos, sin key:

- `/health`;
- las páginas HTML `/admin/config/ui` y `/admin/backup/ui` (las llamadas que hacen sí la llevan);
- la documentación automática de FastAPI (`/docs`, `/redoc`, `/openapi.json`): describe la
  API, no contiene datos de la instancia.

`inaki config web` es otro servidor, que monta solo `/admin/config/*`; escuchando en
loopback (el default) no pide key.

Un cuerpo o parámetro que no valida responde `422`, salvo donde se indique otra cosa.

Todo `/admin` vive en este servidor — el ruteo es por `agent_id`, no hay un servidor REST por agente.
El canal gateway (la app) sirve `/v1` en su propio listener y nunca monta `/admin`
(ver [`canal-gateway.md`](canal-gateway.md)).

## Endpoints

| Método | Path | Descripción |
|--------|------|-------------|
| GET | `/health` | Ping de salud (sin auth) |
| POST | `/inspect` | Inspecciona el pipeline de prompt de un agente |
| POST | `/consolidate` | Consolida memoria — body `{"agent_id": "X"}` para uno (`404` si no existe, `503` si tiene `memories.consolidation.enabled: false`), vacío para todos los que la tienen encendida |
| POST | `/scheduler/reload` | Recarga el scheduler |
| POST | `/scheduler/run` | Dispara una tarea ahora — body `{"task_id": N}`. Corrida de prueba no destructiva: dispara el trigger una vez sin tocar `status`/`next_run`/`executions_remaining`. `404` si la tarea no existe. Cliente: `inaki scheduler run <ID>` |
| POST | `/admin/reload` | Hot-reload del daemon (cierra canales, recarga config, reinicia). Es el reload MANUAL: descarta los cambios de runtime de `config` (`operation: set`) y los lista en `overrides_descartados` |
| GET | `/admin/status` | El estado de cada canal, contado por el propio canal. Cliente: `inaki status`. Ver [`/admin/status`](#get-adminstatus) |
| GET | `/admin/agents` | Lista los ids de agente registrados |
| GET | `/admin/agent/info` | Metadata del agente (`?agent_id=X` → id, name, description) |
| POST | `/admin/chat/turn` | Manda un turno de chat a un agente |
| POST | `/admin/chat/task` | Tarea efímera oneshot (carga historial, no persiste) |
| GET | `/admin/chat/history` | Devuelve el historial del agente |
| DELETE | `/admin/chat/history` | Borra el historial del agente |
| GET | `/admin/tool/list` | Lista las tools registradas en un agente |
| POST | `/admin/tool/invoke` | Invoca una tool directamente. La admin key cuenta como operador (`operator=True`): pasa las tools `requires_operator`. Excepción: `delegate` con `force_resume` se rechaza, solo vale en respuesta a un mensaje del operador en el chat |
| POST | `/admin/send` | Manda texto/media a un canal desde un agente |
| GET | `/admin/config/agents` | Ids de agentes y sub-agentes, si la UI corre en el daemon y `avisos`: lo que el arranque ignora de los YAML |
| GET | `/admin/config/effective` | Config efectiva con origen y ayuda del schema (`?agent=X`); secretos redactados; `solo_global` marca lo que un agente no puede pisar |
| PUT | `/admin/config/layer` | Edita una capa — body `{"layer": "global\|agent\|sub_agent", "agent_id", "cambios": {path: valor}, "heredar": [path]}`. Valida con el loader del arranque; `422` con el mensaje del loader y la capa intacta si no carga |
| POST | `/admin/config/agents` | Crea un agente (`{agent_id, name, description, system_prompt, sub_agent}`); `201` al crearlo, `409` si existe, `422` si el loader rechaza (no queda carpeta). Escribe `SOUL.md` (prompt, `name`, `description`) y `config.yaml` en `agents/main/<id>/` o `agents/sub/<id>/` |
| DELETE | `/admin/config/agents/{id}` | Borra la carpeta del agente (`?sub_agent=true` para un sub-agente); `404` si no existe; `422` si es el `app.default_agent`, si el loader rechaza (carpeta restaurada) o si la carpeta tiene algo más que `SOUL.md` y `config.yaml` — `ext/`, `people/`, `groups/`, `channels/`, `avatar.webp`… — (`en_uso`: se mueve o borra a mano antes). Sus datos no se tocan |
| GET | `/admin/config/providers` | El registry `providers:` sin credenciales (solo si la `api_key` está puesta) |
| PUT | `/admin/config/providers/{key}` | Crea o edita un provider (`{type, base_url, api_key}`; `api_key` vacía no toca la existente) |
| DELETE | `/admin/config/providers/{key}` | Borra el provider con su credencial; `422` si `llm`, `embedding`, `transcription` o `memories.llm` lo referencian en global o en algún agente |
| GET | `/admin/config/prompt-variables` | Variables `{{...}}` que resuelve el `system_prompt`, con su ayuda: `{variables: [{nombre, doc}]}` |
| GET | `/admin/config/ui` | La UI web de config (HTML, sin auth: los datos los pide con la key) |
| POST | `/admin/backup/exports` | Lanza una exportación en segundo plano; con `password`, incluye las credenciales cifradas. `202` con el job. Ver [Backup](#backup) |
| GET | `/admin/backup/ui` | La pantalla web de copias (HTML, sin auth: los datos los pide con la key) |
| GET | `/admin/backup/exports/{id}/download` | El ZIP de una exportación terminada (adjunto); `404` si no existe, no terminó o caducó |

> `POST /admin/tool/invoke` es la **invocación admin única** de la regla del canal
> THIN: una capacidad se implementa una vez y se expone por use case, tool del
> LLM y esta invocación. Ver [`arquitectura.md`](arquitectura.md).

## Primer arranque (`/setup`)

No es parte del admin server: es un servidor aparte que `inaki daemon` levanta **solo
cuando la instancia no tiene agentes**, en `0.0.0.0:{admin.port}` y por HTTP simple. Al
terminar se cierra y el arranque normal sigue en el mismo proceso (el admin server ocupa
entonces el puerto, en `admin.host`).

La terminal imprime la dirección y un código de seis dígitos de un solo uso. Canjearlo
(`POST /setup/api/unlock`) entrega una cookie de sesión `HttpOnly`, `SameSite=strict`; el
código no admite un segundo canje. Cinco fallos seguidos rotan el código (se imprime el
nuevo) y cierran la entrada 60 s. Sin la cookie, todas las rutas salvo las tres primeras
responden `401`.

| Método | Path | Descripción |
|--------|------|-------------|
| GET | `/setup` | La página (sin sesión: no contiene nada de la instancia). `/` redirige acá |
| GET | `/setup/api/state` | `{authenticated}` (sin sesión) |
| POST | `/setup/api/unlock` | Body `{code}`. `401` código incorrecto, `429` entrada cerrada, `409` código ya usado |
| GET | `/setup/api/options` | Proveedores de IA ofrecidos (`id`, `label`, `hint`, `model` sugerido, `needs_key`) y tonos |
| POST | `/setup/api/llm/test` | Body `{provider, api_key?, base_url?, model}`. Una llamada real al proveedor; `422` con el motivo si no conecta |
| POST | `/setup/api/embedding/test` | Body de `llm/test` + `{embedding: {provider, base_url?, api_key?, model?}}`. Una llamada real al servidor de embeddings; `422` si no conecta o si el modelo no devuelve vectores de la dimensión configurada |
| POST | `/setup/api/finish` | Body de `llm/test` + `{agent_name, tone, user_name, embedding?}`. Sin `embedding` (o `null`) usa el modelo local y arranca su descarga; con él escribe `embedding.provider`/`embedding.model` y la entrada `providers.<provider>` (con `type: openai` si el nombre no es un adapter de embeddings; si se llama igual que el proveedor de IA comparten entrada y clave) y no descarga nada. Escribe el provider, crea el agente (con `channels.gateway.enabled: true`) y el operador, pone `listeners.gateway.host: 0.0.0.0`, genera el certificado del gateway y devuelve el resumen con el emparejado. Idempotente. `422` si algo no es válido (lo escrito se deshace) |
| GET | `/setup/api/pairing?address=` | QR de emparejado (`qr_svg`), `token`, `fingerprint` para otra dirección `https://equipo:puerto` |
| GET | `/setup/api/status` | `{configured, result, model: {state, received, total, error}}`; `state`: `idle`, `downloading`, `done`, `failed` |
| POST | `/setup/api/model/retry` | Arranca o reintenta la descarga del modelo local (la página lo llama al dejar el paso del proveedor con embeddings locales) |
| POST | `/setup/api/start` | La página terminó: el servidor se cierra (necesita config escrita y modelo descargado; sin esta llamada se cierra solo a los 20 s de estar listo) |

La dirección que va al QR es el host con el que el navegador llegó a la página más
`listeners.gateway.port`; si la página se abrió como `localhost`, la IP de red local del
equipo. Es editable en la página.

## Backup

Lo que la tool `backup` no puede llevar: la contraseña y el ZIP. Catálogo, estado y
cancelación son la tool, por `POST /admin/tool/invoke` (`{"agent_id": "<regular>",
"tool_name": "backup", "args": {"operation": "status"}}`). Detalle en
[`backup.md`](backup.md#desde-el-daemon-la-tool-backup-y-adminbackup). Estos endpoints son
del daemon: `inaki config web` no los monta (`404`). Exigen `X-Admin-Key` (salvo la página
`/admin/backup/ui`), y la contraseña viaja en el cuerpo sin cifrado de transporte.

**POST `/admin/backup/exports`** — cuerpo: los campos de la selección de la tool (`agents`,
`sub_agents`, `databases`, `extensions`, `config`, `workspace`, `include_caches`) y,
opcional, `password` (mínimo 8 caracteres) para el nivel sensible. Un cuerpo vacío es la
copia completa sin credenciales.

```json
{"agents": ["bot"], "password": "una contraseña larga"}
```

| Código | Cuándo |
|---|---|
| `202` | Job creado, en `queued`: `{"id": "bk-…", "state": "queued", "selection": {…}, …}` |
| `400` | Cuerpo que no es un objeto JSON, campo desconocido o mal tipado, nombre que no existe en la instancia, contraseña corta, o el daemon deteniéndose |
| `409` | Ya hay una exportación en curso, del daemon o del CLI |

El cuerpo se lee a mano, sin modelo de pydantic, para que ningún error devuelva la
contraseña: los errores pueden citar nombres de campos o de agentes, nunca la contraseña.

**GET `/admin/backup/exports/{id}/download`** — el ZIP como adjunto (`application/zip`,
`nosniff`, `Content-Security-Policy: sandbox`). `404` igual para un id inexistente, un job
sin terminar o fallido, y una copia caducada o borrada.

Al apagar el daemon, uvicorn espera como mucho 5 s a las peticiones en curso
(`timeout_graceful_shutdown`): una descarga lenta no retiene el proceso hasta que systemd lo
mata a los 30 s. En un reload no hay tope: un turno de `inaki chat` que pidió el reload
(`config set`) termina su respuesta.

## Agentes, scheduler e inspección

| Endpoint | Cuerpo o query | Respuesta `200` |
|---|---|---|
| `GET /health` | — | `{"status": "ok"}` |
| `GET /admin/agents` | — | `{"agents": ["dev"]}` |
| `GET /admin/agent/info` | `?agent_id=X` | `{id, name, description}`; `404` si el agente no existe |
| `POST /scheduler/reload` | — | `{"reloaded": true}` |
| `POST /scheduler/run` | `{"task_id": N}` | `{task_id, success, output, error}`; un trigger que falla es `200` con `success: false` |
| `POST /inspect` | `{"agent_id", "mensaje"}` | El resultado del pipeline sin llamar al LLM: digest, skills y tools seleccionadas con sus puntuaciones y `system_prompt`; `404` si el agente no existe |
| `POST /consolidate` | `{"agent_id"}` o vacío | `{"resultado": "…"}` |

## Tools y envío

Los tres responden `404` si el agente no existe.

**GET `/admin/tool/list?agent_id=X`** — `{"tools": [{name, description, parameters_schema}]}`.

**POST `/admin/tool/invoke`** — cuerpo `{"agent_id", "tool_name", "args": {}}`; respuesta
`{tool_name, output, success, error}`. Una tool que no existe o que falla es `200` con
`success: false`.

**POST `/admin/send`** — cuerpo `{"agent_id", "channel", "chat_id", "kind"}` más `text`
(para `kind: "text"`) o `sources` y, opcional, `caption` (para `photo`, `audio`, `video`,
`file` y `album`). `sources` son rutas de ficheros en la máquina del daemon; todos los
`kind` salvo `album` admiten exactamente una. Responde `{sent, channel, chat_id, kind}`.

| Código | `error_code` |
|---|---|
| `404` | `agent_not_found`, `channel_not_registered`, `source_not_found` |
| `422` | `unsupported_kind`, `validation_error`, o cuerpo inválido |
| `503` | `channel_unavailable` |
| `500` | `internal_error` |

## POST `/admin/reload`

```json
// Response 200
{
  "reloading": true,
  "overrides_descartados": ["asistente: llm.model = 'gpt-5-mini'", "global: user.timezone = 'America/Montevideo'"]
}
```

Reinicia el daemon in-place y vuelve a cargar los ficheros de config. Es el reload
**manual**: descarta TODOS los cambios de runtime que la operación `set` de la tool `config` guardó en
memoria, en el momento del pedido (un `set` posterior se rechaza hasta el
reinicio). `overrides_descartados` trae una línea por cada cambio descartado
(`<agente|global>: <path> = <valor>`), o `[]` si no había ninguno. Lo imprime
`inaki reload` y lo usa el `/reload` de Telegram; la UI web de config (botón
"Recargar daemon") llama a este mismo endpoint y descarta igual, pero no muestra el
campo. El reload que dispara `set` NO pasa por acá: conserva los cambios.

El cliente puede perder la conexión cuando el admin server se reinicia; es esperado.

## GET `/admin/status`

```json
// Response 200
{
  "channels": [
    {"channel": "telegram", "agents": ["dev"], "state": "retrying", "detail": "sin red con Telegram (NetworkError)"},
    {"channel": "gateway", "agents": ["dev", "general"], "state": "ok", "detail": "127.0.0.1:6510"}
  ]
}
```

Le pregunta a cada `IChannel` del proceso (`status()`), a todos a la vez y con un tope de 8 s
por canal: uno colgado o roto no tapa a los demás. Telegram tiene una entrada por agente; el
gateway, una sola.

| `state` | Significa |
|---|---|
| `ok` | Funciona. Telegram lo comprueba con un `getMe` en el momento |
| `retrying` | Sin conexión; el canal la recupera solo |
| `error` | No arrancó o se cayó: no vuelve sin intervención |
| `stopped` | No está arrancado |
| `unknown` | El canal no informa su estado, o falló al hacerlo |

`detail` nombra el tipo del error, nunca su texto: el de Telegram puede incluir el token.

## POST `/admin/chat/turn`

```json
// Request body
{
  "agent_id": "dev",
  "session_id": "uuid-del-cliente-cli",
  "message": "Hola, ¿cómo estás?",
  "channel": "telegram",      // opcional — declara el channel_type del turno
  "chat_id": "-1001234"       // opcional — ambos o ninguno, junto a channel
}

// Response 200
{
  "reply": "Estoy bien, ¿en qué te ayudo?",
  "agent_id": "dev",
  "session_id": "uuid-del-cliente-cli",
  "intermediates": []         // narración que el LLM emitió junto a tool calls, en orden; va ANTES de reply
}
```

`channel` + `chat_id` son opcionales y viajan juntos (ambos o ninguno, `422` si
no). Cuando están, el `ChannelContext` usa ese `channel_type` y el turno opera
sobre el scope real de historial `(agent_id, channel, chat_id)` — útil para
simular un turno como si viniera de otro canal. Cuando se omiten, se usa
`channel_type="cli"` y el scope compartido legacy `("", "")`.

El turno cuenta como del operador: pasa las tools `requires_operator`.

Errores posibles: `401` / `403` (autenticación), `404` (agent_id no registrado),
`422` (body inválido), `500` (error interno del agente).

## POST `/admin/chat/task`

Cuerpo `{"agent_id", "message"}` más, opcionales y juntos, `channel` y `chat_id`. Carga el
historial de ese scope como contexto y no persiste el turno; también cuenta como del
operador. Responde `{reply, agent_id, intermediates}`, con los mismos errores que
`/admin/chat/turn`.

## POST `/consolidate`

Con `{"agent_id": "dev"}` consolida solo ese agente (`404` si el agente no
existe, `503` si tiene `memories.consolidation.enabled=false`). Con body vacío
(o sin `agent_id`) consolida todos.

## GET `/admin/chat/history?agent_id=dev`

El historial activo del agente, sin las filas de rol `tool`. `404` si el agente no existe.

```json
// Response 200
{
  "agent_id": "dev",
  "messages": [
    {"role": "user", "content": "Hola", "timestamp": "2026-01-01T12:00:00"},
    {"role": "assistant", "content": "¡Hola!", "timestamp": "2026-01-01T12:00:01"}
  ]
}
```

## DELETE `/admin/chat/history?agent_id=dev`

Devuelve `204 No Content` (`404` si el agente no existe). Borra el historial del agente y
su estado de conversación (afecta a todos los canales: CLI, Telegram, etc.).
