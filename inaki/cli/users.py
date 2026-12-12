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

from inaki.shared.errors import IdentityError

if TYPE_CHECKING:
    from cryptography import x509

    from inaki.config.schema.root import GlobalConfig
    from inaki.identity.domain.token import TokenGenerado
    from inaki.identity.domain.usuario import Usuario
    from inaki.identity.use_cases.manage_users import ManageUsersUseCase

users_app = typer.Typer(help="Alta y administración de usuarios (identity.db, sin daemon).")

_T = TypeVar("_T")


def _global_config() -> "GlobalConfig":
    from inaki.cli._common import resolve_dirs
    from inaki.config import load_global_config
    from inaki.config.boundary import borde_de_config
    from inaki.config.home import get_inaki_home

    config_dir, _ = resolve_dirs()
    with borde_de_config(str(get_inaki_home())):
        global_config, _ = load_global_config(config_dir)
    return global_config


def _manage() -> "ManageUsersUseCase":
    """El use case sobre ``identity.db`` del home de instancia (sin ensamblar el proceso)."""
    from inaki.identity.wiring import build_identity_cli

    return build_identity_cli(_global_config().identity)


def certificado_gateway() -> "x509.Certificate | None":
    """El certificado TLS del listener del gateway, o ``None`` si el canal nunca arrancó."""
    from inaki.channels.gateway.config import GatewayListenerConfig
    from inaki.channels.gateway.tls import cargar_certificado
    from inaki.config.boundary import borde_de_config
    from inaki.config.home import get_inaki_home

    cfg = _global_config().listener("gateway", GatewayListenerConfig)
    if cfg is None:
        with borde_de_config(str(get_inaki_home())):
            cfg = GatewayListenerConfig()
    return cargar_certificado(Path(cfg.tls_dir))


def imprimir_qr(texto: str) -> None:
    """Dibuja ``texto`` como QR en la terminal con fondos ANSI fijos.

    Oscuro va en negro y claro en blanco brillante: el texto y el fondo por defecto
    de la terminal invertirían el QR en un tema claro y el escáner no lo leería.
    """
    import segno

    colores = {True: "\x1b[40m", False: "\x1b[107m"}
    for fila in segno.make(texto, error="m").matrix_iter(border=4):
        print("".join(f"{colores[bool(bit)]}  \x1b[0m" for bit in fila))


def _correr(coro: Awaitable[_T]) -> _T:
    """Corre la corrutina y convierte un error de identidad en una línea + exit 1."""
    try:
        return asyncio.run(coro)  # type: ignore[arg-type]
    except (IdentityError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)


def _agentes_txt(usuario: "Usuario") -> str:
    return "todos" if usuario.agentes is None else ",".join(sorted(usuario.agentes))


def _linea(usuario: "Usuario") -> str:
    estado = " (revocado)" if usuario.revocado_en is not None else ""
    return f"{usuario.id}  {usuario.rol.value}  agentes={_agentes_txt(usuario)}{estado}"


def _imprimir_token(token: "TokenGenerado", *, qr: bool = False) -> None:
    typer.echo(f"Token de registro: {token.mostrar()}")
    typer.echo("Mandáselo al bot por privado para vincular esa cuenta.")
    if qr:
        _imprimir_qr_de_emparejamiento(token.mostrar())


def _imprimir_qr_de_emparejamiento(token: str) -> None:
    """QR para la app cliente: token + pin del certificado, o el token pelado si no hay."""
    from inaki.channels.gateway.tls import contenido_qr, huella, pin

    cert = certificado_gateway()
    imprimir_qr(contenido_qr(token, pin(cert) if cert is not None else None))
    if cert is not None:
        typer.echo(f"Huella del servidor: {huella(cert)}")
        typer.echo("La app la muestra al emparejar: tiene que coincidir.")
    else:
        typer.echo(
            "El canal gateway todavía no generó su certificado (arrancá el daemon): "
            "el QR lleva solo el token."
        )


_QR = typer.Option(False, "--qr", help="Dibuja además el QR de emparejamiento de la app cliente.")


@users_app.command("add")
def add(
    usuario_id: str = typer.Argument(..., metavar="ID", help="Slug: 2 a 32 de a-z, 0-9 o '-'."),
    nombre: Optional[str] = typer.Option(None, "--nombre", help="Nombre visible (default: el ID)."),
    operador: bool = typer.Option(False, "--operador", help="Rol operador (default: invitado)."),
    agents: Optional[str] = typer.Option(
        None, "--agents", help="Agentes permitidos, separados por coma (default: todos)."
    ),
    qr: bool = _QR,
) -> None:
    """Da de alta al usuario e imprime su primer token."""
    usuario, token = _correr(
        _manage().add(usuario_id, nombre=nombre, operador=operador, agentes=agents)
    )
    typer.echo(f"Usuario creado: {_linea(usuario)}")
    _imprimir_token(token, qr=qr)


@users_app.command("token")
def token(usuario_id: str = typer.Argument(..., metavar="ID"), qr: bool = _QR) -> None:
    """Emite un token nuevo (invalida el pendiente) y lo imprime."""
    _imprimir_token(_correr(_manage().token(usuario_id)), qr=qr)


@users_app.command("list")
def listar() -> None:
    """Lista los usuarios."""
    usuarios = _correr(_manage().list())
    if not usuarios:
        typer.echo("No hay usuarios. Creá uno con: inaki users add <id> --operador")
        return
    for usuario in usuarios:
        typer.echo(_linea(usuario))


@users_app.command("show")
def show(usuario_id: str = typer.Argument(..., metavar="ID")) -> None:
    """Muestra un usuario."""
    usuario = _correr(_manage().show(usuario_id))
    typer.echo(_linea(usuario))
    typer.echo(f"nombre: {usuario.nombre}")


@users_app.command("links")
def links(usuario_id: str = typer.Argument(..., metavar="ID")) -> None:
    """Lista las puertas (canal, id externo) vinculadas al usuario."""
    vinculos = _correr(_manage().links(usuario_id))
    if not vinculos:
        typer.echo("Sin vínculos.")
        return
    for vinculo in vinculos:
        etiqueta = f"  {vinculo.etiqueta}" if vinculo.etiqueta else ""
        typer.echo(f"{vinculo.canal}:{vinculo.id_externo}{etiqueta}")


@users_app.command("unlink")
def unlink(
    canal: str = typer.Argument(..., help="Canal (ej. telegram)."),
    id_externo: str = typer.Argument(..., metavar="ID_EXTERNO"),
) -> None:
    """Borra el vínculo de una puerta."""
    if not _correr(_manage().unlink(canal, id_externo)):
        typer.echo(f"Error: {canal}:{id_externo} no estaba vinculado.", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"Vínculo {canal}:{id_externo} borrado.")


@users_app.command("role")
def role(
    usuario_id: str = typer.Argument(..., metavar="ID"),
    rol: str = typer.Argument(..., help="operador o invitado."),
) -> None:
    """Cambia el rol del usuario."""
    from inaki.kernel.domain.identity import Rol

    try:
        rol_nuevo = Rol(rol)
    except ValueError:
        typer.echo(f"Error: rol inválido '{rol}'. Usá: operador o invitado.", err=True)
        raise typer.Exit(code=1)
    _correr(_manage().role(usuario_id, rol_nuevo))
    typer.echo(f"{usuario_id}: rol {rol_nuevo.value}.")


@users_app.command("agents")
def agents(
    usuario_id: str = typer.Argument(..., metavar="ID"),
    agentes: str = typer.Argument(..., metavar="A,B|todos", help="Agentes permitidos o 'todos'."),
) -> None:
    """Fija los agentes permitidos del usuario."""
    _correr(_manage().agents(usuario_id, agentes))
    typer.echo(f"{usuario_id}: agentes={agentes}.")


@users_app.command("rename")
def rename(
    usuario_id: str = typer.Argument(..., metavar="ID"),
    nombre: str = typer.Argument(...),
) -> None:
    """Cambia el nombre visible."""
    _correr(_manage().rename(usuario_id, nombre))
    typer.echo(f"{usuario_id}: nombre '{nombre}'.")


@users_app.command("revoke")
def revoke(usuario_id: str = typer.Argument(..., metavar="ID")) -> None:
    """Revoca al usuario: deja de resolver y de ser operador, al instante."""
    _correr(_manage().revoke(usuario_id))
    typer.echo(f"{usuario_id}: revocado.")


@users_app.command("remove")
def remove(
    usuario_id: str = typer.Argument(..., metavar="ID"),
    yes: bool = typer.Option(False, "--yes", "-y", help="No pedir confirmación."),
) -> None:
    """Borra al usuario con sus tokens y vínculos; el ID queda libre para un nuevo ``add``.

    No borra historial ni recuerdos ya reetiquetados con esa identidad."""
    if not yes:
        typer.confirm(f"¿Borrar al usuario '{usuario_id}' con sus tokens y vínculos?", abort=True)
    _correr(_manage().remove(usuario_id))
    typer.echo(f"{usuario_id}: borrado.")
