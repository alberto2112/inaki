"""``inaki gateway`` — utilidades del canal gateway que no necesitan el daemon."""

from __future__ import annotations

import typer

gateway_app = typer.Typer(help="Canal gateway: certificado y emparejamiento (sin daemon).")


@gateway_app.callback()
def _grupo() -> None:
    """Agrupa los subcomandos (sin esto typer colapsa un único comando en la raíz)."""


@gateway_app.command("fingerprint")
def fingerprint() -> None:
    """Imprime la huella del certificado TLS del listener (la que muestra la app)."""
    from inaki.channels.gateway.tls import huella
    from inaki.cli.users import certificado_gateway

    cert = certificado_gateway()
    if cert is None:
        typer.echo(
            "Error: el canal gateway todavía no generó su certificado "
            "(se crea al primer arranque del daemon con el canal).",
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo(huella(cert))
