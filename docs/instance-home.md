# Instance home — `--home` / `INAKI_HOME`

Dónde vive una instancia entera y cómo se resuelve cada path de runtime.
Para relocalizar campos sueltos, ver [`config-reference.md`](config-reference.md).

## El knob único

Por defecto todo cuelga de **`~/.inaki/`**. Un solo knob relocaliza la instancia
*entera* — config, agentes (con su memoria caliente), datos (DBs), `secret.key`,
`tool_config.yaml` y el índice de knowledge:

```bash
inaki --home /srv/inaki-deptB daemon      # flag
INAKI_HOME=/srv/inaki-deptB inaki daemon  # env var (systemd: Environment=INAKI_HOME=...)
```

Orden de resolución (`inaki/config/home.py`): flag `--home` → env `INAKI_HOME`
→ default `~/.inaki`. Con `--home /foo`, los paths se re-anclan a `/foo/config`,
`/foo/agents/`, `/foo/data/*.db` (el `app.data_dir` por defecto), `/foo/knowledge/`,
`/foo/secret.key`, `/foo/config/tool_config.yaml`.

**Este es el límite de aislamiento de los recursos harness-global.** `knowledge`,
`scheduler` y `faces`/`photos` son singletons por proceso (ver "Tiers de recursos"
en [`arquitectura.md`](arquitectura.md)) — para aislar uno, corré un **segundo
proceso del arnés con su propio `--home`**.

**Los puertos NO se derivan del home.** Una segunda instancia tiene que fijar su
propio `admin.port` y `broadcast.server.port` (si lo usa) en su YAML para no
colisionar con la primera.

Compatibilidad: el default `~/.inaki` no cambió, así que las instalaciones de una
sola instancia no necesitan migración. El viejo flag `--config DIR` fue
reemplazado por `--home` (corte limpio, sin alias).

## Resolución de paths

Los campos de path de runtime (`*_filename`, `*_dirname`) se resuelven así:

- **Paths relativos** se anclan bajo el home (p. ej. `embedding.cache_filename:
  "data/embedding_cache.db"`), salvo el `db_filename` de una base de datos, que se
  ancla en **`app.data_dir`** (ver abajo).
- **Paths absolutos** (p. ej. `"/srv/inaki/data/inaki.db"`) se usan tal cual.
- **Tildes** (`~/...`) se expanden al home del usuario.
- El valor especial de SQLite `:memory:` pasa sin interpretarse como path.

### `app.data_dir` — la raíz de las bases de datos

`app.data_dir` (default `data`, relativo al home) es el directorio de las bases de
datos de la instancia. De él cuelgan:

- el `db_filename` relativo de `memories` (`inaki.db`), `chat_history` (`history.db`),
  `identity` (`identity.db`), `scheduler` (`scheduler.db`) y `listeners.gateway`
  (`gateway.db`). Las claves siguen existiendo: un agente puede aislarse en su propio
  fichero (`chat_history.db_filename: dev/history.db` → `<data_dir>/dev/history.db`) y
  un path absoluto sigue ganando;
- las bases harness-global sin clave propia: `background_tasks.db` (delegaciones en
  segundo plano), `faces.db` (caras enroladas) y `telegram_files.db` (índice de
  ficheros de Telegram). Ninguna depende de la config de un agente.

Cambiar `data_dir` **no mueve ficheros**: se mueven a mano con el daemon parado. Si
`background_tasks.db`, `faces.db` o `telegram_files.db` quedan en la carpeta del
historial de un agente y no en `data_dir`, el arranque aborta (exit 78) nombrando las
dos rutas en vez de crearlas vacías.

`embedding.cache_filename`, `scheduler.fallback_log_filename`, `listeners.gateway.tls_dir`
y `knowledge.db_dirname` no son bases de la instancia y siguen relativos al home.

Layout por defecto:

```
~/.inaki/
├── config/            # global.yaml (credenciales incluidas) + tool_config.yaml
├── agents/            # main/<id>/ y sub/<id>/: SOUL.md + config.yaml (tokens incluidos) + ext/ privado;
│                      #   en main/<id>/ también channels/, people/ y groups/ (contexto-por-entidad.md)
├── data/              # app.data_dir: inaki.db, history.db, scheduler.db, identity.db, gateway.db,
│                      #   background_tasks.db, faces.db, telegram_files.db (+ embedding_cache.db)
├── models/            # Modelos ONNX (p. ej. e5-small/)
└── ext/               # Extensiones de usuario
```

Si necesitás mover las bases de datos a otra raíz sin mover la instancia entera
(p. ej. un disco dedicado en la Pi 5), basta con `app.data_dir`; lo que no es una base
se mueve con paths absolutos:

```yaml
app:
  data_dir: "/srv/inaki/data"   # todas las bases de datos

embedding:
  model_dirname: "/srv/inaki/models/e5-small"
  cache_filename: "/srv/inaki/data/embedding_cache.db"
```
