# Diagnóstico desde la terminal

Comandos para mirar una instancia sin recordar `systemctl`, `journalctl` ni `sqlite3`.
Trabajan sobre la máquina donde corren: ninguno admite `--remote`. Los errores van por
stderr con exit 1; una config que el arranque rechazaría sale con exit 78 (salvo en
`inaki status`, que la reporta y sigue).

## `inaki status`

```bash
inaki status          # servicio, daemon, red, canales, próximas tareas, disco y memoria
inaki status --json
```

```
Servicio  active (running)  desde Mon 2026-12-28 08:00:00 CET  usa 300 MB
Daemon    responde  admin en 127.0.0.1:6497
Red       raspi  192.0.2.40
Disco     41.2 GB libres de 58.0 GB (28% en uso)
Memoria   2.1 GB libres de 3.8 GB (44% en uso)
Home      /home/pi/.inaki

Canales
  gateway    en marcha     agentes: dev, general  0.0.0.0:6510  3 sesiones no leídas
  telegram   en marcha     agentes: general
  telegram   reintentando  agentes: dev  sin red con Telegram (NetworkError)

Próximas tareas
  2026-12-29 04:00  [1] consolidate_memory
```

- Sale con 0 si el daemon responde y con 1 si no: sirve en un script.
- Cada sección falla por separado. Una config rota no lo aborta: el error va al final por
  stderr (`errores` en el JSON) y el resto se muestra igual.
- **Configuración ignorada** lista lo que el arranque no aplica de los YAML, con fichero y clave
  (`avisos_config` en el JSON). Solo aparece si hay algo.
- **Canales** muestra lo que cada canal cuenta de sí mismo al daemon
  ([`GET /admin/status`](admin-api.md#get-adminstatus)): `en marcha`, `reintentando` (sin
  conexión, la recupera solo), `con error` (no vuelve sin intervención), `detenido` o
  `sin datos`. Las sesiones no leídas son del gateway y van en su línea.
- Un canal encendido en la config que el daemon no tiene aparece igual y lo dice: falta un
  `inaki reload`, o no se pudo construir. Con el daemon caído, o anterior a este endpoint, la
  sección muestra solo lo configurado y lo aclara en el título.
- Las horas de las tareas van en `user.timezone`.
- No crea ni migra nada en el home. Sin systemd, `Servicio` dice `no disponible`; sin `/proc`
  (macOS), también `Memoria`.

## `inaki logs`

```bash
inaki logs                         # últimas 50 líneas del servicio
inaki logs --lines 200 --follow    # y seguir mostrando lo que llega (Ctrl+C sale)
inaki logs --since "1 hour ago"    # todo lo de la última hora, sin recorte
```

Envuelve `journalctl --unit=inaki.service --no-pager`. `--since` acepta lo mismo que
journalctl (`-30m`, `today`, `2026-01-31 08:00`) y sin `--lines` no recorta. Devuelve el exit
code de journalctl. Necesita systemd.

## `inaki history`

```bash
inaki history search "avión" --role user --limit 50
inaki history last --chat-id 7331
inaki history export 7331 --agent general > chat.md
inaki history export -1001234567890 --format json --desde 2026-12-01 --hasta 2026-12-15
```

Lee la base de cada agente (`chat_history.db_filename`) en **solo lectura**, con o sin el
daemon corriendo. Muestra lo que se dijo: el rastro de tools queda afuera, y lo que no escribió
la persona sale marcado como `user (scheduler)` o `user (background)`.

- `search` busca texto literal sin distinguir mayúsculas ni acentos, primero lo más nuevo.
  `last` imprime en orden cronológico. Los dos muestran 20 por defecto (`--limit`).
- `--agent` y `--channel` acotan los tres comandos. En `export` hacen falta cuando el mismo
  chat id existe en más de una conversación: en Telegram, el privado de una persona tiene el
  mismo id con todos los bots. Sin ellos falla y lista las opciones.
- `--desde` y `--hasta` aceptan `AAAA-MM-DD` o ISO con hora, en `user.timezone`. Una fecha sin
  hora en `--hasta` incluye ese día entero.
- La consolidación de memoria borra mensajes viejos: no encontrar algo no prueba que no pasó.

## `inaki memory`

```bash
inaki memory list --user marta --limit 50
inaki memory search "qué desayuna" --user marta
inaki memory show 3f2b8c1e-…            # id completo
inaki memory delete 3f2b8c1e-… --yes
```

Los recuerdos de todos los agentes, directo contra sus bases (`memories.db_filename`), con o
sin el daemon corriendo.

- `--user` filtra por la persona registrada (`inaki users list`), no por un chat con ese id.
- `search` busca por **significado**, igual que la tool `memory`: carga el modelo de embeddings,
  así que tarda más que `list`, y siempre devuelve lo más parecido aunque se parezca poco (conviene
  mirar `similitud`). Con un proveedor de embeddings externo, el texto buscado se le envía.
- `delete` pide confirmación salvo `--yes`. Es un borrado lógico: la fila queda marcada en la
  base y `show` la muestra como `borrado`. Además regenera el resumen (digest) que el agente
  lee en cada turno; si eso falla sale con exit 1, y repetir el comando lo reintenta.

## `inaki config get`

```bash
inaki config get llm.model                # solo el valor, sirve para $(…)
inaki config get llm.model --agent dev    # el que ve ese agente
inaki config get llm --json               # un bloque, con el origen de cada campo
```

Lee la config efectiva que saldría de los ficheros: no ve los cambios en memoria de la tool
`config`. Los secretos salen redactados. Una ruta que no existe sale con exit 1 y sugiere las
parecidas.
