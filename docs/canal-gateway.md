# Canal gateway

Referencia del canal `gateway`: la API `/v1` (REST + SSE) que sirve a las apps cliente
(hoy, la app Android; mañana, una web o una iOS). Una
sesión de la app = un contexto; hay sesiones persistentes, una Bandeja para lo proactivo y
chats efímeros cuyo contexto solo vive en el dispositivo. La app vive en otro repo: acá
está lo que el servidor garantiza.

Código: `inaki/channels/gateway/` (el docstring de cada módulo resume su pieza). Config:
[`config-reference.md`](config-reference.md) (`channels.gateway` y `listeners.gateway`).

## Lo esencial

| Tema | Decisión |
|---|---|
| Tier | **Listener global** (`listeners.gateway`, un puerto por proceso) + **config por agente** (`channels.gateway`) |
| Quién abre el puerto | Basta un agente con `channels.gateway.enabled: true` (default `false`, heredable del global). `listeners.gateway` no tiene interruptor: configura el servidor, y si falta rigen los defaults del modelo |
| Exposición | Listener propio en `127.0.0.1:6510` detrás de Cloudflare Tunnel. NUNCA monta `/admin` |
| Identidad | Se empareja canjeando un token de registro de identidad; el canal no importa `inaki.identity` (usa `IIdentityGate`) |
| Servidores | La app los guarda a mano. El servidor no conoce su URL pública; no hay `public_url` |
| Errores | Siempre `{"error": "<clase>", "detalle": "<texto>"}`, clase estable, nunca `str(exc)` |

## Tiers

- **Global**: el listener HTTP, el hub SSE, `gateway.db` y el gestor de turnos se construyen
  UNA vez (`_GLOBAL_CHANNELS` en `inaki/app/assembly.py`, pasada 5), con los agentes que
  tienen el canal activo. Su config está en `GlobalConfig.listeners.gateway`.
- **Por agente**: `channels.gateway` (`enabled`, `add_llm_timestamp`). `enabled: true`
  hace al agente alcanzable desde la app (aparece en `GET /v1/me` de los usuarios que lo
  tienen permitido). El outbound de cada agente se registra en la pasada 3.
- `enabled: true` en `global.yaml` ofrece todos los agentes principales; cada uno se sale con
  `enabled: false`. Un agente con el canal apagado no existe para la app; un usuario solo ve los agentes que
  `ResolvedUser.allows`.

## Seguridad

- **Listener propio** (`host:port`, default `127.0.0.1:6510`). Un `host` no loopback expone el
  servicio directo y la cabecera `CF-Connecting-IP` deja de ser confiable: se ignora y el rate
  limit usa la IP del socket. El arranque lo avisa con un WARNING. Si el `bind()` falla, el
  arranque falla y lo nombra.
- **TLS autofirmado + pin.** El listener sirve siempre HTTPS con un certificado EC P-256
  autofirmado que se genera al primer arranque en `listeners.gateway.tls_dir` (default
  `<home>/data/gateway_tls/`, clave `0600`) y se reutiliza. La app no confía en una CA: el QR
  de emparejamiento lleva el pin (`base64url` sin relleno del SHA-256 del SPKI) y la app acepta
  exactamente esa clave. Borrar el directorio cambia la clave y obliga a re-emparejar cada
  dispositivo. Detrás de `cloudflared`, el túnel llega al origen con `noTLSVerify` y la app ve
  el certificado de Cloudflare (sin pin). Al parar, las conexiones ociosas que no cerraron su
  TLS en 1 s se abortan; una descarga o subida en curso termina antes. Con un `host` no
  loopback uvicorn además ignora `X-Forwarded-For`. Un `cert.pem` sin su `key.pem` no cuenta:
  el arranque regenera los dos (y cambia el pin).
- **Bearer de dispositivo.** El emparejamiento entrega un `token_dispositivo`; el servidor
  guarda solo su sha256 (`gateway.db`, tabla `dispositivos`). El dueño sale del vínculo
  `("gateway", device_id)` en `identity.db`: con `inaki users unlink`, `revoke` o `remove`
  el token deja de servir en la petición siguiente, y el flujo SSE abierto se corta en el
  siguiente latido.
- **Rate limit por IP** (`CF-Connecting-IP` con el listener en loopback, si no el peer del socket):
  - cualquier ruta: `rate_limit_per_minute` (default 60);
  - `/v1/pair`: además 10 por minuto;
  - **canjes fallidos**: 5 por IP y hora, y 30 en total por hora (frena la rotación de IP).
    Hace falta el tope propio porque la identidad cuenta los fallos por *puerta* y cada
    intento de `/v1/pair` estrena un `device_id`: sin él su contador nunca subiría. El cupo
    se reserva antes de canjear y se libera si el canje no fue un fallo.
- **Descargas** (`GET /v1/files/{id}`) solo para el dueño; un fichero ajeno o inexistente es
  un 404 indistinguible.
- **Logs**: INFO no lleva texto del usuario ni del modelo (ver `logs-sin-contenido` en
  [`migraciones.md`](migraciones.md)). `inaki --debug daemon` los muestra.

## Emparejar un dispositivo

1. El operador da de alta al usuario y emite un token: `inaki users add <id> --qr` /
   `inaki users token <id> --qr`. Imprimen el token, dibujan el QR
   `inaki://pair?token=<XXXX-XXXX>&pin=<pin>[&addr=<https://equipo:puerto>]` y la huella para personas (base32 de los 10
   primeros bytes del SHA-256 del SPKI, `XXXX-XXXX-XXXX-XXXX`). Si el canal todavía no generó
   su certificado, el QR lleva solo el token. La huella se imprime siempre que haya
   certificado, también sin `--qr`, y el token que entrega la tool `users` por chat la lleva en
   el mismo mensaje: es lo que hay que comparar al teclear el token a mano.
   `inaki gateway fingerprint` imprime solo la huella.
2. En la app, el usuario escribe a mano la dirección del servidor (`https://`) y escanea el QR
   o pega el token. Un QR con `addr` (codificada como componente de URL) trae la dirección:
   es el que dibuja el primer arranque por navegador (`/setup`, ver
   [`admin-api.md`](admin-api.md)); los de `inaki users … --qr` no la llevan. Con el token pelado, la app muestra la huella y empareja solo si la
   persona confirma que coincide con la del servidor.
3. `POST /v1/pair` canjea el token (`IIdentityGate.redeem`), crea el vínculo
   `("gateway", device_id)` y devuelve el bearer de dispositivo.

Administración (sin daemon, no hay UI de admin en la app): `inaki users add|token|links|unlink|revoke`.
`inaki users links <id>` lista las puertas; `inaki users unlink gateway <device_id>`
corta un dispositivo.

### Quitar un dispositivo

`DELETE /v1/devices/{device_id}` lo usa la app: la persona quita uno suyo de la lista, o quita el
servidor y la app se desvincula a sí misma. Solo sirve con los propios; con el de otro usuario
contesta el mismo 404 que con uno que no existe, también a un operador (para eso está
`inaki users unlink`).

Hace, en este orden: borra el vínculo, contesta `device_unavailable` a las llamadas que esperaban
a ese dispositivo (con `device.tool_cancel` si se pueden cortar), cierra su flujo SSE sin esperar
al latido, y borra lo declarado y la fila. Una petición suya que ya estaba en marcha no lo trae de
vuelta: ni abre otro flujo ni declara herramientas (401). Deja de contar en los chats donde estaba
elegido. Las conversaciones son del usuario y no se tocan. Para volver necesita un token
de registro nuevo.

### Sesiones desde la terminal: `inaki sessions`

Para el operador de la máquina, sobre las sesiones de todos los usuarios y sin daemon:

```bash
inaki sessions create [--user X] [--agent X] [--title T]
inaki sessions find <texto> [--user X] [--limit N]
inaki sessions list [--unread] [--user X] [--limit N]
inaki sessions mark <read|unread> <id|prefijo> [<id|prefijo> ...]
inaki sessions show <id|prefijo> [--limit N]
inaki sessions instructions <id|prefijo|canal:chat_id> [--agent X] [--set T | --file F | --clear]
```

- `create` crea una sesión vacía e imprime su id. `--agent` vale `app.default_agent` por defecto y
  `--user`, el `channels.cli.user` de ese agente. El usuario tiene que existir, no estar revocado y
  tener permitido el agente, y el agente, el gateway encendido. Sin `--title` (1..200), el primer
  turno le pone uno. Necesita que el daemon ya haya creado `gateway.db`.
- Un prefijo vale si es único. `mark` resuelve todos los ids antes de escribir: si uno no
  existe o es ambiguo, no cambia ninguna sesión.
- `find` busca en títulos y mensajes sin distinguir mayúsculas ni acentos. Solo alcanza lo que
  sigue en `history.db`: la retención del historial también recorta la búsqueda.
- `--limit` vale 20 por defecto. Los avisos salen por stderr.
- `instructions` sin opciones muestra las instrucciones de la conversación. `--set`, `--file`
  (`-` lee la entrada estándar) y `--clear` las cambian desde el turno siguiente, con o sin
  daemon. También alcanza a otros canales: `telegram:-100123`. Si con ese chat habla más de un
  agente, o ninguno todavía, hace falta `--agent`.
- `--json` en todos. `mark` devuelve
  `[{"session_id", "titulo", "accion": "read"|"unread", "cambiado": true|false}]`; `instructions`,
  `{"agent_id", "channel", "chat_id", "instrucciones"}`; los demás,
  la sesión de la API más `usuario_id` (y `fragmento` en `find`, `mensajes` en `show`; `null` en
  `mensajes` es que no se pudo leer el historial).
- `create` y `mark` guardan su evento (`session.created`, `unread.changed`), pero corren en otro
  proceso y no pueden repartirlo. Una app desconectada lo recupera con `Last-Event-ID` al volver;
  una conectada en ese momento no ve el cambio hasta volver a consultar las sesiones, y si antes
  recibe un evento posterior, reconectar tampoco se lo trae.

## API `/v1`

Todas las rutas salvo `/v1/pair` exigen `Authorization: Bearer <token_dispositivo>`
(401 `no_autenticado`).

| Método y ruta | Cuerpo / query | Éxito | Errores propios |
|---|---|---|---|
| `POST /v1/pair` | `{token_registro, nombre_dispositivo}` | 200 `{token_dispositivo, device_id, usuario, agentes}` | 401 `token_invalido`, 429 `canjes_agotados` |
| `GET /v1/me` | | 200 `{usuario: {id, nombre, rol}, agentes: [{id, nombre, descripcion, avatar}], capacidades: [...], version}` (`avatar`: versión o `null`; `version`: la del servidor) | |
| `GET /v1/agents/{agent_id}/avatar` | cabecera opcional `If-None-Match` | 200 `image/webp` (con `ETag`), 304 si la versión coincide | 404 `agente_no_encontrado` (inexistente o no permitido), 404 `avatar_no_encontrado` |
| `PUT /v1/agents/{agent_id}/avatar` | imagen cruda (no multipart), tope 2 MB | 200 `{avatar}` (la versión nueva) | 400 `imagen_invalida`, 403 `solo_operadores`, 404 `agente_no_encontrado`, 413 `avatar_demasiado_grande` |
| `DELETE /v1/agents/{agent_id}/avatar` | | 204 (también si no había) | 403 `solo_operadores`, 404 `agente_no_encontrado` |
| `GET /v1/sessions` | | 200 `{sesiones: [...]}` (cada una con `trabajando`) | |
| `POST /v1/sessions` | `{agent_id}` | 201 `{sesion}` | 404 `agente_no_disponible` |
| `PATCH /v1/sessions/{id}` | `{titulo}` (1..200, no vacío) | 200 `{sesion}` | 404 `sesion_no_encontrada`, 409 `bandeja_no_renombrable` |
| `GET /v1/sessions/{id}/messages` | `?before=<id>` \| `?around=<id>` \| `?after=<id>` (excluyentes) `&limit=` (default 50, tope 100) | 200 `{mensajes, siguiente, recientes}` | 404 `sesion_no_encontrada` (también si el agente dejó de estar disponible) / `mensaje_no_encontrado` (`around`), 422 |
| `POST /v1/sessions/{id}/messages` | JSON `{texto, rebobinar_desde?, client_message_id?}` o multipart (`texto`, `files[]`, `voz`, `rebobinar_desde?`, `client_message_id?`) | 202 `{estado, adjuntos?, aviso?, mensaje_id?, client_message_id?}` | 404, 409 `sesion_borrandose`, 409 `turno_en_curso` (rebobinado), 413 `adjunto_demasiado_grande`, 422 (`rebobinado_invalido` si el id no es un mensaje del usuario de la sesión), 503 `servidor_reiniciando` |
| `POST /v1/sessions/{id}/messages/withdraw` | `{client_message_ids: [...]}` (1..100; el primero es el que se edita) | 200 `{retirados: [...]}` | 404, 409 `mensaje_entregado`, 422 |
| `POST /v1/sessions/{id}/cancel` | | 200 `{cancelado}` | 404 |
| `POST /v1/sessions/{id}/read` | `{seq}` (también quita la marca manual) | 200 `{session_id, no_leidos}` | 404 |
| `PUT /v1/sessions/{id}/unread` | `{no_leida: bool}` (fija el estado, idempotente; `true` cuenta al menos 1, `false` lee hasta el final) | 200 `{session_id, no_leidos}` | 404 |
| `GET /v1/sessions/{id}/instructions` | | 200 `{session_id, instrucciones}` (`""` si no tiene) | 404 `sesion_no_encontrada` / `agente_no_disponible` |
| `PUT /v1/sessions/{id}/instructions` | `{instrucciones}` (se recorta, tope 4000; `""` las borra; idempotente; también en la Bandeja) | 200 `{session_id, instrucciones}` | 404, 422 |
| `DELETE /v1/sessions/{id}` | `?consolidar=si\|no` | 200 `{session_id, consolidado}` | 404, 409 `sin_consolidar` (+ `pendientes`), 409 `turno_en_curso`, 502 `consolidacion_fallida` |
| `GET /v1/folders` | | 200 `{carpetas: [{carpeta_id, nombre, posicion, sesiones: [<session_id>...]}]}`, en orden | |
| `POST /v1/folders` | `{carpeta_id, nombre, posicion}` (el id lo pone la app, 1..64 `[A-Za-z0-9_-]`; nombre 1..200; idempotente) | 200 `{carpeta}`: la nueva, o la que ya hay con ese id o ese nombre | 422 |
| `PATCH /v1/folders/{id}` | `{nombre?, posicion?}` (al menos uno) | 200 `{carpeta}` | 404 `carpeta_no_encontrada`, 409 `carpeta_existente`, 422 |
| `DELETE /v1/folders/{id}` | | 204 (también si no estaba) | |
| `PUT /v1/sessions/{id}/folder` | `{carpeta_id: <id> \| null}` (obligatorio; `null` la saca; idempotente) | 200 `{session_id, carpeta_id}` | 404 `sesion_no_encontrada` / `carpeta_no_encontrada`, 409 `bandeja_sin_carpeta` |
| `GET /v1/events` | cabecera `Last-Event-ID` | stream SSE | |
| `GET /v1/files` | `?session_id=&kind=image\|video\|audio\|document&origin=user\|agent&q=&order=newest\|oldest&before=<cursor>&after_file=<file_id>&limit=` (default 50, tope 100) | 200 `{ficheros, siguiente}` (más nuevo primero salvo `order=oldest`) | 404 `fichero_no_encontrado` (`after_file`), 422 `solicitud_invalida` |
| `GET /v1/files/{file_id}` | | 200 el fichero | 404 `fichero_no_encontrado` |
| `GET /v1/files/{file_id}/thumb` | | 200 JPEG (lado mayor 320 px) | 404 `fichero_no_encontrado`, 404 `miniatura_no_disponible` |
| `POST /v1/ephemeral/turn` | multipart (`datos` + `files[]`/`voz`) o JSON puro | stream SSE | 404 `agente_no_disponible`, 409 `eph_id_en_uso`, 413, 422, 503 |
| `DELETE /v1/ephemeral/{eph_id}` | | 204 | 404 `efimera_no_encontrada`, 500 `borrado_fallido` |
| `PUT /v1/device/toolset` | `{platform, name?, tools: [<declaración>...], agents: {<agent_id>: {tools: [...], shared_with_operators?: bool}}}` (ver [Declaración](#declaración); tope 50 tools) | 200 `{tools, agents, ignored: {tools: [{name, reason}], agents: [...], grants: {<agent_id>: [{name, reason}]}}}` (lo aceptado y lo ignorado) | 422 |
| `GET /v1/devices` | `?agent_id=` (opcional) | 200 `{devices: [{id, name, platform, connected, last_used, current, tools}]}`: los del usuario, el que pregunta primero; `tools` son las que otorgó a ese agente (`[]` sin `agent_id`); `platform` es `null` si no anunció nada; `last_used` es su última petición (ISO 8601 UTC) o `null`. Además, `shared_devices: [{id, name, platform, connected, tools, owner: {id, name}}]`: los que otros operadores comparten con ese agente (`[]` si quien pregunta no es operador o no dice el agente) | 404 `agente_no_disponible` |
| `DELETE /v1/devices/{device_id}` | | 204: lo desvincula (ver [Quitar un dispositivo](#quitar-un-dispositivo)) | 404 `dispositivo_no_encontrado` (no existe o no es del usuario) |
| `GET /v1/sessions/{id}/devices` | | 200 `{device_ids}`: los elegidos en ese chat que se pueden seguir eligiendo | 404 `sesion_no_encontrada` |
| `PUT /v1/sessions/{id}/devices` | `{device_ids: [...]}` (tope 20; reemplaza la elección) | 200 `{device_ids}` | 404 `sesion_no_encontrada` / `dispositivo_no_encontrado` (no es del usuario ni de los `shared_devices` de ese agente; no cambia nada), 422 |
| `PUT /v1/device/agent-tools`, `PUT /v1/device/tools` | (cualquiera; retiradas) | | 410 `anuncio_retirado` (y borra lo otorgado por ese dispositivo) |
| `POST /v1/device/tool-calls/{call_id}` | `{status: "ok", result}` o `{status: "error", error, detail?}` | 204 | 404 `llamada_desconocida`, 409 `llamada_resuelta` |
| `POST /v1/device/tool-calls/{call_id}/image` | el JPEG crudo (tope 10 MB); solo una tool con `result: "image"` | 204 | 404 `llamada_desconocida`, 409 `llamada_resuelta`, 413 `imagen_demasiado_grande`, 422 `imagen_invalida` / `llamada_sin_imagen` |

Errores genéricos de cualquier ruta: 404 `no_encontrado`, 405 `metodo_no_permitido`, 422
`solicitud_invalida` (campo y motivo, sin echar el valor), 429 `limite_excedido` (con
`Retry-After`), 500 `error_interno` (solo la clase va al log). Un error puede traer campos
extra además de `{error, detalle}` (hoy: `pendientes` en `sin_consolidar`).

Notas de forma:

- Avatar del agente (`<carpeta del agente>/avatar.webp`, un solo fichero por agente
  principal). `avatar` en `/v1/me` y en el emparejado es la versión (12 hex del sha256 del
  fichero guardado) o `null`: la app descarga de nuevo solo cuando cambia. El `GET` manda
  `ETag: "<versión>"`, `Cache-Control: private, no-cache` (revalida siempre, sin bajar el
  cuerpo si no cambió), `nosniff` y el mismo CSP que los ficheros. `PUT` y `DELETE` son
  solo de operadores: se resuelve primero el agente (404 si no existe o el usuario no lo
  tiene permitido, así un no-operador no sondea agentes) y luego el rol (403). Toda subida
  se reencoda (EXIF, recorte cuadrado centrado, 512×512, WebP); lo que Pillow no decodifica
  (un SVG incluido) es 400. El tope de 2 MB se corta con `Content-Length` y mientras se lee.
  La dependencia `require_operator` (`gateway/auth.py`) es el mismo chequeo
  (`ensure_operator`) para rutas que no necesiten el 404 previo.
  Sin daemon también se gestiona por CLI, con la misma implementación (`IAgentAvatars`):
  `inaki agents avatar set <agent_id> <imagen>` (imprime la versión nueva) e
  `inaki agents avatar rm <agent_id>`; no hace falta recargar el daemon, el `GET` lee el
  fichero en cada petición.

- Una sesión es `{session_id, agent_id, tipo, titulo, creada, actualizada, no_leidos}`, con
  `tipo` `persistente` | `bandeja` y `titulo` `null` mientras no lo tenga. `trabajando` solo
  sale en `GET /v1/sessions`.
- Un mensaje `tool` lleva `tool_ok` (`true`/`false`: si la tool terminó bien). Falta en los
  guardados antes de `resultado-de-tools`: no se sabe.
- `GET .../messages` pagina hacia atrás por id de fila; `siguiente` es el cursor (`null` = no
  hay más). Los mensajes tienen la misma forma que el evento `message.created`, para que el
  cliente deduplique por `id`. Omite los `user` que no escribió la persona (`origin` en
  `history.db`: prompt de una tarea del scheduler, resultado `[bg-N]`); siguen en el
  historial como contexto del agente. Una página puede traer menos de `limit` mensajes y
  `siguiente` igual sigue siendo válido.
- `POST .../messages` responde 202 en cuanto el mensaje está guardado en `history.db`: el
  turno corre en una tarea que posee el canal, no la petición. `estado` dice qué pasó con el
  mensaje: `iniciado` (turno lanzado), `encolado` (hay un turno en vuelo), `depositado`
  (guardado sin turno), `comando` o `duplicado`. Con voz
  sin transcripción hay `aviso`. Si no se pudo guardar, la petición falla y no hay turno.
- **`client_message_id`** (opcional, 1..64 caracteres `[A-Za-z0-9_-]`, p. ej. un UUID): el id
  que la app le pone a su mensaje ANTES de enviarlo. No reemplaza a `id`, que lo pone el
  servidor y es el que ordena. Se guarda con el mensaje y vuelve en la respuesta (con
  `mensaje_id`, su fila), en `message.created` y en `GET .../messages`. Un segundo envío con
  el mismo id en la misma sesión responde 202 `{estado: "duplicado", mensaje_id,
  client_message_id}` y no hace nada más: no rebobina, no guarda ficheros, no transcribe, no
  repite un comando ni corre un turno. Así la app puede reenviar ante la duda. Sin el campo,
  la respuesta y los mensajes son los de siempre. Lógica en `channels/gateway/resends.py`.
- **`capacidades`** (en `GET /v1/me`): lo que este servidor acepta y uno anterior rechazaría
  (un campo JSON desconocido es 422). Hoy, `client_message_id`, `message_queue` (ver
  [Mensajes en cola](#mensajes-en-cola)), `folders` (las rutas de carpetas),
  `device_toolsets` (`/v1/device/toolset` y la elección de dispositivos) y `device_removal`
  (`DELETE /v1/devices/{id}`, y `last_used` y `agent_id` opcional en `GET /v1/devices`). Un
  servidor sin la clave no tiene ninguna.
- **Carpetas**: agrupan la lista de sesiones y son las mismas en todos los dispositivos del
  usuario. El nombre es único por usuario, porque la app une por nombre las carpetas de varios
  servidores: cada servidor guarda solo sus sesiones. Una sesión está en una carpeta como
  máximo; la Bandeja, en ninguna. Borrar una carpeta no borra sus sesiones, y borrar una sesión
  la saca de su carpeta. `posicion` ordena (menor primero; a igual posición, por nombre) y la
  decide la app. Si la carpeta está plegada es cosa de cada dispositivo y no llega acá. Lógica
  en `channels/gateway/folders.py`.

## SSE: `GET /v1/events`

Un flujo por dispositivo, con los eventos de todos los dispositivos del usuario.

| Tipo | Durable |
|---|---|
| `folders.changed`, `message.created`, `messages.taken`, `messages.truncated`, `messages.withdrawn`, `session.created`, `session.updated`, `session.deleted`, `turn.finished`, `turn.failed`, `unread.changed` | Sí: llevan `id:` (`seq` por usuario) y se persisten ANTES de repartirse |
| `turn.started`, `turn.thinking`, `turn.intermediate`, `tool.started`, `tool.finished`, `inflight.ack`, `secret.notice`, `resync`, `server.restarting` | No: se reparten y se olvidan, sin `id:` |
| `device.tool_call`, `device.tool_cancel` | No, y van SOLO a los flujos de un dispositivo (ver [Tools de dispositivo](#tools-de-dispositivo)) |

- **`data`**: los eventos de una sesión llevan `session_id`, y además `message.created`,
  `message`; `messages.taken` y `messages.withdrawn`, `ids` y `client_message_ids`;
  `messages.truncated`, `desde_id`; `turn.failed`, `error_clase`; `turn.intermediate` y
  `secret.notice`, `text`; `tool.started`, `name`; `tool.finished`, `name` y `ok`;
  `unread.changed`, `no_leidos`. `session.created` y `session.updated` llevan `{session}` (la
  sesión, en vez de `session_id`); `folders.changed`, `resync` y
  `server.restarting`, `{}` (`folders.changed` solo avisa: la app vuelve a pedir
  `GET /v1/folders`). La forma de
  `device.tool_call` y `device.tool_cancel` está en [Tools de dispositivo](#tools-de-dispositivo).
- **`Last-Event-ID`**: al reconectar el servidor reenvía los durables posteriores. Si el id es
  inválido, cayó fuera de lo retenido (`event_retention_hours`, default 72) o es mayor que el
  último asignado (el servidor se restauró de un backup), envía `resync`:
  la app vuelve a leer el estado completo.
- **`secret.notice`** (`{session_id, text}`): un token de registro que entrega la tool
  `users`. No se guarda en `history.db` ni en `eventos` y no se repite; la app lo muestra
  en un aviso hasta que la persona lo cierra. Sin ningún dispositivo conectado, o si la
  sesión ya no existe, la entrega falla y el token se invalida.
- **Heartbeat**: un comentario `: ping` cada `sse_heartbeat_seconds` (default 20). En ese
  latido también se verifica que el vínculo siga vigente.
- **`server.restarting`** lo emite `stop()` antes de cerrar los flujos.
- **Backpressure**: un cliente que no consume (1000 eventos sin leer) se corta; al reconectar
  recupera lo durable.
- Formato: `event: <tipo>\ndata: <json>\nid: <seq>\n\n` (el `id` solo en durables).

## Turno persistente

Scope de conversación `(agent_id, "gateway", session_id)`, identidad `("user", usuario_id)`,
`is_operator = role == operator`. El canal guarda el mensaje en `history.db` ANTES de
anunciarlo, con el scope libre u ocupado, y el turno recibe su fila (`execute(...,
user_row_id=<id>)`). Lo que se escriba después de esa fila mientras el turno arranca o se
analiza una foto (otro mensaje, la respuesta de un comando) no lo deja sin contestar. El
`message.created` del usuario siempre lleva su `id` y ya se puede leer en `GET .../messages`.
Por eso no usa `dispatch_inbound_turn` (el de Telegram), que con el scope libre deja que lo
guarde el kernel, más tarde.

Orden de eventos de un turno que corre:

```
message.created (usuario) · session.updated · turn.started
· [turn.thinking · tool.* · turn.intermediate]*
· message.created (asistente) · session.updated · turn.finished   (o turn.failed en vez del cierre)
```

Cada `session.updated` lleva la fecha y los no leídos tras ese mensaje (la lista de la app).

- **Rebobinar** (`rebobinar_desde`, en el mismo `POST .../messages`): el id de un mensaje
  `user` de esa conversación. Ese mensaje y todo lo posterior desaparece (filas de
  `history.db`, ficheros asociados y sus eventos `message.created`) y después arranca el
  turno normal con el texto nuevo. Los dispositivos del usuario reciben el durable
  `messages.truncated` `{session_id, desde_id}`. Con un turno vivo responde 409
  `turno_en_curso` (no cancela nada); si el id no es una fila `user` de la sesión, 422
  `rebobinado_invalido`; en ambos rechazos no se borró nada. El `agent_state` no se toca y lo
  ya consolidado en memoria se queda. Lógica en `channels/gateway/rewind.py`.

- **Ocupado**: un mensaje con el scope ocupado se persiste como `encolado` y se incorpora al
  turno en curso (`message.created` del usuario + `inflight.ack`). `GET /v1/sessions` marca
  `trabajando`. Ver [Mensajes en cola](#mensajes-en-cola).
- **Cancelar**: `POST .../cancel` cancela el turno vivo de esa sesión.
- **`trabajando`** lo suelta solo la tarea que lo puso: una tarea vieja que termina no libera
  la marca de la nueva.
- **Fallo**: `turn.failed` lleva `error_clase` (`cancelado`, `timeout`, `max_iterations` o
  `exception`; nunca el texto de la excepción).
- **Reinicio**: durante `stop()` un mensaje nuevo recibe 503 `servidor_reiniciando`; el
  drenaje espera los turnos en vuelo y su entrega.

## Mensajes en cola

Un mensaje del usuario puede estar guardado sin que el agente lo haya leído. Lo dice el campo
`entrega`, en `message.created` y en `GET .../messages`:

| `entrega` | Qué pasa con él |
|---|---|
| ausente | El agente ya lo leyó, o lo lee ahora porque es el que arranca el turno |
| `encolado` | Llegó con el scope ocupado: espera a que el turno vivo lo drene. Se puede retirar |
| `depositado` | Se guardó sin turno (un fichero sin instrucción, una voz sin transcribir): lo lee el próximo turno |

- **`messages.taken`** `{session_id, ids, client_message_ids}`: el agente acaba de leerlos. Sale
  antes de la llamada al LLM que los incluye. También lo publica un turno de fondo (scheduler,
  `bg-N`) que lea la cola de la sesión.
- **Retirar** (`POST .../messages/withdraw`): saca de la cola mensajes que el agente no leyó,
  para que la app los edite y los vuelva a enviar. Si el agente ya leyó el PRIMERO, 409
  `mensaje_entregado` y no se retira nada; uno posterior que ya se leyó queda como está y no
  vuelve en `retirados`. Un id que no está cuenta como retirado: reintentar es seguro. Se van
  la fila, sus ficheros y su `message.created` guardado, y sale el durable
  **`messages.withdrawn`** `{session_id, ids, client_message_ids}`. Lógica en
  `channels/gateway/withdraw.py`. El servidor no sabe de ediciones ni pausa nada: lo que se
  edita vive en el teléfono.
- **Reenvío**: la respuesta `duplicado` lleva `entrega` si el mensaje sigue sin leer.
- **Al terminar un turno**, si quedó algo `encolado` corre otro turno que lo contesta, después
  de la respuesta anterior. También si el turno falló o se canceló; no durante el apagado.
  Lo que un reinicio dejó en la cola lo lee el próximo turno de la sesión, antes que el mensaje
  que lo arrancó.
- Lo `encolado` no entra en el contexto de un turno ni en la consolidación de memoria hasta que
  se lee. En `history.db` es la columna `delivery`.

## Comandos slash

Un texto puro (sin ficheros ni voz) que empieza por un comando conocido no es un turno: el
canal lo responde sin LLM, guarda el comando y su respuesta en la sesión (dos
`message.created`, sin `turn.started`/`turn.finished`) y responde `estado: "comando"`. Un
`/algo` que no es un comando va al LLM como texto. Lógica en `channels/gateway/commands.py`;
los atajos de `config` se comparten con Telegram (`shared/config_shortcuts.py`).

| Comando | Operador | Invitado |
|---|---|---|
| `/help` | lista los siete, en markdown agrupado (Modelo, Tareas programadas, Copias de seguridad, Sistema) | lista `/model`, `/effort`, `/temperature`, `/help` (grupos Modelo y Ayuda) |
| `/model [[provider] modelo]`, `/effort [nivel\|off]`, `/temperature [valor]` | ver (`config get`) o cambiar (`config set`, efímero) | solo ver; con argumentos, "Solo lectura" |
| `/scheduler list\|show\|enable\|disable\|run [id]` | sí | "no está disponible para tu rol" |
| `/backup export [agentes=todos\|a,b] [subagentes] [extensiones] [datos] [config] [workspace]`, `/backup send <id>` | copia de agentes (por defecto, el de la sesión), entregada en esa misma sesión (atajo de la tool `backup`) | "no está disponible para tu rol" |
| `/reload` | reinicia el daemon y descarta los cambios de runtime | "no está disponible para tu rol" |

`/backup` es lo que manda la pantalla de exportar de la app, a la Bandeja del agente.
`agentes=` elige qué agentes copiar: `todos` (la instancia entera, también los que no usan
la app) o una lista separada por comas (la pantalla ofrece los de `/v1/me`). Sin `agentes=`
se copia el agente de la sesión. Cada palabra incluye una parte; la que falta no viaja:

- `subagentes` y `extensiones`: los que esos agentes usan (`"needed"`, que resuelve el
  servidor con la misma regla que las sugerencias del catálogo);
- `datos`: sus bases recortadas a sus filas (historial, recuerdos, tareas, ficheros de la
  app, usuarios vinculados); con `todos`, enteras;
- `config`: `global.yaml` sin credenciales;
- `workspace`: con `todos`, entero; si no, solo los ficheros que citan.

No hay cachés: el modelo de embeddings solo pesa cientos de MB, y en una copia de algunos
agentes las demás solo sumarían lo que es de todos. La tool espera la
copia hasta un minuto dentro del mismo POST y entrega el ZIP en la sesión. Si sigue en curso,
la respuesta dice cómo pedirla (`/backup send <id>`). Más grande que
`listeners.gateway.max_agent_file_mb`, no se envía: se descarga desde la web de
administración. → `backup-android`

## Entrega proactiva

Lo que el agente dice por su cuenta (recordatorios, `bg-N`, `channel_send`) llega por
`GatewayChannelOutbound` + `ProactiveDelivery`. El `chat_id` del destino es:

| Destino | Dónde cae |
|---|---|
| `gateway:<usuario>/<sesion>` | esa sesión (el recordatorio agendado desde ella vuelve vía `ChannelContext.reply_to`) |
| `gateway:<usuario>` | la **Bandeja** del agente para ese usuario (sesión fija, título no editable, se recrea sola) |
| `<sesion>` pelada | lo que manda la cola de `bg-N` (`task.chat_id` es la sesión) |

Una sesión borrada, ajena o de otro agente no se pierde ni se filtra: cae en la Bandeja con
una nota que dice por qué. El dueño de una sesión ya borrada se recupera de
`conversation_identity`, que el borrado no toca.

## Media

- `POST .../messages` acepta JSON `{texto}` o `multipart/form-data` con `texto`, `files` /
  `files[]` (hasta 10) y `voz` (0..1). El tope `max_upload_mb` (default 50, por debajo de
  los 100 MB de Cloudflare) se hace cumplir dos veces: con `Content-Length` antes de leer y
  mientras se lee (un cliente puede mentir o mandar `chunked`). Pasado el tope, 413.
  Texto: máximo 20 000 caracteres. `voz` no se combina con ficheros (422).
- **Almacén**: `<workspace>/gateway/<sha256>.<ext>`; un fichero en disco por contenido y una
  fila por adjunto de cada (usuario, sesión), con un `file_id` aleatorio, que es lo único que
  sale al cliente. El nombre declarado es solo una etiqueta: nunca decide la ruta.
- **Referencias `file:<file_id>`**: la ruta del servidor NUNCA sale hacia la app. Todo texto
  que le llega (`message.created` y su replay, `GET .../messages`, `turn.intermediate`, la
  respuesta del asistente) trae cada ruta de un fichero que guardó el canal como
  `file:<file_id>`, el mismo id que sirve `GET /v1/files/{file_id}` (p. ej.
  `@photo gato.jpg (image/jpeg) at file:Xy3...`; `@analysis (for file:Xy3...): ...`). Una sola
  función (`messages.rewrite_paths`) hace la reescritura en el borde; `history.db`
  conserva la ruta real porque la necesita el agente.
- **Forma de cada adjunto** (`adjuntos`, en el historial REST, en el SSE `message.created` y
  en la respuesta del `POST`): `{file_id, nombre, mime, tamano}` y, solo para imágenes cuyas
  dimensiones se conocen, `ancho` y `alto` (enteros, píxeles, ya aplicada la orientación EXIF).
  Las claves faltan —no van en `null`— cuando no se saben (PDF, audio, vídeo, SVG, imagen
  corrupta). Se calculan con Pillow al crear la fila de
  `ficheros` (subida de la app y entrega del agente) y viven en las columnas nullable
  `ficheros.ancho` / `ficheros.alto`. No hay `duracion_ms`: ningún decodificador de
  audio/vídeo es dependencia declarada del proyecto.
  Suma `origen` (`usuario` | `agente`, quién lo envió; columna nullable `ficheros.origen`) solo
  cuando se conoce: las subidas y las notas de voz son `usuario`, lo que entrega `send_file` es
  `agente`; una fila anterior a la columna se rellena al arrancar desde el rol de su mensaje en
  `history.db` y queda sin la clave si no se pudo resolver.
- **`adjuntos` por mensaje**: la asociación fichero→mensaje se guarda al escribir el mensaje
  (`ficheros.mensaje_id`, la fila de `history.db`). Dos subidas de los mismos bytes en una
  sesión son dos adjuntos: cada mensaje lista en `adjuntos` su propio `file_id` y su
  `file:<file_id>` es el suyo (comparten fichero en disco, no id). Si la asociación no se
  conoce (el mensaje no se encontró al escribirlo, o la fila es anterior a la columna), el
  historial reparte esos ficheros por ruta: el más viejo de cada ruta al mensaje más viejo de
  la página que la nombra, uno por mensaje. Una fila que solo REFERENCIA un fichero (el
  `@analysis` de una foto con el turno ocupado) no lo lista en `adjuntos` y usa el id más
  nuevo de esa ruta.
- **Envío de ficheros del agente (`send_file`)**: la tool agnóstica de canal
  (`inaki/tools/builtin/send_file.py`) entrega un fichero del workspace al chat del turno
  por el outbound del canal (`ctx.channel_type` en el `ChannelOutboundRegistry`). Parámetros
  como los de `send_to_telegram`: `content_type` (`photo|audio|voice|video|file|album`; `voice` llega a la app como `@audio`), `filename`
  (path, o lista para `album`) y `caption` opcional; mismo guard de contención al workspace.
  En el gateway el destino es `ctx.reply_to` (`"<usuario>/<sesion>"`), nunca la `session_id`
  pelada; el fichero se COPIA al almacén (`file_id` nuevo) y la app lo recibe como
  `message.created` con `adjuntos`. Se registra en todo agente con outbound de gateway y/o
  Telegram (`_wire_send_file`); `send_to_telegram` sigue igual. Falla sin entregar nada, con
  `retryable=false`, cuando: el turno es efímero (`ChannelContext.ephemeral`; fuera de alcance
  por ahora), el canal no declara ese `content_type` en `capabilities()`, o un fichero pesa más
  de `listeners.gateway.max_agent_file_mb` (default 150; cada fichero de un álbum cuenta por
  separado; solo rige para el gateway). Un turno sin remitente (`agent_send` del scheduler, `[bg-N]`)
  no tiene `ChannelContext`: entrega a la conversación del turno (`TurnScope`; en el gateway,
  la sesión pelada). Sin conversación tampoco, falla sin entregar nada (nota
  `ficheros-desde-tareas` en [`migraciones.md`](migraciones.md)).
- **Artifacts / lienzos (`send_artifact`)**: una página web que la app muestra dentro del
  chat. El agente arma una carpeta en su workspace (p. ej. `artifacts/<slug>/`) con
  `index.html` en la raíz y sus assets con rutas relativas; la tool
  (`inaki/tools/builtin/send_artifact.py`) la empaqueta en `artifacts/<slug>.iart` (un ZIP,
  v1 sin manifest; se sobrescribe en cada envío y la carpeta se conserva para editarla y
  reenviarla) y lo entrega como un `file` más por el MISMO núcleo de entrega que `send_file`
  (`inaki/tools/builtin/file_delivery.py`: destino, topes, rastro y errores). El
  empaquetador (`artifact_packager.py`) exige `index.html` en la raíz, resuelve la carpeta
  con contención `strict` sea cual sea la del agente, rechaza la raíz del workspace,
  cualquier enlace simbólico y lo que no sea un fichero normal, y acota a 500 ficheros y
  100 MB sin comprimir; el `.iart` resultante cuenta contra `max_agent_file_mb`. El ZIP es
  determinista (entradas ordenadas, fecha y permisos fijos): el mismo contenido da los
  mismos bytes y el almacén por sha256 lo deduplica. El gateway lo guarda con mime
  `application/vnd.inaki.artifact+zip` (por la extensión `.iart`; el registro de formatos
  propios es `_OWN_MIMES` en `files.py`, la identidad del formato vive en
  `inaki/shared/artifact.py`), y en `adjuntos` sale como cualquier fichero: la app lo
  detecta por el `mime` y lo descomprime y muestra ella. La red dentro del artifact está
  permitida. Telegram lo recibe como un documento `<slug>.iart`.
- **Voz**: se transcribe con `TranscribeAudioUseCase` si el agente tiene `transcription` activo
  (`transcription.enabled`). El bloque `@audio`
  de la gramática queda siempre; sin transcripción no hay turno (se deposita con `aviso`:
  `voz_deshabilitada`, `audio_demasiado_grande` o `transcripcion_fallida`).
- **Foto**: con `process_photo` y el slot de turno ya tomado antes del análisis, como en
  Telegram; sin `process_photo`, la foto va como bloque plano y corre el turno. **Varios
  ficheros**: un `@album` sin análisis, que corre el turno. **Un fichero que no es foto**: con
  caption corre el turno; sin caption se deposita sin turno.
- **Descarga**: `GET /v1/files/{file_id}`. Audio, vídeo e imagen salen `inline`; el resto,
  `attachment`. **Un SVG nunca sale inline** (puede llevar script) y todas las respuestas
  llevan `X-Content-Type-Options: nosniff` y `Content-Security-Policy: sandbox; default-src 'none'`.
- **Mensajes alrededor de uno** (para "ir al mensaje" desde la biblioteca): además de `before`,
  `GET /v1/sessions/{id}/messages` acepta `around=<id>` (ese mensaje con hasta `limit // 2`
  más viejos y el resto más nuevos; si los viejos se acaban antes, los nuevos ocupan su lugar) y
  `after=<id>` (los `limit` mensajes justo después). Los tres son excluyentes entre sí (422
  `solicitud_invalida`). Toda página sale del más nuevo al más viejo, con `siguiente` (el
  `before` de la página más vieja, o `null`) y `recientes` (el `after` de la página más nueva, o
  `null` cuando llega al último mensaje; siempre `null` sin `around`/`after`). En `around` y
  `after` los dos cursores son exactos (no se deducen del tamaño de la página); `before` conserva
  su regla de siempre. Un `around` que no es una fila de la sesión es `404 mensaje_no_encontrado`;
  un `after` desconocido solo devuelve las filas con id mayor. Los mensajes que no escribió la
  persona siguen sin listarse y la asociación de adjuntos es la misma.
- **Biblioteca**: `GET /v1/files` lista SOLO los ficheros del usuario que tienen sesión, del
  más nuevo al más viejo por `(creado, rowid)` (índice `ficheros(usuario_id, creado)`). Cada
  item es el adjunto (`file_id`, `nombre`, `mime`, `tamano`, `ancho`/`alto` y `origen` si se
  conocen) más `session_id`, `mensaje_id` (entero o `null`) y `creado` (ISO-8601 con offset,
  tal como se guardó). `kind` sale del mime (`image/*`, `video/*`, `audio/*`; todo lo demás es
  `document`); `origin` es `user` | `agent` (equivale a `origen` `usuario` | `agente`; las filas
  de origen desconocido solo salen sin ese filtro); `q` es una subcadena del nombre sin
  distinguir mayúsculas (vacío = sin filtro). `siguiente` es un string opaco (la posición de
  la última fila) que se pasa tal cual como `before`; `null` = no hay más. Un valor inválido
  (`kind`, `origin`, `limit < 1`, cursor que no es nuestro) es 422; un `limit` mayor que 100 se
  acota a 100, como en los mensajes.
  `order=oldest` da la vuelta al orden (del más viejo al más nuevo; `newest` es el default) y
  el cursor sigue valiendo en ese mismo orden. `after_file=<file_id>` empieza justo después de
  ese fichero en el orden pedido, con los filtros que se pasen: con
  `session_id&kind=audio&order=oldest` son los audios siguientes de la sesión (la reproducción
  en cascada de la app). Un fichero que no es del usuario (o sin sesión) es 404
  `fichero_no_encontrado`; junto con `before` es 422. Cada item lleva `voz` (booleano): si llegó
  como nota de voz (la parte `voz` del multipart, columna `ficheros.voz`). Las filas anteriores
  a esa columna (`NULL`) no se reescriben: se reconocen al leerlas como un audio llamado
  `voice.m4a`, el nombre con el que la app sube sus notas de voz.
- **Miniaturas**: `GET /v1/files/{file_id}/thumb` solo para imágenes que Pillow abre. JPEG con el
  lado mayor a 320 px (una imagen más chica no se agranda), orientación EXIF aplicada y la
  transparencia compuesta sobre blanco. Mismos 404 que la descarga para un fichero ajeno,
  inexistente o ya no presente en disco; un vídeo, audio, documento, SVG, imagen corrupta o de
  más de 50 millones de píxeles responde `404 miniatura_no_disponible` (la app muestra un
  icono; no hay miniaturas de vídeo, falta ffmpeg). Se genera al primer pedido y se guarda en
  `<directorio de gateway.db>/gateway_thumbs/<sha256>.jpg` (clave = contenido, así que no
  caduca; cuelga de `app.data_dir`, no del workspace del agente). Se borra cuando se borra el
  último fichero con ese contenido (borrar la sesión, rebobinar, descartar una subida).
  Respuesta con `Cache-Control: private, max-age=31536000, immutable`.
- Salidas del agente: todos los `OutboundKind`.

## Chat efímero

El contexto vive en el dispositivo: la app manda el historial en cada turno y el servidor no
guarda nada de él.

- `POST /v1/ephemeral/turn`: `datos` = `{agent_id, eph_id, historial, estado, texto, device_ids?}`
  (`device_ids`: los [dispositivos elegidos](#qué-ve-el-agente-en-un-turno)). Corre
  `execute_injected` (comparte `_execute_turn` con el turno persistente) y cuenta el turno
  por el stream de la PROPIA petición: `turn.started · [turn.thinking · tool.* ·
  turn.intermediate]* · final` (o `turn.failed`), sin `id:` y sin pasar por el hub.
  Los intermedios llevan `eph_id` en lugar de `session_id`; `final` y `turn.failed` no llevan ninguno de los dos.
- **Nada persiste**: ni `history.db`, ni la respuesta, ni logs con contenido. La memoria es de
  solo lectura. El tracer es una lista de permitidos (`ContentlessTracer`): nombres de
  tool, contadores y banderas, nunca texto.
- **Adjuntos y voz**: `eph_id` son de 8 a 64 caracteres `[A-Za-z0-9_-]`. A diferencia del
  turno persistente, una voz que no se puede transcribir rechaza la petición con 422
  (`voz_deshabilitada`, `audio_demasiado_grande` o `transcripcion_fallida`).
- **Validación del historial** (422 explícito, el servidor no recorta en silencio):
  `historial_demasiado_grande` (más de 500 mensajes o `datos` sobre 2 MB) o
  `solicitud_invalida` (forma, rol `system`, campos `thinking`/`provider_content`, texto
  sobre 20 000). Los roles admitidos son `user`, `assistant`, `tool` y `tool_result`.
- **Lo que deja rastro se rechaza al ejecutar** (`without_trace`): `memory` create/update/delete,
  `scheduler` create/update/delete/enable/disable/run, `backup` export/cancel/send y `delegate`
  en TODOS sus modos (un hijo correría con las tools del padre sin la restricción). Sigue libre,
  por decisión: `background_tasks(cancel)`,
  `write_file` y los envíos a otros canales.
- **Mensajes en vuelo**: lo que llega a tiempo se incorpora en el mismo turno (checkpoints del
  kernel) y recibe `inflight.ack`. Lo que llega cuando el turno ya cierra se une con `\n` y
  corre otro turno en el MISMO stream antes del `final` (hasta 3 encadenados). El resto vuelve
  en el `final` como `no_incorporados` (**cadena**, no lista). Si el turno falla o se cancela,
  `turn.failed` devuelve ese texto igual: un mensaje con `inflight.ack` nunca se pierde.
- **`final`**: `{respuesta, mensajes_nuevos, estado, no_incorporados?, titulo?}` (`titulo`, solo
  en el primer turno).
- **Rutas en un efímero**: tampoco salen (`final`, `mensajes_nuevos`, `no_incorporados`,
  `turn.failed`, `turn.intermediate`). Un adjunto efímero no tiene `file_id` ni se descarga:
  su ruta sale como `file:<nombre en disco>` (`<hex>-<nombre>.<ext>`, único por subida).
- **Adjuntos temporales**: `<workspace>/gateway/efimeras/<eph_id>/`, sin dedupe ni fila. Se
  borran con `DELETE /v1/ephemeral/{eph_id}` o por el barrido de TTL
  (`ephemeral_attachment_ttl_hours`, default 24). Todo borrado pasa por una compuerta
  (hijo directo de la raíz, nombre con forma de `eph_id`, ni la ruta ni su padre symlink).

## Borrar una sesión

`DELETE /v1/sessions/{id}?consolidar=si|no`:

1. La sesión se marca "borrándose": un mensaje que llegue durante el borrado recibe 409
   `sesion_borrandose`, y uno que llegue después, 404.
2. Sin `consolidar` y con datos sin consolidar: **409 `sin_consolidar`** con `pendientes: N`,
   sin cancelar el turno vivo ni borrar nada (la app pregunta).
3. Se cancela el turno vivo de ESA sesión y se espera (409 `turno_en_curso` si no termina).
   Sin `consolidar`, si había turno se vuelve a medir lo pendiente (409 `sin_consolidar`).
   `consolidar=si` consolida solo esa conversación antes de borrar; `consolidar=no` borra sin
   aprender. Si consolidar falla: 502 `consolidacion_fallida` y no se borra.
4. Se borran `history.db` (el scope y sus instrucciones), las filas de ficheros (el fichero en disco solo si
   ninguna otra fila lo usa: el almacén es por sha256), los eventos durables, el cursor de
   leído, los dispositivos elegidos y la fila de la sesión, y se emite `session.deleted`.

Se conservan los recuerdos ya consolidados y `conversation_identity`. Las delegaciones `bg-N`
en vuelo de esa sesión NO se cancelan: su resultado cae en la Bandeja con una nota.

## Tools de dispositivo

Cada dispositivo es un proveedor remoto de tools para el agente, y es él quien las DECLARA: nombre,
descripción, parámetros, esperas. El servidor no conoce ninguna de antemano, así que un cliente
nuevo (otro sistema, un aparato de la casa) ofrece herramientas sin tocar el servidor. Hoy las apps
declaran `notify`, `get_location`, `send_sms`, `listen_sms`, `find_contact` y `take_photo`
(Android), `run_on_user_computer` (escritorio) y `take_screenshot` (las dos).

El código: `toolsets.py` valida lo declarado, `devices.py` (`DeviceHub`) guarda los anuncios y hace
las llamadas, `turn_devices.py` decide qué dispositivos usa un turno y `device_tools.py`
(`DeviceToolSource`) arma las tools de ese turno. Cada agente con `channels.gateway` activo registra
su fuente, que no es una lista fija: se consulta al empezar cada turno (`ITurnToolSource`, ver
[`semantic-routing.md`](semantic-routing.md#tools-of-a-single-turn)).

### Declaración

`PUT /v1/device/toolset` lleva TODO: las tools y a qué agentes se otorgan. La app lo manda en cada
(re)conexión del SSE y en cada cambio. Es una foto y pisa la anterior. Se guarda en `gateway.db`
(`herramientas_dispositivo`) y se borra con el dispositivo; no entra en un backup.

```json
{"platform": "fridge", "name": "Nevera de la cocina",
 "tools": [{"name": "fridge_temperature", "description": "Temperature inside the fridge, in °C.",
            "parameters": {"type": "object", "properties": {}}, "routing_keywords": "nevera, frigo"}],
 "agents": {"ada": {"tools": ["fridge_temperature"], "shared_with_operators": false}}}
```

| Campo de una tool | Qué es | Si falta |
|---|---|---|
| `name` | `[a-z][a-z0-9_]{0,63}` | obligatorio |
| `description` | Lo que lee el modelo (tope 4000 caracteres) | obligatorio |
| `parameters` | JSON Schema de tipo `object`, sin `$ref`, y sin `anyOf`, `oneOf`, `allOf`, `not` ni `enum` en la raíz (tope 16 KB y 8 niveles) | obligatorio |
| `routing_keywords` | Palabras para el routing semántico; el modelo no las ve (tope 2000) | `""` |
| `result` | `json`, o `image`: contesta con un JPEG en `.../image` | `json` |
| `timeout_seconds` | Cuánto se espera la respuesta (tope 20 minutos, todo incluido) | 30 |
| `timeout_arg` | `{name, default}`: el argumento cuyos segundos se suman a la espera | ninguno |
| `retryable_errors` | Las clases de error que el modelo puede reintentar | `[]` |
| `interruptible` | El dispositivo sabe cortarla a mitad (`device.tool_cancel`) | `false` |
| `shareable` | Un operador puede usarla en el dispositivo de otro usuario (`owner`) | `false` |

- `name` es cómo se llama el dispositivo para el usuario y para el agente (1 a 100 caracteres, sin
  contar los espacios de los extremos). Reemplaza al del emparejamiento; si falta, conserva el que
  tenía.
- Una tool mal declarada se ignora con su motivo en `ignored.tools` y las demás valen. Un campo
  desconocido DENTRO de una tool se ignora (una app más nueva puede mandarlo); en el resto del
  cuerpo es 422.
- `device`, `owner` y `question` son argumentos del servidor: una declaración que los usa se ignora
  (`reserved_argument`).
- Otorgar una tool sin declararla se ignora (`not_declared`). Otorgar una con el nombre o un alias de
  una tool del agente, también (`reserved_name`): **nadie pisa una tool del servidor**.
- Se ignora (`ignored.agents`) el agente que no declara el canal o que el usuario no tiene permitido,
  el mismo filtro que `/v1/me`.
- Los ajustes de la app (`sms_silent`, `sms_contacts_only`) nunca viajan.
- Los anuncios de antes, `PUT /v1/device/agent-tools` y `PUT /v1/device/tools`, contestan
  `410 anuncio_retirado` y borran lo otorgado por ese dispositivo.

### Qué ve el agente en un turno

Lo que los dispositivos EN USO le otorgaron a ÉL y están conectados. Depende de dónde viene el turno:

| El turno viene de | Dispositivos en uso |
|---|---|
| Un chat de la app | El último que escribió en él + los elegidos en ese chat |
| Un recordatorio o una tarea que vuelve a un chat | Los mismos |
| Un chat donde nadie escribió ni eligió, u otro canal (Telegram) | Todos los conectados del usuario |
| Un turno sin usuario vinculado (un grupo, el scheduler) | Ninguno |

Quién escribió sale del token de la petición, no del cuerpo. La elección se guarda por chat
(`dispositivos_sesion`) y NO otorga nada: solo elige entre lo que ya estaba otorgado. En el chat
efímero viaja como `device_ids` en `datos`.

**La misma tool en varios dispositivos en uso.** Si la definición es la misma, el agente ve UNA tool
con un argumento `device` que lista los nombres (dos iguales llevan `(2)`). Si lo omite, va al
dispositivo que escribió; si ese no la ofrece, `device` es obligatorio. Un nombre que no está en la
lista es `invalid_args` y no ejecuta nada. Si las definiciones difieren, ve una por dispositivo, con
el nombre de este en el de la tool (`temp_kitchen`) y al principio de la descripción.

**El dispositivo de otro operador.** En un chat de la app, un operador puede elegir también un
dispositivo que OTRO operador comparte con ese agente (`shared_devices`). En cada turno se comprueba que
los dos sigan siendo operadores activos y que el dispositivo siga compartiendo; cada llamada vuelve a
mirar lo compartido y lleva `requested_by`. El agente lo ve con el nombre de su dueño (`Pixel (Ana)`) y
nunca es el destino por defecto: aunque sea el único, `device` es obligatorio. Vale también en un
recordatorio que vuelve a ese chat: quien comparte acepta que se use sin nadie delante.

**El texto de otro, solo si se eligió.** La definición entra en las instrucciones del modelo, así que la
que ve el agente la escribió un dispositivo del usuario del turno o uno que él eligió así en ese chat. Por
eso, sin elegirlo, un operador usa `owner` en una tool que solo otros comparten si alguno de sus
dispositivos, aunque esté apagado, declaró una con ese nombre.

### Llamada y respuesta

1. **Llamada.** El dispositivo elegido recibe un transitorio `device.tool_call` con
   `{call_id, tool, args, agent: {id, name}, expires_at}` (solo sus flujos, vía
   `EventHub.publish_to_device`). `tool` es siempre el nombre que declaró. Si se desconectó a mitad
   del turno o dejó de otorgarla, la llamada falla al instante: `device_unavailable` o `not_granted`.
   Ninguno de los dos se reintenta, diga lo que diga la declaración.
   **Otro dueño.** Una tool `shareable` acepta `owner` opcional: el nombre (sin mayúsculas ni tildes)
   o el id de OTRO usuario, buscado entre los activos de `identity`. Ninguno → `unknown_owner`;
   varios → `ambiguous_owner` con nombres e ids (se repite con el id); si es el propio usuario, la
   llamada de siempre. Si no, quien pide debe ser operador (`not_operator`; un `guest` nunca llega al
   dispositivo de otro) y el destino es el dispositivo de ese usuario que otorgó la tool a ese agente
   Y la comparte (`shared_with_operators`), conectado más recientemente: otorgada pero sin compartir →
   `not_shared`; sin otorgar → `not_granted`. La espera y el tipo de resultado son los que declaró el
   destino. Si en el chat hay elegido un dispositivo de ese usuario, va a ese; con varios, `device` dice cuál, y un nombre que no es de los suyos es `invalid_args`. El evento lleva además `requested_by: {id, name}` para que la app muestre quién pidió la
   llamada.
2. **Respuesta.** `POST /v1/device/tool-calls/{call_id}`: solo el dispositivo al que fue la
   llamada; id desconocido, vencido o de otro dispositivo → 404; una segunda respuesta → 409
   (hasta `expires_at`; después, 404). Una tool con `result: "image"` contesta bien con la imagen en
   `.../image`; sus errores van por la ruta de siempre. La imagen queda en `device/` del
   workspace del agente y el modelo recibe `{path, description}`: la descripción es del
   describer de escena (`photos.scene`), guiada por el argumento `question`, que no viaja al
   dispositivo. Sin describer, o si falla, llega `note` en su lugar.
3. **Espera.** Al vencer, `device_timeout`. Si la tool es `interruptible`, un `/stop` o el vencimiento
   mandan `device.tool_cancel` `{call_id}` al dispositivo de la llamada. Si no tiene flujo abierto en
   ese momento, el aviso se pierde.

El dispositivo comprueba por su cuenta el permiso, los argumentos y sus políticas (solo contactos,
confirmación, interruptores); el servidor no las replica. El log lleva tool, dispositivo, resultado y
duración, nunca los `args` ni el `resultado`.

### Lo que declaran las apps

Las reglas de cada tool son de la app. Las que importan al leer el servidor:

- **`send_sms`** nunca declara un error reintentable: el SMS pudo salir. `listen_sms` tampoco: la
  suscripción pudo quedar hecha. `find_contact` y las capturas solo declaran `device_timeout`.
- **`listen_sms`** (`start`, `stop` o `list`) suscribe al agente a los SMS de un número, 24 h por
  defecto y 21 días como máximo. La suscripción vive solo en el teléfono: el servidor no la guarda ni
  la conoce. El teléfono crea para ella una sesión persistente con sus instrucciones y manda cada SMS
  como un mensaje normal de esa sesión; el agente contesta con `send_sms`. No es `shareable`.
- **`run_on_user_computer`** ejecuta un comando de shell en el ordenador donde el usuario tiene la app
  de escritorio. No es `shell_exec`, que corre en el servidor: por eso el nombre dice dónde. Su espera
  son 120 s para que la persona confirme, más el `timeout` del comando, más 10 s de margen
  (`timeout_seconds` 130 y `timeout_arg`). Es la única `interruptible`: un corte mata el comando. No
  declara errores reintentables: el comando pudo ejecutarse. Es `shareable`: si el dueño la dejó «sin
  preguntar», tampoco pregunta cuando la pide otro operador.

## Títulos

Una llamada corta al `llm` del agente, sin tools, sobre el primer intercambio. En una sesión
persistente corre en segundo plano y llega como `session.updated`; en un efímero viaja en el
`final` y el servidor no lo guarda. Un fallo no rompe el turno: no hay título y se loguea solo
la clase de la excepción.

## Instrucciones por sesión

Cada sesión persistente (y la Bandeja) puede tener instrucciones propias. No son del canal:
viven en el `history.db` del agente (`conversation_instructions`), como las de cualquier otra
conversación, y el kernel las suma a todo turno de la sesión, también a un recordatorio o un
`[bg-N]` que vuelven a ella. Qué son y cómo conviven con la memoria caliente está en
[`contexto-por-entidad.md`](contexto-por-entidad.md#instrucciones-de-una-conversación).

El canal pone la API (`GET`/`PUT /v1/sessions/{id}/instructions`) y las borra con la sesión
(`instructions.py`). Un turno efímero no tiene. Cambiarlas no publica ningún evento: valen desde
el turno siguiente.

Una versión anterior las guardaba en `gateway.db` (`instrucciones_sesion`). El arranque del canal
pasa a `history.db` las que queden, sin pisar las nuevas; las de un agente que no tiene el canal
activo esperan ahí hasta que lo tenga.

## Para extender el canal

- Los errores se levantan como `ErrorApi(status, error, detail, extra)`; la app decide por
  `error`. Una clase nueva es parte del contrato con la app.
- Todo evento nuevo declara si es durable o transitorio en `hub.py` (`publish` lo valida).
- Un fichero que sale al cliente pasa por `GET /v1/files`: no sirvas rutas del disco.
