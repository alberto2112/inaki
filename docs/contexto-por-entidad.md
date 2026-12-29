# Contexto por entidad (memoria caliente) — `agents/main/<id>/people/` y `groups/`

Cada turno del agente inyecta un bloque opcional de contexto en el system prompt:
las **instrucciones del canal** que escribe el operador y la **memoria caliente**
que el propio agente mantiene sobre su interlocutor. Las dos viven en la carpeta
del agente:

```
agents/main/<id>/
├── SOUL.md
├── config.yaml
├── channels/<canal>.md                   ← instrucciones del canal (se inyectan ANTES)
├── people/<slug>/hot.md                  ← memoria caliente de un usuario vinculado
├── people/<slug>/digest.md               ← digest de sus recuerdos
├── groups/<canal>/<chat_id>/hot.md       ← memoria caliente de un grupo
└── groups/<canal>/<chat_id>/digest.md
```

## Tres reglas

1. **Lo que un agente sabe de alguien es de ese agente.** Cada agente principal
   tiene sus propias notas y su propio digest; otro agente no las ve. Los
   sub-agentes no conversan y no tienen carpeta de entidades.
2. **Se indexa por identidad, nunca por canal.** Un usuario vinculado (identidad
   `("user", slug)`, ver `inaki users`) es `people/<slug>/` venga por Telegram, por
   el gateway o por el CLI: el agente lo reconoce sea cual sea el canal. Cualquier
   otra identidad —un grupo de Telegram— es `groups/<canal>/<chat_id>/`. Un turno
   sin identidad (el CLI sin `channels.cli.user`) no tiene memoria caliente ni
   digest.
3. **El LLM no arma rutas.** La ruta la calcula una sola función
   (`inaki/kernel/domain/entity_paths.py`) que usan el lector del turno, el
   digest, su regenerador y el reetiquetado. El prompt la recibe resuelta en
   `{{MEMORY.HOT_FILE}}`, la MISMA ruta que el turno lee:

   ```markdown
   Tus notas sobre quien te habla están en `{{MEMORY.HOT_FILE}}` y se inyectan en tu
   contexto. Actualizalas con ediciones puntuales cuando aprendas algo duradero.
   ```

   Si el turno no tiene carpeta de entidad, la variable queda literal (ver
   [`prompt_builder.md`](prompt_builder.md)).

## Instrucciones del canal — `channels/<canal>.md`

Las escribe el operador y el agente solo las lee. Aplican a todo interlocutor del
tipo de canal del turno (`cli`, `telegram`, `gateway`), p. ej. formato de respuesta
("no uses tablas markdown en Telegram, no las renderiza"). Se inyectan **antes** de
la memoria caliente y aunque no la haya. Son por agente: para compartir texto entre
agentes, usá `@include(<archivo>)` (relativo al home de instancia). Solo se leen
cuando el turno llega por un canal; un trigger del scheduler sin canal no las tiene.

## Instrucciones de una conversación

Las escribe una persona para UNA conversación `(agente, canal, chat)`: "en este grupo respondé en
inglés". Se guardan en `history.db` (`conversation_instructions`, tope de 4000 caracteres), no en
la carpeta del agente, y entran al final del system prompt.

| | Memoria caliente (`hot.md`) | Instrucciones de una conversación |
|---|---|---|
| La escribe | el agente | una persona: CLI o app |
| Va con | la persona en todos sus canales, o el grupo | un solo chat o sesión |
| Si se contradicen | | mandan |

```bash
inaki sessions instructions telegram:-1001234567890 --agent ana --set "Respondé en inglés"
inaki sessions instructions telegram:-1001234567890 --agent ana --clear
```

- Valen desde el turno siguiente, sin reiniciar, y también en un recordatorio o un `[bg-N]` que
  vuelve a esa conversación.
- `/clear` y `/new` no las borran; eliminar la sesión en la app, sí.
- Ninguna tool las edita. El agente las lee, pero no las cambia por su cuenta.
- El chat del CLI y un turno REST sin `chat_id` no tienen: su conversación no tiene nombre. Para
  el CLI está `channels/cli.md`.

## Cómo cada canal resuelve la entidad

| Canal | Carpeta de la entidad |
|-------|-----------------------|
| Telegram (privado, usuario vinculado) | `people/<slug>/` (un privado no vinculado no tiene turno) |
| Gateway (usuario vinculado)           | `people/<slug>/` |
| Telegram (grupo)                      | `groups/telegram/<chat_id>/`, `chat_id` del grupo (negativo, p. ej. `-1001234567890`) |
| CLI / REST `/admin/chat/turn`         | `people/<slug>/` con `channels.cli.user: <slug>`; sin él, ninguna |
| REST con `channel` + `chat_id`        | la identidad guardada de esa conversación |

`channels.cli.user` tiene que ser el slug de un usuario registrado: si no lo es, el
arranque lo avisa con un ERROR.

## Detalles

- **Sin fichero → contexto vacío.** No hay fallback global ni warning.
- **Anti path traversal**: un componente vacío, `.`, `..` o con `/` o `\` no
  produce ruta → contexto vacío.
- **Escritura**: el agente escribe `hot.md` con las tools de ficheros (`write_file`
  crea las carpetas con `create_dirs=true`). Con `workspace.containment: strict` esas
  tools solo alcanzan
  el workspace, así que la carpeta del agente queda fuera; con `warn` u `off`, no.
- **Borrar un agente** desde el editor de config falla si su carpeta tiene algo más
  que `SOUL.md` y `config.yaml` (por ejemplo `people/`): sus datos no se pierden
  por accidente.
- **Reetiquetado**: al vincular una puerta, los recuerdos y el digest pasan a la
  identidad del usuario. La memoria caliente no se mueve: un privado no vinculado
  no tiene turno, así que el agente nunca escribió notas para esa puerta.

> El `chat_id` de un grupo se obtiene con `/chatid` dentro del grupo. `inaki inspect`
> muestra el system prompt ensamblado, pero sin canal ni chat, así que
> `{{MEMORY.HOT_FILE}}` sale literal. Para ver el de un turno real, `inaki --debug daemon`
> deja trazas en `<home>/debug/turns/` (con los textos largos recortados).

## Migración

Cortes históricos, del más viejo al actual:

1. **Desde `~/.inaki/USER.md`** (global → por canal/entidad).
2. **Desde `{username}.md` → `{context_id}.md`** (clave estable).
3. **Desde `users/{canal}/{chat_id}.md` → `users/user/{slug}.md`** (identidad de
   usuario, `identidad-de-usuario` en [`migraciones.md`](migraciones.md)).
4. **Desde `~/.inaki/users/` → la carpeta del agente** (`user-data-layout` en
   [`migraciones.md`](migraciones.md)): `users/user/<slug>.md` pasa a
   `agents/main/<id>/people/<slug>/hot.md`, `users/<canal>/<chat_id>.md` de un grupo
   a `groups/<canal>/<chat_id>/hot.md` y `users/<canal>/_common.md` a
   `channels/<canal>.md`. Como cada agente tiene ahora sus propias notas, la
   migración es manual: el operador decide a qué agente va cada fichero.
   `~/.inaki/users/` ya no se lee.
