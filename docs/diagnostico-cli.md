# Diagnóstico desde la terminal

Comandos para mirar una instancia sin recordar `systemctl`, `journalctl` ni `sqlite3`.
Trabajan sobre la máquina donde corren: ninguno admite `--remote`. Los errores van en una
línea por stderr con exit 1; una config que el arranque rechazaría sale con exit 78.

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
