"""``inaki gateway`` — utilidades del canal gateway que no necesitan el daemon."""

from __future__ import annotations

import typer

from inaki.cli._common import reject_remote

gateway_app = typer.Typer(help="Canal gateway: certificado y emparejamiento (sin daemon).")


@gateway_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "gateway")


@gateway_app.command("fingerprint")
def fingerprint() -> None:
    """Imprime la huella del certificado TLS del listener (la que muestra la app)."""
    from inaki.channels.gateway.tls import cert_fingerprint
    from inaki.cli.users import gateway_certificate

    cert = gateway_certificate()
    if cert is None:
        typer.echo(
            "Error: el canal gateway todavía no generó su certificado "
            "(se crea al primer arranque del daemon con el canal).",
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo(cert_fingerprint(cert))
