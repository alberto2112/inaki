"""``inaki logs`` — los logs del servicio, vía ``journalctl`` y sin paginador."""

from __future__ import annotations

import subprocess
from typing import Optional

import typer

from inaki.cli._common import fail, reject_remote
from inaki.cli.service import UNIT_NAME

_DEFAULT_LINES = 50


def logs(
    ctx: typer.Context,
    lines: Optional[int] = typer.Option(
        None,
        "--lines",
        "-n",
        min=1,
        metavar="N",
        help=f"Últimas N líneas ({_DEFAULT_LINES} por defecto; con --since, todas).",
    ),
    follow: bool = typer.Option(False, "--follow", "-f", help="Seguir mostrando lo que llega."),
    since: Optional[str] = typer.Option(
        None,
        "--since",
        metavar="TIEMPO",
        help="Desde cuándo, como lo entiende journalctl: '1 hour ago', '-30m', 'today', "
        "'2026-01-31 08:00'.",
    ),
) -> None:
    """Muestra los logs del servicio systemd (journalctl)."""
    reject_remote(ctx, "logs")
    args = ["journalctl", f"--unit={UNIT_NAME}", "--no-pager"]
    # Con --since el recorte por defecto escondería justo el principio de lo pedido.
    if lines is not None or since is None:
        args.append(f"--lines={lines or _DEFAULT_LINES}")
    if since is not None:
        args.append(f"--since={since}")
    if follow:
        args.append("--follow")
    try:
        code = subprocess.run(args).returncode
    except FileNotFoundError:
        fail("no encuentro `journalctl`: este comando necesita systemd.")
    except KeyboardInterrupt:  # así se sale de --follow
        return
    if code:
        raise typer.Exit(code=code)
