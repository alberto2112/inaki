"""Comando ``daemon``: arranca el proceso completo (systemd)."""

from __future__ import annotations

import typer

from inaki.app.bootstrap import bootstrap, run_daemon_mode
from inaki.app.first_run import needs_first_run, run_first_run
from inaki.cli import _common


def daemon(
    ctx: typer.Context,
) -> None:
    """Arranca el daemon en primer plano, con los canales de todos los agentes.

    Es lo que ejecuta el servicio systemd (ver `inaki service install`). Sin agentes sirve la
    configuración inicial por navegador.
    """
    config_dir, agents_dir = _common.resolve_dirs()
    if needs_first_run(config_dir, agents_dir):
        # Sin agentes no hay nada que arrancar: en vez de salir, se sirve el primer
        # arranque por navegador y, al terminar, el arranque normal sigue acá mismo.
        if not run_first_run(config_dir, agents_dir):
            raise typer.Exit(code=0)  # paró por señal antes de configurarse
    global_config, registry = bootstrap(config_dir, agents_dir)
    run_daemon_mode(config_dir, agents_dir, global_config, registry)
