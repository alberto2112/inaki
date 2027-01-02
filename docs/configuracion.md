# Configuración — índice

Puerta de entrada a la config de Inaki. **Este documento no lista campos**: la
referencia de cada parámetro se autogenera desde los docstrings del schema
Pydantic y vive en [`config-reference.md`](config-reference.md).

> **NUNCA** documentes un parámetro fuera de su docstring en el schema
> (`inaki/config/schema/`): de ahí salen `config-reference.md`,
> `global.example.yaml` y la ayuda de cualquier UI de configuración (`inaki gen-docs` los regenera,
> y un test de drift los vigila). Cualquier otra copia nace condenada a divergir.

## Adónde ir

| Necesitás | Documento |
|---|---|
| Qué significa un campo, su tipo y su default | [`config-reference.md`](config-reference.md) — **autogenerado** |
| Relocalizar la instancia, o cómo resuelve un path | [`instance-home.md`](instance-home.md) |
| Dónde viven las bases de datos (`app.data_dir`) | [`instance-home.md`](instance-home.md#appdata_dir--la-raíz-de-las-bases-de-datos) |
| Configurar una tool (API keys de `web_search`, `ideogram`…) | [`tool-config-protocol.md`](tool-config-protocol.md) |
| Memoria caliente e instrucciones por canal (`agents/main/<id>/people/`, `groups/`, `channels/`) | [`contexto-por-entidad.md`](contexto-por-entidad.md) |
| Acotar a qué paths llegan las file tools | [`workspace-containment.md`](workspace-containment.md) |
| Encender Telegram o la app en un agente | [Activar un canal](#activar-un-canal) |
| Transcripción de voz en Telegram | [`transcripcion.md`](transcripcion.md) |
| Endpoints HTTP del daemon | [`admin-api.md`](admin-api.md) |
| Broadcast entre Pis | [`broadcast-smoke.md`](broadcast-smoke.md) |
| Fuentes de conocimiento (RAG) | [`knowledge.md`](knowledge.md) |
| Consolidación y reconciliación de memoria | [`flujo_ejecucion.md`](flujo_ejecucion.md) |
| Reconocimiento facial | [`face-recognition.md`](face-recognition.md) |
| Ruteo de salidas del scheduler (`channel_fallback`) | [`scheduler-spec.md`](scheduler-spec.md) |

## Qué config está usando el sistema

Antes de editar nada, así se le pregunta al sistema **qué config está usando de
verdad**, y de dónde sale cada valor:

```bash
inaki config show --agent dev --origin   # config efectiva + capa de origen
inaki config show --secrets              # qué credenciales están puestas y cuáles faltan
inaki config show --json                 # legible por máquina
inaki config get llm.model --agent dev   # un solo valor efectivo (o un bloque: `llm`)
inaki config web                         # la misma vista, editable, en http://127.0.0.1:6498/admin/config/ui
```

```
   llm.model                modelo-propio   [agent]
   llm.provider             groq            [global]
   llm.temperature          0.7             [default]
🔒 providers.groq.api_key   ********        [global]
```

Tres capas aparecen como origen: `default` (lo que aplica el schema cuando nadie
declara nada), `global` y `agent`. Un valor con origen `default` **no está
escrito en ningún YAML** — por eso leer los ficheros a mano no responde la
pregunta.

**Los secretos siempre salen redactados.** Los campos marcados como credencial en
el schema se emiten como `********`, nunca en claro: la salida está pensada para
pegarse en un issue. `--secrets` la acota a las credenciales, marcando las que
siguen `(sin configurar)` — pero solo de las secciones presentes en la config
efectiva, así no se llena de campos pendientes de features que no usás.

## Qué pasa si algo está mal escrito

Inaki arranca igual. Lo que no reconoce o no valida se **ignora**, rige la capa anterior o el
default, y lo dice nombrando fichero y clave: en el journal (`inaki logs`), en `inaki status`, en la
UI web y por stderr en cualquier comando.

```
Config ignorada — config/global.yaml: llm.temperatura: no existe y se ignora. ¿Quisiste decir 'temperature'?
```

Un agente que no se puede cargar (sin `SOUL.md`, con el YAML roto) se queda fuera y los demás
arrancan. `inaki backup export` se niega mientras haya uno así: la copia saldría incompleta.

**No arranca** (exit 78) cuando seguir sería peor:

- `global.yaml` no se puede leer, o ningún agente carga.
- Está mal escrito un campo cuyo default borra datos, abre otra base, amplía permisos o enciende
  algo que quisiste apagar, incluido un typo en su nombre. Son los que llevan 🛑 en [`config-reference.md`](config-reference.md):
  por ejemplo `backup.retention_days`, `app.data_dir` o `tools.allowed`.
- Lo que no es del schema sino del ensamblado: un provider que no existe, un Telegram encendido sin
  token, dos agentes con el mismo token.

Al **editar** (UI web, `config set`) un error nuevo se rechaza; los que ya estaban en disco no
impiden guardar otra cosa. → `carga-tolerante` en [`migraciones.md`](migraciones.md).

## Editar desde el navegador

`inaki config web` sirve la **misma vista efectiva con origen**, editable por
capa (global, un agente o un sub-agente), sin daemon y sin build step: un solo
HTML dentro del paquete, en loopback. Con el daemon corriendo, la misma página
vive en el admin server (`/admin/config/ui`, con `X-Admin-Key`) y ofrece
recargarlo después de guardar.

**Gestión remota (la Pi desde tu laptop).** El camino es el daemon: en `global.yaml`,
`admin.host: 0.0.0.0` y `admin.auth_key: <una key larga>`, reiniciar, y abrir
`http://<pi>:6497/admin/config/ui` (la página pide la key una vez). El standalone también
puede escuchar fuera de loopback (`inaki config web --host 0.0.0.0`), pero entonces
exige la misma `admin.auth_key` y sin ella no arranca: un editor de credenciales abierto
a la red sin auth no es un default, es un agujero.

Lo que se guarda pasa por el **mismo loader del arranque**: si el resultado no
carga, la capa vuelve a como estaba y el error del loader se muestra tal cual.
Un override de agente se puede volver a "heredar" (borra la clave: manda
global); en la capa global, heredar es volver al default del schema. Los
secretos nunca se muestran: se escriben, y la vista solo dice si están puestos.

La página abre en un resumen de lo que esa capa hace distinto. Al elegir un ajuste se
abre su detalle: el editor, la cadena por defecto → global → agente y la ayuda completa
del schema. Los cambios se acumulan entre capas y se revisan juntos antes de guardar.
Se escribe **una capa por vez, global primero**: si una falla, las anteriores ya
quedaron guardadas, lo pendiente se conserva y el aviso dice cuál no se escribió. En un
agente no aparecen los ajustes que solo valen en `global.yaml` (`app`, `scheduler`, …).

Los prompts (`system_prompt`, `photos.scene.prompt_template` y el del alta de un agente)
tienen un lápiz que los abre en un editor Markdown grande, con barra de formato, tablas y
vista previa. En el `system_prompt` se suma un buscador de variables `{{...}}`: la lista
sale de `PROMPT_VARIABLES` (`inaki/kernel/domain/agent_context.py`), la misma que las
resuelve en el turno. `photos.scene.prompt_template` no resuelve variables, así que ahí
no se ofrecen.

Desde la misma página se crean y borran **agentes** (regulares o sub-agentes) y
**providers**. Borrar un agente borra su `SOUL.md` y su `config.yaml`, credenciales
incluidas, y nada más: historial y memoria quedan. Un agente cuya carpeta tiene algo más que `SOUL.md` y
`config.yaml` (su `ext/`, su memoria caliente en `people/` o `groups/`, sus
`channels/`) no se borra desde acá: el error lo dice. Dos guards que el loader no aplica: no se
borra el `app.default_agent`, ni un provider al que apunte `llm`, `embedding`,
`transcription` o `memories.llm` en cualquier capa; el error dice quién lo usa.

Endpoints: [`admin-api.md`](admin-api.md). Notas de diseño: `config-web` y
`agentes-y-providers-web` en [`migraciones.md`](migraciones.md).

## Los ficheros

| Fichero | ¿Commiteable? | Para qué |
|---|---|---|
| `config/global.yaml` | ❌ no | Config base del sistema **y** registry de credenciales compartidas (`providers.<name>.api_key`, `admin.auth_key`). Modo `600` |
| `agents/main/<id>/SOUL.md` | ✅ sí (sin secretos) | Prompt del agente (cuerpo = `system_prompt`) y su identidad (frontmatter: `name`, `description`). Obligatorio. El `id` es el nombre de la carpeta |
| `agents/main/<id>/config.yaml` | ❌ no | Opcional. Delta del agente sobre `global.yaml`: overrides y canales — tokens incluidos. Modo `600`. No admite `id`/`name`/`description`/`system_prompt` |
| `agents/main/<id>/ext/` | — | Opcional. Extensiones privadas de ese agente (ver [`tools_y_skills.md`](tools_y_skills.md)) |
| `agents/sub/<id>/` | ❌ no | Un sub-agente: mismo `SOUL.md` (con `description` obligatoria) y `config.yaml` opcional. Sin `ext/` |
| `config/tool_config.yaml` | ❌ no | Store del Tool Config Protocol (del daemon, con secretos `enc:`). **No participa del merge** |
| `config/global.example.yaml` (en el repo, no en `~/.inaki/`) | ✅ sí | Referencia canónica autogenerada, sin valores reales |

Entre los YAML, solo el `*.example.yaml` es commiteable. `global.yaml` y los `config.yaml`
de cada agente llevan credenciales vivas — **nunca los commitees**.

## Las 2 capas

La config final de cada agente se arma fundiendo dos ficheros en orden. Cada capa
pisa **solo los campos que declara**; nunca borra un campo heredado por estar ausente.

```
config/global.yaml             (1) base del sistema + credenciales compartidas
    ↓ merge campo a campo
agents/main/<id>/config.yaml   (2) config del agente + sus propias credenciales
    ↓
AgentConfig resuelto y completo
```

La semántica exacta (dict⊕dict funde, lista reemplaza, `null` pisa, sentinel
borra, cambiar de forma entre capas es error) vive **una sola vez**, en
`inaki/config/merge.py`. Es el motor único de los cuatro carriles: carga,
edición de capas, `get_effective_config` y sub-agentes efímeros.

**Secreto es una marca del schema, no un fichero.** Un campo es secreto porque el
schema Pydantic lo dice (`json_schema_extra={"secret": True}`) — eso es lo que lo enmascara en la
UI. No tiene nada que ver con en qué fichero vive. El layout viejo de 4 capas
(`*.secrets.yaml`) se plegó a 2. → `secrets-layer-eradication` en
[`migraciones.md`](migraciones.md).

## Credenciales

No hay fichero de credenciales aparte. El registry vive bajo `providers:` en
`config/global.yaml`, al lado de todo lo demás:

```yaml
providers:
  openrouter:
    api_key: "sk-or-..."
  groq:
    api_key: "gsk_..."
```

Un agente que necesita otra key para el mismo vendor redefine la entrada en su
propio `agents/main/<id>/config.yaml` — el merge completa campo a campo, así que no hace
falta repetir `base_url` ni `type`.

## Activar un canal

**Configurar un canal no es activarlo.** Telegram y el gateway (la app) están activos en un
agente solo si `channels.<canal>.enabled` termina en `true` después del merge. El default es
`false`, y que el bloque exista o tenga un token no enciende nada.

```yaml
# config/global.yaml — defaults para todos, sin encender nada
channels:
  telegram:
    enabled: false
    add_llm_timestamp: true
listeners:
  gateway:            # el servidor de la app: configura, no enciende
    port: 6510

# agents/main/miagente/config.yaml — se enciende donde hace falta
channels:
  telegram:
    enabled: true
    token: "7xxxxxxx:AAF..."
  gateway:
    enabled: true
```

| `enabled` en el global | en el agente | Resultado |
|---|---|---|
| ausente o `false` | ausente | apagado |
| ausente o `false` | `true` | encendido solo en ese agente |
| `true` | ausente | encendido (lo hereda) |
| `true` | `false` | apagado en ese agente |

- **Telegram** necesita además un `token` propio por agente. Encendido sin token, o con el
  token de otro agente que también lo tiene encendido, la carga aborta nombrando los agentes.
  Por eso lo normal es encenderlo en el agente y no en el global.
- **Gateway**: la app muestra los agentes que lo tienen encendido (y que el usuario tiene
  permitidos). `enabled: true` en el global los ofrece todos. El puerto de
  `listeners.gateway` se abre si al menos uno lo tiene encendido; ese bloque no lleva
  `enabled`.
- **`channels.cli`** no lleva `enabled`: solo dice qué usuario habla por la consola.
- Los **sub-agentes** no levantan canales, aunque hereden `enabled: true`.

¿Un bot no responde? `inaki config show --agent <id> --origin` muestra el `enabled` efectivo
y de qué capa sale; el log de arranque deja un `[startup] telegram` (o `gateway`) con
`status=skip` por cada agente que tiene el canal configurado y apagado.

## Agregar un agente

1. Creá la carpeta `agents/main/miagente/` (el nombre de la carpeta es el `id`).
2. Escribí `SOUL.md`: el cuerpo es el prompt; el frontmatter es opcional en `main/`.

   ```markdown
   ---
   name: Mi agente
   description: Asistente para tareas de la casa
   ---
   Sos un asistente doméstico. ...
   ```

3. Si hace falta algo distinto de `global.yaml` (tokens de canal, otro modelo, etc.),
   agregá `config.yaml` solo con esas diferencias:

   ```yaml
   channels:
     telegram:
       enabled: true
       token: "7xxxxxxx:AAF..."
     gateway:
       enabled: true
   ```

   Sin `enabled: true` el canal queda apagado: ver [Activar un canal](#activar-un-canal).

4. Opcional: `ext/` con extensiones privadas de ese agente.
5. Reiniciá el daemon: `inaki reload` (o `sudo systemctl restart inaki`).

El `AgentRegistry` escanea `agents/main/*/` y `agents/sub/*/` al arrancar. No hace
falta registro manual ni tocar código. Para un sub-agente, la carpeta va en
`agents/sub/<id>/` y `description` es obligatoria en el frontmatter. Un mismo `id` en
`main/` y en `sub/` aborta el arranque. Los `agents/*.yaml` y `agents/sub-agents/` del
layout viejo ya no se leen. → `agente-como-carpeta` en [`migraciones.md`](migraciones.md).
