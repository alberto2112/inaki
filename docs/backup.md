# Copias de seguridad (`inaki backup`)

`inaki backup export` empaqueta los datos de la instancia en un ZIP. Por ahora exporta la
instancia **completa** y **sin credenciales**. La importación todavía no existe: el formato
ya trae lo que necesita para restaurar una copia y para añadir agentes a otra instalación
(nota `backup-export` en [`migraciones.md`](migraciones.md)).

```bash
inaki backup export                    # → <home>/backups/inaki-backup-<host>-<fecha>.zip
inaki backup export --include-caches   # también las cachés reconstruibles
inaki backup export -o /media/usb      # otra carpeta de salida
```

La carpeta de salida no puede ser una de las que se exportan (un workspace, por ejemplo):
la copia arrastraría los backups anteriores. El export se niega con un mensaje.

Funciona con el daemon corriendo o parado. Antes de empaquetar valida la config con el
mismo loader del arranque: una instancia que no arranca no se exporta.

## Qué hay en el ZIP

El ZIP reproduce el layout del home, así que restaurar consiste casi solo en copiar:

```
manifest.json          qué hay, de dónde vino, qué se quitó y por qué
config/global.yaml     sin las claves marcadas como secreto en el schema
agents/main/<id>/      SOUL.md, config.yaml (sin secretos), channels/, people/, groups/, ext/
agents/sub/<id>/       SOUL.md, config.yaml (sin secretos)
data/<tipo>.db         memories, history, identity, scheduler, gateway, faces, telegram_files
data/<tipo>.<id>.db    la base propia de un agente que aísla sus datos en otro fichero
ext/<nombre>/          extensiones compartidas (las privadas viajan con su agente)
workspace/             el workspace global; workspace.<id>/ si un agente tiene el suyo
<ruta del home>        ficheros que un SOUL.md, un canal o un hot.md traen con @include(...)
```

`data/` se organiza **por tipo de dato** y no por el nombre del fichero de origen: cada
instancia puede llamar a sus bases como quiera (`context.db`, `../mem/x.db`). El manifest
guarda la ruta original de cada una, y una importación escribirá donde diga la config del
destino.

## Garantías

- **Consistencia.** Cada base se copia con `VACUUM INTO`. La copia sale consistente aunque
  la base esté en modo WAL y el daemon esté escribiendo. Un `cp` del `.db` puede perder lo
  que todavía está en el `-wal`.
- **Credenciales.** Cada campo marcado `secret` en el schema se **borra** de las capas
  YAML, sin dejar un valor de relleno. La política es la de `inaki config show`
  (`is_secret_path`). Además se quitan:
  - de `identity.db`, los tokens de registro;
  - de `gateway.db`, los dispositivos emparejados;
  - de `scheduler.db`, las tareas `shell_exec` y todas las `webhook` (la credencial suele
    ir en la URL: `/bot<token>/`, los hooks de Slack y Discord, `?token=`), con sus
    registros, y los registros de tareas que ya no existen.

  Lo borrado no sobrevive en páginas libres, porque la copia se vuelve a compactar.
  `secret.key`, `tool_config.yaml`, `gateway_tls/` y los ficheros sueltos de `data/`
  (estado de extensiones) no viajan.
- **El historial puede contener credenciales.** Si alguien escribió una clave en un chat,
  esa clave viaja con el historial.
- **Privacidad del fichero.** La carpeta de salida tiene permisos 0700 y el ZIP 0600.
  El ZIP se escribe en un temporal y se mueve a su sitio al final, así que un corte nunca
  deja un ZIP a medias con el nombre final.
- **Errores sin credenciales.** Si una capa YAML no se puede leer, el error dice el fichero,
  la línea y el tipo de problema, pero nunca reproduce el texto (el parser lo cita, y puede
  ser una clave). Una clave repetida se rechaza: el arranque usa la última y la copia
  podría llevar la otra.
- **Un fichero que desaparece no tumba la copia.** Un fichero o una carpeta que no se puede
  abrir (borrado durante la copia, sin permisos) se salta y queda como aviso.
- **Una operación a la vez.** Un `flock` sobre `<home>/.backup.lock` impide dos
  exportaciones simultáneas, también desde procesos distintos.
- **Espacio.** Antes de empezar se comprueba que hay sitio libre para el peor caso: cada
  base copiada dos veces más el ZIP sin comprimir. Sin sitio, la exportación no arranca.

## `@include` y workspaces

- Solo se miran los ficheros que el arranque expande: `SOUL.md`, `channels/<tipo>.md` y los
  `hot.md` de `people/` y `groups/`. Un `@include` en otro `.md` (un digest) no se expande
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
- **Restos de una exportación cortada.** La carpeta de staging (copias de las bases sin
  limpiar) y el ZIP temporal se borran al empezar la exportación siguiente del mismo home a
  esa carpeta. Sus nombres llevan una marca del home, así que dos instancias que copian a la
  misma carpeta (un USB compartido) nunca se borran los ficheros entre sí.
- **Tareas builtin del scheduler.** El destino crea las suyas al arrancar.

Lo que existe pero no viaja aparece en `manifest.json → omitted`, con el motivo
(`sensible`, `nunca`, `transitorio`, `externo`, `caché`, `no reconocido`). Las carpetas del home que Inaki no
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
| `format_version` | Versión del formato. Una importación rechaza una versión más nueva que la suya |
| `inaki_version`, `source` | Versión de Inaki, host, plataforma, Python y SQLite de origen |
| `selection` | `scope` (`full`), `sensitive` (`false`), `caches` |
| `roots` | Home, `data_dir`, workspaces, `ext_dirs` y fuentes de knowledge de origen: sirven para rebasear rutas absolutas al importar |
| `databases` | Por base: tipo, ruta en el ZIP, ruta de origen y el DDL de cada tabla e índice (las bases no tienen versión de schema propia) |
| `redacted` | Por capa YAML, las rutas de los secretos que se quitaron (nunca sus valores) |
| `omitted`, `warnings` | Lo que no viajó y por qué; avisos (enlaces, includes fuera del home, dependencias de extensiones) |
| `inventory` | Cada entrada del ZIP con tipo, tamaño y sha256 |

Las extensiones viajan **sin sus dependencias de Python**: hay que instalarlas en el destino.
