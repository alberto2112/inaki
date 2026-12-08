"""``inaki android`` — utilidades del canal Android que no necesitan el daemon."""

from __future__ import annotations

import typer

android_app = typer.Typer(help="Canal Android: certificado y emparejamiento (sin daemon).")


@android_app.callback()
def _grupo() -> None:
    """Agrupa los subcomandos (sin esto typer colapsa un único comando en la raíz)."""


@android_app.command("fingerprint")
def fingerprint() -> None:
    """Imprime la huella del certificado TLS del listener (la que muestra la app)."""
    from inaki.channels.android.tls import huella
    from inaki.cli.users import certificado_android

    cert = certificado_android()
    if cert is None:
        typer.echo(
            "Error: el canal Android todavía no generó su certificado "
            "(se crea al primer arranque del daemon con el canal).",
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo(huella(cert))
