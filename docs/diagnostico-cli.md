# Diagnóstico desde la terminal

Comandos para mirar una instancia sin recordar `systemctl`, `journalctl` ni `sqlite3`.
Trabajan sobre la máquina donde corren: ninguno admite `--remote`. Los errores van en una
línea por stderr con exit 1; una config que el arranque rechazaría sale con exit 78.

## `inaki status`

```bash
inaki status          # servicio, daemon, red, canales, próximas tareas, disco y memoria
inaki status --json
```

```
Servicio  active (running)  desde Mon 2026-12-28 08:00:00 CET  usa 300 MB
Daemon    responde  admin en 127.0.0.1:6497
Red       raspi  192.168.1.40
Disco     41.2 GB libres de 58.0 GB (28% en uso)
Memoria   2.1 GB libres de 3.8 GB (44% en uso)
Home      /home/pi/.inaki

Canales
  gateway   agentes: dev, general  3 sesiones no leídas
  telegram  agentes: general

Próximas tareas
  2026-12-29 04:00  [1] consolidate_memory
```

- Sale con 0 si el daemon responde y con 1 si no: sirve en un script.
- Cada sección falla por separado. Una config rota no lo aborta: el error va al final por
  stderr (`errores` en el JSON) y el resto se muestra igual.
- **Canales** lista los que están encendidos en la config, con sus agentes. Las sesiones no
  leídas son del gateway y van en su línea.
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

## `inaki config get`

```bash
inaki config get llm.model                # solo el valor, sirve para $(…)
inaki config get llm.model --agent dev    # el que ve ese agente
inaki config get llm --json               # un bloque, con el origen de cada campo
```

Lee la config efectiva que saldría de los ficheros: no ve los cambios en memoria de la tool
`config`. Los secretos salen redactados. Una ruta que no existe sale con exit 1 y sugiere las
parecidas.
