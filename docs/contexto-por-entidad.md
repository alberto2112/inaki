# Contexto por entidad (memoria caliente) — `~/.inaki/users/`

Cada turno del agente inyecta un bloque opcional de "contexto de la entidad" en
el system prompt. Antes existía un único `~/.inaki/USER.md` global; hoy se
resuelve por canal y por **entidad de conversación**:

```
~/.inaki/users/{channel_type}/_common.md       ← común al canal (se inyecta ANTES)
~/.inaki/users/user/{slug}.md                  ← archivo del usuario vinculado, o bien
~/.inaki/users/{channel_type}/{context_id}.md  ← archivo de la entidad de conversación
(nada)                                         ← si ninguno existe
```

La clave del archivo depende de la **identidad del turno**:

- **Usuario vinculado** (identidad `("user", slug)`, ver `inaki users`): el archivo
  es `users/user/{slug}.md`. Es del usuario del arnés, no de un identificador de
  terceros, así que el MISMO archivo se lee desde cualquier canal (un privado de
  Telegram, el canal Android). `_common.md` sigue siendo el del canal del turno.
- **Cualquier otra identidad** (un grupo, CLI/REST, un turno sin identidad de
  usuario): la clave es `context_id`, la clave estable de la conversación,
  `chat_id or user_id` (`ChannelContext.context_id`). Un grupo no tiene "el"
  usuario, tiene un `chat_id`; los canales que no distinguen chat de usuario
  (CLI/REST) caen a `user_id`.

Esa MISMA clave se expone al LLM como la variable `{{CHANNEL.CONTEXTID}}` (ver
[`prompt_builder.md`](prompt_builder.md)): con un usuario vinculado vale el `slug`,
si no, `context_id`. El directorio, en cambio, NO es siempre `{{CHANNEL}}`: para un
usuario vinculado es `users/user/`. Una instrucción del system prompt que arme la
ruta como `~/.inaki/users/{{CHANNEL}}/{{CHANNEL.CONTEXTID}}.md` solo coincide con lo
que `_read_user_context` lee cuando el turno NO tiene identidad de usuario; con un
usuario vinculado escribiría `users/telegram/{slug}.md`, que nadie lee.

- **`_common.md` — contexto común al canal**: si existe, su contenido se
  concatena **antes** del archivo de la entidad. Pensado para reglas que aplican a
  toda entidad del canal, p. ej. formato de respuesta ("no uses tablas markdown en
  Telegram, no las renderiza"). El prefijo `_` evita colisión con un
  `{context_id}.md`. Se inyecta aunque no haya archivo de entidad.
- **Scope por canal (sin identidad de usuario)**: un mismo `context_id` en
  Telegram ≠ en CLI. Cada canal tiene su propio subdirectorio. `_common.md` es
  SIEMPRE por canal — el de CLI no se hereda en Telegram, tampoco para un usuario
  vinculado.
- **Scope por usuario (con identidad de usuario)**: `users/user/{slug}.md` no
  depende del canal; es la memoria caliente de la persona en toda la instancia.
- **`context_id` es estable, no legible**: la clave es un ID (chat_id/user_id), no
  el `@username`. Se prefirió estabilidad y consistencia lectura/escritura por
  sobre legibilidad — el username muta y no existe en grupos. `username` sigue
  poblado pero SOLO alimenta la variable `{{CHANNEL.USERNAME}}`, no el nombre del
  archivo.
- **Sin archivo → contexto vacío**. No hay fallback global ni warning. Pensado
  para uso doméstico: si una entidad no tiene archivo, el agente la trata sin
  contexto previo.
- **Anti path traversal**: si la clave (`slug` o `context_id`) contiene `/`, `\` o `..`, el candidato
  se descarta → contexto vacío.

## Cómo cada canal resuelve `channel_type` y `context_id`

| Canal | Archivo de la entidad |
|-------|-----------------------|
| Telegram (privado, usuario vinculado) | `users/user/{slug}.md` (un privado no vinculado no tiene turno) |
| Android (usuario vinculado)           | `users/user/{slug}.md` |
| Telegram (grupo)                      | `users/telegram/{chat_id}.md`, `chat_id` del grupo (negativo, p. ej. `-1001234567890`) |
| CLI (admin chat)                      | `users/cli/{context_id}.md`: `chat_id` (si el cliente lo manda) → `channels.cli.user` (si está) → `session_id` (UUID efímero) |
| REST `/chat/turn`                     | igual que CLI |

## Ejemplo de archivo

`~/.inaki/users/telegram/-1001234567890.md` (un grupo) o
`~/.inaki/users/user/alberto.md` (un usuario vinculado):

```markdown
Contexto de esta conversación.
- Stack preferido: Python + hexagonal architecture.
- Idioma: español rioplatense (voseo).
- Evitá disclaimers innecesarios.
```

> El `chat_id` de un grupo se obtiene con `/chatid` dentro del grupo (ver
> `telegram-group-auth` en `CLAUDE.md`). Para ver el `context_id` de cualquier
> turno, `inaki inspect` imprime el prompt final ya resuelto.

## Auto-creación de subdirectorios

El daemon, al arrancar, crea `~/.inaki/users/{channel}/` por cada canal
configurado en cualquier agente (`AgentConfig.channels.keys()`). No hace falta
hacer `mkdir` manual — basta entrar a `~/.inaki/users/` y aparecen los
subdirectorios listos para depositar archivos de contexto.

## Migración

Tres cortes históricos. Los dos primeros, sin auto-migración (uso doméstico):

1. **Desde `~/.inaki/USER.md`** (global → por canal/entidad): el path legacy ya
   **no se lee**.
2. **Desde `{username}.md` → `{context_id}.md`** (clave única): los archivos
   privados nombrados por `@username` dejan de leerse. Renombralos al `chat_id` del
   privado y cambiá la variable del system prompt a `{{CHANNEL.CONTEXTID}}`.

```bash
# si venías de USER.md global:
mv ~/.inaki/USER.md ~/.inaki/users/telegram/<chat_id>.md
# si venías de la resolución por username:
mv ~/.inaki/users/telegram/alberto.md ~/.inaki/users/telegram/<chat_id>.md
```

3. **Desde `users/{canal}/{chat_id}.md` → `users/user/{slug}.md`** (identidad de
   usuario, `identidad-de-usuario` en [`migraciones.md`](migraciones.md)): este SÍ
   se migra solo. Al vincular a un usuario, el reetiquetado
   (`inaki/identity/use_cases/reetiquetar.py`) mueve el archivo de la conversación
   al del usuario, y reintenta al arrancar si quedó a medias. Si el destino ya
   existe NO lo pisa: conserva el origen y loguea un ERROR con las dos rutas para
   que los fusiones a mano. Los archivos de grupo no se mueven.
