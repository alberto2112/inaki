# Copias de seguridad (`inaki backup`)

`inaki backup export` empaqueta los datos de la instancia en un ZIP: entera o la parte que
elijas, sin credenciales salvo que pidas el nivel sensible, que las cifra con una
contraseña. La importación todavía no existe: el formato ya trae lo que necesita para
restaurar una copia y para añadir agentes a otra instalación (notas `backup-export` y
`backup-selective` en [`migraciones.md`](migraciones.md)).

```bash
inaki backup inspect                   # qué hay: tamaños, filas por agente, dependencias
inaki backup export                    # → <home>/backups/inaki-backup-<host>-<fecha>.zip
inaki backup export --agent bot        # un agente con sus datos (ver "Exportar una parte")
inaki backup export --include-caches   # también las cachés reconstruibles
inaki backup export --include-sensitive  # también las credenciales, cifradas
inaki backup export -o /media/usb      # otra carpeta de salida
```

La carpeta de salida no puede ser una de las carpetas que se exportan (la raíz de un
workspace, por ejemplo): la copia arrastraría los backups anteriores, y el export se niega
con un mensaje. Una subcarpeta sí vale: queda excluida de la copia.

Funciona con el daemon corriendo o parado. Antes de empaquetar valida la config con el
mismo loader del arranque: una instancia que no arranca no se exporta.

## Desde el daemon: la tool `backup` y `/admin/backup`

Con el daemon corriendo, la misma exportación se lanza en segundo plano por dos puertas
que comparten la lógica (`inaki/app/backup_service.py`):

- **La tool `backup`**, solo del operador, desde una conversación ("hacé un backup del
  agente bot") o con su cliente `inaki tool backup`. Operaciones: `catalog` (lo mismo que
  `inaki backup inspect`), `export`, `status`, `cancel` y `send`. La selección son los campos
  `agents`, `sub_agents`, `databases` y `extensions` (listas de nombres: vacía es ninguno,
  sin el campo son todos), `config`, `workspace` (`all`, `referenced`, `none`) e
  `include_caches`. `sub_agents` y `extensions` aceptan además `"needed"`: los que usan los
  agentes elegidos, con la misma regla que las sugerencias del catálogo (a quién delega, qué
  sub-agente consolida o reconcilia sus recuerdos, qué extensión provee las tools de
  `tools.pinned` y `tools.allowed`). Solo se sugiere a partir de los agentes principales.
- **`POST /admin/backup/exports`** y **`GET /admin/backup/exports/{id}/download`**, para lo
  que una tool no puede llevar: la contraseña del nivel sensible y el ZIP. Ver
  [`admin-api.md`](admin-api.md#backup).

```bash
inaki tool backup --json '{"operation": "export", "agents": ["bot"]}'
inaki tool backup -a operation=status
inaki tool backup -a operation=cancel -a job_id=bk-1a2b3c4d5e6f
```

- `export` devuelve al instante un job `bk-<12 hex>` en `queued`. `status` lo sigue:
  `running`, `done`, `failed`, `cancelled` o `interrupted`, con tamaño, avisos, lo que no
  viajó, la caducidad y, si el ZIP sigue en el servidor, la ruta de descarga.
- **Ninguna contraseña pasa por la tool.** La tool no tiene ese parámetro y rechaza el que
  no declara, en vez de descartarlo en silencio: lo que ve el modelo queda en el historial.
  Las credenciales cifradas solo salen del CLI (`--include-sensitive`) o del POST.
- Una exportación a la vez: el mismo `flock` que el CLI. Mientras una corre, venga del
  daemon o del CLI, `export` se rechaza al pedirla.
- Un `/reload` no corta una exportación en curso: los jobs son estado del proceso, como los
  overrides de `config`. Detener el daemon la cancela (espera 10 s) y queda `interrupted`,
  sin ZIP. Si el proceso muere sin poder hacerlo (SIGKILL, OOM), el siguiente arranque marca
  `interrupted` lo que quedó a medias y lo avisa en el log.
- El estado de cada job vive en `<home>/backups/jobs/<id>.json` (0600): la selección, el
  resultado y el error, nunca la contraseña ni contenido de la instancia.
- El catálogo del daemon sí sugiere extensiones: sabe qué extensión compartida registró cada
  tool. `inaki backup inspect` no lo sabe sin ejecutar los `manifest.py`.

### Recibir la copia en la conversación (`send`)

"Mandame una copia del agente bot": `export` con `send: true` espera al job hasta un minuto y
entrega el ZIP como fichero en la conversación que lo pidió (en la app, la sesión; en
Telegram, el chat). `send` con un `job_id` entrega una copia ya hecha.

- Se entrega **dentro de la misma llamada**, por el núcleo de `send_file` (`FileDelivery`):
  mismo destino, mismo dueño único de la fila del historial. Nada se empuja después desde
  fuera del turno. Si la exportación tarda más que la espera, el resultado lo dice
  (`sent: false`, sigue `running`) y un `send` posterior la entrega.
- Antes de lanzar nada se comprueba que la conversación pueda recibir un fichero: fuera de
  una conversación (`inaki tool backup`) o en una efímera, `export` con `send` falla sin
  crear el job. Una tarea programada (`agent_send`) sí tiene conversación: la de su
  `output_channel`, y ahí llega el ZIP.
- Rige el tope de peso del canal (`listeners.gateway.max_agent_file_mb` en la app): una
  copia más grande no se envía, sigue en el servidor y se descarga desde la web.
- Nunca con datos sensibles: la contraseña no pasa por la tool.
- La pantalla de exportar de la app manda el slash `/backup export …` a la Bandeja del
  agente: ver [`canal-gateway.md`](canal-gateway.md#comandos-slash).

## La pantalla web (`/admin/backup/ui`)

El daemon sirve una pantalla para hacer copias sin CLI: `http://<host>:<puerto del admin>/admin/backup/ui`,
enlazada desde la web de config (`/admin/config/ui`), con su mismo aspecto. Pide la
`X-Admin-Key` igual que esa.

El admin server habla HTTP sin cifrar y por defecto solo escucha en `127.0.0.1`
(`admin.host`). Si se expone a la red, la key, la contraseña de los datos sensibles y el
ZIP viajan en claro: usa una red de confianza o un túnel cifrado.

- **Atajos**: «Copia completa», «Un agente con sus datos» (el agente, sus sub-agentes y
  extensiones sugeridos y sus bases recortadas, workspace solo con lo que cita) y «Solo
  configuración» (`global.yaml`, carpetas de agentes y extensiones; sin bases ni workspace).
  Después se ajusta casilla a casilla en «Elegir uno a uno».
- **Sugerencias**: lo que un agente elegido probablemente necesita (un sub-agente al que
  delega, una extensión que provee una tool suya, `identity`), con el motivo y un botón
  para añadirlo.
- **Datos sensibles**: el interruptor abre la misma advertencia que el CLI. Rechazarla lo
  deja apagado; aceptarla pide la contraseña dos veces. La contraseña solo viaja en el
  `POST`, no se guarda en el navegador y el formulario la borra cuando la copia se acepta.
- **Copias**: la lista de exportaciones con su estado (se actualiza sola mientras alguna
  corre), tamaño, caducidad, avisos y lo que no viajó; «Descargar» y «Cancelar».
- La descarga pide el ZIP con la key en una cabecera y lo guarda como fichero: un enlace no
  puede mandar la cabecera, y la key en la URL quedaría en el log de accesos.
- La pantalla no tiene lógica propia: catálogo, estado y cancelación son la tool `backup`
  (`POST /admin/tool/invoke`, con el primer agente principal) y la exportación es `POST
  /admin/backup/exports`. La pantalla no importa: la importación todavía no existe.

## Retención (`backup.retention_days`)

Cada copia de `<home>/backups` caduca a los `backup.retention_days` días de creada (7 por
defecto) y se borra al empezar la siguiente exportación a esa carpeta, sea del daemon o de
`inaki backup export`. Desde que caduca no se descarga, aunque siga en disco hasta esa
exportación. La retención solo mira `<home>/backups` y solo
ficheros `inaki-backup-*.zip` regulares (nunca un enlace, un temporal de una exportación en
curso ni `jobs/`): una carpeta `--output` tuya no se toca. El daemon borra también los
registros de jobs terminados más viejos que ese plazo. `0` la desactiva.

## Qué hay en la instancia (`inaki backup inspect`)

Antes de elegir, `inaki backup inspect` lista lo que se puede exportar: agentes con el
tamaño de su carpeta y sus filas de historial y recuerdos, subagentes, bases de datos,
extensiones compartidas y workspaces, más el tamaño de la configuración y de las cachés.
Por cada agente sugiere lo que probablemente necesita, con el motivo:

- con `delegation.enabled`, los subagentes de `delegation.allowed_targets` (todos si la lista
  está vacía);
- los de `memories.consolidation.agent_id` / `memories.reconciliation.agent_id`;
- la base `identity` si el agente nombra usuarios (carpetas `people/<usuario>`,
  `channels.cli.user`) o tiene conversaciones o recuerdos de usuarios.

No sugiere extensiones: saber qué extensión provee una tool obliga a ejecutar su
`manifest.py`, y el catálogo no ejecuta código de usuario. `--json` da la misma información
para una interfaz. Es de solo lectura: abre las bases en modo `ro` y no escribe nada.

## Exportar una parte

Cada selector empieza en "todo"; nombrarlo recorta.

| Flag | Qué elige |
|---|---|
| `--agent ID` (repetible) / `--no-agents` | Agentes principales. Con un subconjunto, **cada base compartida se recorta a sus filas** |
| `--sub-agent ID` / `--no-sub-agents` | Subagentes (solo su carpeta: no tienen filas propias) |
| `--no-config` | Deja fuera `config/global.yaml` y los ficheros que traen los `@include(...)` (cada agente lleva su `config.yaml`) |
| `--db KIND` / `--no-dbs` | Bases: `memories`, `history`, `identity`, `scheduler`, `gateway`, `faces`, `telegram_files` |
| `--workspace all\|referenced\|none` | El workspace entero, solo los ficheros que mencionan las filas exportadas, o nada |
| `--ext NOMBRE` / `--no-ext` | Extensiones compartidas (las privadas viajan con su agente) |

Un nombre que no existe aborta con la lista de los que hay; un subagente pasado como
`--agent` (o al revés) también. Sin `--agent`, nada se recorta: los otros selectores solo
dejan fuera carpetas, ficheros o bases enteras. Nombrar con `--agent` a todos los agentes
principales es lo mismo que no nombrar ninguno: copia completa, sin recorte. Una base que
la selección deja fuera figura en `omitted` como `no elegida`, y nunca entra a la copia (ni
siquiera a `secrets.enc`).

Con `--agent`, el recorte sigue estas reglas (cada módulo dueño de una base las declara
junto a su DDL, en un `DatabaseSpec` de `inaki/shared/backup_spec.py`):

- **Historial y recuerdos**: las filas de los agentes elegidos. Los recuerdos sin agente y
  los borrados no viajan. El índice vectorial se reconstruye con los recuerdos que quedan:
  ningún vector de otro agente queda en el fichero.
- **Identidad**: solo los usuarios que nombran los datos de los agentes elegidos (sus
  conversaciones, sus recuerdos, sus sesiones del gateway, sus carpetas `people/` y el
  `channels.cli.user`). Su acceso se acota a los agentes elegidos: un usuario con acceso a
  todos pasa a la lista explícita, para que la copia no otorgue acceso a agentes que no
  trae. Los vínculos del gateway no viajan (sus dispositivos tampoco). Con el nivel sensible,
  solo viajan los tokens de registro de los usuarios que viajan.
- **Gateway**: las sesiones de los agentes elegidos con sus ficheros y marcas de no
  leído. Las instrucciones de cada conversación viajan con el historial de su agente.
- **Scheduler**: una tarea pertenece al agente que la EJECUTA (`agent_id` del payload, o
  quien la creó si no lo tiene). Las que creó un agente elegido (o el CLI) y no ejecuta
  ninguno de los elegidos salen listadas como `otro agente`.
- **Caras** (`faces`): no tienen columna de agente, así que viajan enteras o no viajan. Con
  `--agent` quedan fuera salvo que las pidas con `--db faces`, y entonces la copia avisa que
  nombran a todas las personas que reconoce, de todos los agentes.
- **Cachés compartidas** (la de embeddings y las miniaturas del gateway): no se pueden
  recortar por agente, así que con `--agent` quedan fuera aunque pidas `--include-caches`;
  el destino las reconstruye.
- Lo que no viaja de una tabla que abarca a todos los agentes (eventos y marcas de lectura
  del gateway, registros huérfanos del scheduler) no se cuenta en `omitted`: el número
  diría cuánto tienen los otros agentes.
- Una tabla que el recorte no conoce (una versión vieja, una extensión) se borra de la copia
  y queda en `omitted`; el contador de ids se ajusta a lo que queda.
- Con `--no-agents`, las bases por agente quedan fuera con la nota "sin agentes elegidos".

`--workspace referenced` (el default con `--agent`) copia entero el workspace propio de cada
agente y sub-agente elegido (`workspace.path` en su `config.yaml`) y, del compartido, solo
los ficheros que nombran las líneas de adjunto (`@photo at /ruta`, `@file … at /ruta`, `@analysis (for
/ruta)`) de su historial y los ficheros de sus sesiones del gateway. Una ruta que sale del
workspace, un enlace simbólico o una ruta a algo que nunca viaja se ignoran; los ficheros
que el historial menciona pero ya no existen se cuentan en un aviso.

## Datos sensibles (`--include-sensitive`)

Apagado por defecto. Al pedirlo, el comando muestra qué entra y pide aceptarlo; rechazar
equivale a no haberlo pedido (la copia sale sin ellos). Aceptado, pide una contraseña dos
veces (mínimo 8 caracteres; `--password-file` para automatizar, `--yes` acepta la
advertencia sin preguntar). Nunca hay un `--password`: quedaría en el historial del shell.

Todo lo sensible va a `secrets.enc`, cifrado con una clave derivada de la contraseña
(scrypt, n=2¹⁵, r=8, p=1, con sal aleatoria → Fernet). Dentro:

- `config/secrets.json`: los valores `secret` de cada capa YAML, por ruta (`{"config/global.yaml":
  {"providers.groq.api_key": "…"}}`);
- `secret.key` y `config/tool_config.yaml` (el par: uno descifra al otro);
- `gateway_tls/` (el certificado; reemplazarlo obliga a re-emparejar los dispositivos);
- `data/<base>.sensitive.db`: las filas sensibles de cada base (tokens de registro,
  dispositivos emparejados, tareas `shell_exec` y `webhook`), recortadas igual que el resto
  (un recorte con `--agent` no lleva ningún dispositivo);
- los ficheros sueltos de `data/` (estado de extensiones: sesiones, cookies).

El resto del ZIP trae lo mismo que una copia sin el nivel sensible y **no va cifrado**
(historial, recuerdos, identidad, workspace). El manifest añade `vault` (formato, parámetros
de scrypt, sal y la lista de entradas, nunca un valor). El contenido de `secrets.enc` admite
hasta 64 MiB: si lo supera, la exportación falla. Sin la contraseña, esos datos no se
recuperan.

## Qué hay en el ZIP

El ZIP reproduce el layout del home, así que restaurar consiste casi solo en copiar:

```
manifest.json          qué hay, de dónde vino, qué se quitó y por qué
config/global.yaml     sin las claves marcadas como secreto en el schema
agents/main/<id>/      SOUL.md, config.yaml (sin secretos), avatar.webp, channels/, people/, groups/, ext/
agents/sub/<id>/       SOUL.md, config.yaml (sin secretos)
data/<tipo>.db         memories, history, identity, scheduler, gateway, faces, telegram_files
data/<tipo>.<id>.db    la base propia de un agente que aísla sus datos en otro fichero
ext/<nombre>/          extensiones compartidas (las privadas viajan con su agente)
workspace/             el workspace global; workspace.<id>/ si un agente tiene el suyo
<ruta del home>        ficheros que un SOUL.md, un canal o un hot.md traen con @include(...)
secrets.enc            solo con el nivel sensible: lo sensible, cifrado
```

Con `--include-caches` se suman `knowledge/`, `models/` y las cachés de `data/`.

`data/` se organiza **por tipo de dato** y no por el nombre del fichero de origen: cada
instancia puede llamar a sus bases como quiera (`context.db`, `../mem/x.db`). El manifest
guarda la ruta original de cada una: el destino de una importación lo decide su propia
config.

## Garantías

- **Consistencia.** Cada base se copia con `VACUUM INTO`. La copia sale consistente aunque
  la base esté en modo WAL y el daemon esté escribiendo. Un `cp` del `.db` puede perder lo
  que todavía está en el `-wal`.
- **Credenciales.** Cada campo marcado `secret` en el schema se **borra** de las capas
  YAML, sin dejar un valor de relleno. La política es la de `inaki config show`
  (`is_secret_path`), que también reconoce por el nombre de la clave (`token`, `password`,
  `*_key`…). Además se quitan:
  - de `identity.db`, los tokens de registro;
  - de `gateway.db`, los dispositivos emparejados;
  - de `scheduler.db`, las tareas `shell_exec` y todas las `webhook` (la credencial suele
    ir en la URL: `/bot<token>/`, los hooks de Slack y Discord, `?token=`), con sus
    registros, y los registros de tareas que ya no existen.

  Lo borrado no sobrevive en páginas libres, porque la copia se vuelve a compactar.
  `secret.key`, `tool_config.yaml`, `gateway_tls/` y los ficheros sueltos de `data/`
  (estado de extensiones) no viajan en claro. Con `--include-sensitive`, todo esto viaja
  cifrado en `secrets.enc` y nada de ello en el resto del ZIP.
- **Solo se limpian las capas de config** (`global.yaml`, el `config.yaml` de cada agente y
  los YAML traídos con `@include`). Lo demás viaja byte a byte: una credencial escrita en un
  fichero del workspace, de una extensión o de otro fichero de la carpeta del agente va en
  claro. Revísalo antes de compartir una copia.
- **El historial puede contener credenciales.** Si alguien escribió una clave en un chat,
  esa clave viaja con el historial.
- **Privacidad del fichero.** La carpeta de salida se crea con permisos 0700 (una que ya
  exista conserva los suyos) y el ZIP con 0600.
  El ZIP se escribe en un temporal y se mueve a su sitio al final, así que un corte nunca
  deja un ZIP a medias con el nombre final.
- **Errores sin credenciales.** Si una capa YAML no se puede leer, el error dice el fichero,
  la línea y el tipo de problema, pero nunca reproduce el texto (el parser lo cita, y puede
  ser una clave). Una clave repetida se rechaza: el arranque usa la última y la copia
  podría llevar la otra.
- **Un fichero que desaparece no tumba la copia.** Un fichero o una carpeta que no se puede
  abrir (borrado durante la copia, sin permisos) se salta y queda como aviso.
- **Una operación a la vez.** Un `flock` sobre `<home>/.backup.lock` impide dos
  exportaciones simultáneas, también desde procesos distintos (el CLI y el daemon).
- **Cancelable.** Una exportación del daemon se cancela (`cancel` o al detenerse) entre dos
  bases y cada MiB escrito; no deja ZIP, temporal ni carpeta de staging.
- **Espacio.** Antes de empezar se comprueba que hay sitio libre para el peor caso: cada
  base copiada dos veces más el ZIP sin comprimir. Sin sitio, la exportación no arranca.

## `@include` y workspaces

- Solo se miran los ficheros que el arranque expande, y solo de los agentes principales (el
  prompt de un subagente se usa tal cual): `SOUL.md`, `channels/<tipo>.md` y los `hot.md`
  de `people/` y `groups/`. Un `@include` en otro `.md` (un digest) no se expande
  y no trae nada.
- Un include solo trae ficheros del home que no son parte de la instancia (una carpeta tuya
  como `prompts/`). Un include que apunta a `config/`, `data/`, `secret.key` o cualquier
  otra parte que ya tiene su regla no los trae y queda como aviso. Se compara el fichero
  real y no cómo está escrito: en macOS, `Secret.key` es `secret.key`. Un `hot.md` lo escribe
  el modelo: no puede ser una puerta para sacar la clave de la instancia.
- Un workspace que contiene el home (o que es el home) viaja sin la configuración, las
  bases, las claves ni las carpetas que la copia ya empaqueta por su cuenta.
- Las fuentes de `knowledge.sources` son tus documentos y no viajan, salvo que vivan dentro
  de un workspace. El manifest guarda su ruta (`roots.knowledge_sources`) y las lista en
  `omitted`.

## Lo que nunca viaja

- **Basura.** `__pycache__`, `.git`, `*.bak`, `*.tmp`, entradas ocultas y copias anteriores
  (`<home>/backups/`).
- **Enlaces simbólicos.** No se siguen. Se saltan y el manifest los avisa.
- **Estado de esta máquina.** El buffer de eventos del gateway (`eventos`, `meta`,
  `leidos`), `background_tasks.db` (delegaciones en curso) y `debug/`.
- **Carpetas transitorias de los workspaces.** `gateway/efimeras/` (adjuntos de chat con
  caducidad, de otros usuarios) y `dwss/` (carpetas de trabajo de delegaciones, que el
  arranque barre).
- **Restos de una exportación cortada.** La carpeta de staging (copias de las bases sin
  limpiar) y el ZIP temporal se borran al empezar la exportación siguiente del mismo home a
  esa carpeta. Sus nombres llevan una marca del home, así que dos instancias que copian a la
  misma carpeta (un USB compartido) nunca se borran los ficheros entre sí.
- **Tareas builtin del scheduler.** El destino crea las suyas al arrancar.

Lo que existe pero no viaja aparece en `manifest.json → omitted`, con un motivo que empieza
por una de estas etiquetas (`sensible`, `nunca`, `transitorio`, `externo`, `caché`,
`no reconocido`, `otro agente`,
`sin agentes elegidos`, `no elegida`, `caché compartida`). Con el nivel sensible, lo que entró a `secrets.enc` ya no figura
como omitido. Las carpetas del home que Inaki no
usa (restos de versiones viejas) salen ahí como `no reconocido`.

## Cachés (`--include-caches`)

Las cachés quedan fuera por defecto porque se pueden reconstruir:

- la caché de embeddings;
- los índices `knowledge/*.db`, que se re-ingestan;
- el modelo de embeddings, que se descarga de nuevo;
- las miniaturas del gateway.

Incluirlas hace el ZIP más grande, a cambio de que el destino (por ejemplo la Pi) no tenga
que re-indexar.

## `manifest.json`

| Campo | Contenido |
|---|---|
| `format_version` | Versión del formato. Una importación deberá rechazar una más nueva que la que conozca |
| `inaki_version`, `source` | Versión de Inaki, host, plataforma, Python y SQLite de origen |
| `created_at` | Instante de la exportación (ISO 8601, UTC) |
| `selection` | `scope` (`full` o `partial`), `agents`, `sub_agents`, `extensions` (`all` o la lista), `config`, `databases`, `workspace`, `caches`, `sensitive` |
| `roots` | Home, `data_dir`, workspaces, `ext_dirs` y fuentes de knowledge de origen: sirven para rebasear rutas absolutas al importar |
| `databases` | Por base: tipo, ruta en el ZIP, ruta de origen y el DDL de cada tabla e índice (las bases no tienen versión de schema propia) |
| `redacted` | Por capa YAML, las rutas de los secretos que se quitaron (nunca sus valores) |
| `omitted`, `warnings` | Lo que no viajó y por qué; avisos (enlaces, includes fuera del home, dependencias de extensiones) |
| `inventory` | Cada entrada del ZIP (salvo el propio manifest) con tipo, tamaño y sha256 |
| `vault` | Solo con el nivel sensible: formato, `kdf` y sus parámetros, sal y nombres de las entradas de `secrets.enc` |

Las extensiones viajan **sin sus dependencias de Python**: hay que instalarlas en el destino.
