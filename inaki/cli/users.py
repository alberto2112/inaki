"""``inaki users`` — alta y administración de usuarios, directo contra ``identity.db``.

Sin daemon: el alta funciona con el daemon parado (el primer arranque). Toda operación
toca solo ``identity.db``; el reetiquetado y el aviso de vínculo nuevo ocurren en el canje,
que corre en el daemon. El CLI IMPRIME el token (es su canal de entrega) y nunca lo loguea.

Es la tercera superficie de ``ManageUsersUseCase`` (use case → tool ``users`` → CLI).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from pathlib import Path
from typing import TYPE_CHECKING, Optional, TypeVar

import typer

from inaki.cli._common import reject_remote
from inaki.shared.errors import IdentityError

if TYPE_CHECKING:
    from cryptography import x509

    from inaki.config.schema.root import GlobalConfig
    from inaki.identity.domain.token import GeneratedToken
    from inaki.identity.domain.user import User
    from inaki.identity.use_cases.manage_users import ManageUsersUseCase

users_app = typer.Typer(help="Alta y administración de usuarios (identity.db, sin daemon).")

_T = TypeVar("_T")


@users_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "users")


def _global_config() -> "GlobalConfig":
    from inaki.cli._common import resolve_dirs
    from inaki.config import load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home

    config_dir, _ = resolve_dirs()
    with config_boundary(str(get_inaki_home())):
        issues = ConfigIssues(echo=True)
        global_config, _ = load_global_config(config_dir, issues=issues)
    return global_config


def _manage() -> "ManageUsersUseCase":
    """El use case sobre ``identity.db`` del home de instancia (sin ensamblar el proceso)."""
    from inaki.identity.wiring import build_identity_cli

    return build_identity_cli(_global_config().identity)


def gateway_certificate() -> "x509.Certificate | None":
    """El certificado TLS del listener del gateway, o ``None`` si el canal nunca arrancó."""
    from inaki.channels.gateway.config import GatewayListenerConfig
    from inaki.channels.gateway.tls import load_certificate
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home

    cfg = _global_config().listener("gateway", GatewayListenerConfig)
    if cfg is None:
        with config_boundary(str(get_inaki_home())):
            cfg = GatewayListenerConfig()
    return load_certificate(Path(cfg.tls_dir))


def print_qr(text: str) -> None:
    """Dibuja ``texto`` como QR en la terminal con fondos ANSI fijos.

    Oscuro va en negro y claro en blanco brillante: el texto y el fondo por defecto
    de la terminal invertirían el QR en un tema claro y el escáner no lo leería.
    """
    import segno

    colors = {True: "\x1b[40m", False: "\x1b[107m"}
    for row in segno.make(text, error="m").matrix_iter(border=4):
        print("".join(f"{colors[bool(bit)]}  \x1b[0m" for bit in row))


def _run(coro: Awaitable[_T]) -> _T:
    """Corre la corrutina y convierte un error de identidad en una línea + exit 1."""
    try:
        return asyncio.run(coro)  # type: ignore[arg-type]
    except (IdentityError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)


def _agents_txt(user: "User") -> str:
    return "todos" if user.agents is None else ",".join(sorted(user.agents))


def _line(user: "User") -> str:
    status = " (revocado)" if user.revoked_at is not None else ""
    return f"{user.id}  {user.role.value}  agentes={_agents_txt(user)}{status}"


def _print_token(token: "GeneratedToken", *, qr: bool = False) -> None:
    from inaki.channels.gateway.tls import cert_fingerprint

    cert = gateway_certificate()
    typer.echo(f"Token de registro: {token.display()}")
    typer.echo("Mandáselo al bot por privado para vincular esa cuenta.")
    if qr:
        _print_pairing_qr(token.display(), cert)
    if cert is not None:
        typer.echo(f"Huella del servidor: {cert_fingerprint(cert)}")
        typer.echo("La app la muestra al emparejar a mano: tiene que coincidir.")


def _print_pairing_qr(token: str, cert: "x509.Certificate | None") -> None:
    """QR para la app cliente: token + pin del certificado, o el token pelado si no hay."""
    from inaki.channels.gateway.tls import qr_content, pin

    print_qr(qr_content(token, pin(cert) if cert is not None else None))
    if cert is None:
        typer.echo(
            "El canal gateway todavía no generó su certificado (arrancá el daemon): "
            "el QR lleva solo el token."
        )


_QR = typer.Option(False, "--qr", help="Dibuja además el QR de emparejamiento de la app cliente.")


@users_app.command("add")
def add(
    user_id: str = typer.Argument(..., metavar="ID", help="Slug: 2 a 32 de a-z, 0-9 o '-'."),
    name: Optional[str] = typer.Option(None, "--nombre", help="Nombre visible (default: el ID)."),
    operator: bool = typer.Option(False, "--operator", help="Rol operator (default: guest)."),
    agents: Optional[str] = typer.Option(
        None, "--agents", help="Agentes permitidos, separados por coma (default: todos)."
    ),
    qr: bool = _QR,
) -> None:
    """Da de alta al usuario e imprime su primer token."""
    user, token = _run(_manage().add(user_id, name=name, operator=operator, agents=agents))
    typer.echo(f"Usuario creado: {_line(user)}")
    _print_token(token, qr=qr)


@users_app.command("token")
def token(user_id: str = typer.Argument(..., metavar="ID"), qr: bool = _QR) -> None:
    """Emite un token nuevo (invalida el pendiente) y lo imprime."""
    _print_token(_run(_manage().token(user_id)), qr=qr)


@users_app.command("list")
def list_items() -> None:
    """Lista los usuarios."""
    users = _run(_manage().list())
    if not users:
        typer.echo("No hay usuarios. Creá uno con: inaki users add <id> --operator")
        return
    for user in users:
        typer.echo(_line(user))


@users_app.command("show")
def show(user_id: str = typer.Argument(..., metavar="ID")) -> None:
    """Muestra un usuario."""
    user = _run(_manage().show(user_id))
    typer.echo(_line(user))
    typer.echo(f"nombre: {user.name}")


@users_app.command("links")
def links(user_id: str = typer.Argument(..., metavar="ID")) -> None:
    """Lista las puertas (canal, id externo) vinculadas al usuario."""
    links = _run(_manage().links(user_id))
    if not links:
        typer.echo("Sin vínculos.")
        return
    for link in links:
        label = f"  {link.label}" if link.label else ""
        typer.echo(f"{link.channel}:{link.external_id}{label}")


@users_app.command("unlink")
def unlink(
    channel: str = typer.Argument(..., help="Canal (ej. telegram)."),
    external_id: str = typer.Argument(..., metavar="ID_EXTERNO"),
) -> None:
    """Borra el vínculo de una puerta."""
    if not _run(_manage().unlink(channel, external_id)):
        typer.echo(f"Error: {channel}:{external_id} no estaba vinculado.", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"Vínculo {channel}:{external_id} borrado.")


@users_app.command("role")
def role(
    user_id: str = typer.Argument(..., metavar="ID"),
    role: str = typer.Argument(..., help="operator o guest."),
) -> None:
    """Cambia el rol del usuario."""
    from inaki.kernel.domain.identity import UserRole

    try:
        new_role = UserRole(role)
    except ValueError:
        typer.echo(f"Error: rol inválido '{role}'. Usá: operator o guest.", err=True)
        raise typer.Exit(code=1)
    _run(_manage().role(user_id, new_role))
    typer.echo(f"{user_id}: rol {new_role.value}.")


@users_app.command("agents")
def agents(
    user_id: str = typer.Argument(..., metavar="ID"),
    agents: str = typer.Argument(..., metavar="A,B|todos", help="Agentes permitidos o 'todos'."),
) -> None:
    """Fija los agentes permitidos del usuario."""
    _run(_manage().agents(user_id, agents))
    typer.echo(f"{user_id}: agentes={agents}.")


@users_app.command("rename")
def rename(
    user_id: str = typer.Argument(..., metavar="ID"),
    name: str = typer.Argument(...),
) -> None:
    """Cambia el nombre visible."""
    _run(_manage().rename(user_id, name))
    typer.echo(f"{user_id}: nombre '{name}'.")


@users_app.command("revoke")
def revoke(user_id: str = typer.Argument(..., metavar="ID")) -> None:
    """Revoca al usuario: deja de resolver y de ser operador, al instante."""
    _run(_manage().revoke(user_id))
    typer.echo(f"{user_id}: revocado.")


@users_app.command("remove")
def remove(
    user_id: str = typer.Argument(..., metavar="ID"),
    yes: bool = typer.Option(False, "--yes", "-y", help="No pedir confirmación."),
) -> None:
    """Borra al usuario con sus tokens y vínculos; el ID queda libre para un nuevo ``add``.

    No borra historial ni recuerdos ya reetiquetados con esa identidad."""
    if not yes:
        typer.confirm(f"¿Borrar al usuario '{user_id}' con sus tokens y vínculos?", abort=True)
    _run(_manage().remove(user_id))
    typer.echo(f"{user_id}: borrado.")
