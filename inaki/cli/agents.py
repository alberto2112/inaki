"""``inaki agents`` — agent administration without the daemon.

``inaki agents avatar set|rm`` is the CLI surface of ``IAgentAvatars`` (the same
implementation the gateway serves over ``/v1``). It writes the agent's folder directly, and
no daemon reload is needed: the gateway reads the file on every request.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import typer

from inaki.cli._common import reject_remote
from inaki.shared.errors import AgentNotFoundError, AvatarError, AvatarTooLargeError

if TYPE_CHECKING:
    from inaki.kernel.ports.agent_avatar_port import IAgentAvatars

agents_app = typer.Typer(help="Agentes: avatar (sin daemon).")
avatar_app = typer.Typer(help="Foto del agente, guardada en su carpeta.")
agents_app.add_typer(avatar_app, name="avatar")


@agents_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "agents")


def _avatars() -> "IAgentAvatars":
    """The avatar store over the instance home, validated with the startup loader."""
    from inaki.agents.wiring import build_agent_avatars
    from inaki.config import AgentRegistry, ensure_user_config, load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home

    home = get_inaki_home()
    config_dir, agents_dir = home / "config", home / "agents"
    with config_boundary(str(home)):
        ensure_user_config(config_dir, agents_dir)
        issues = ConfigIssues(echo=True)
        _, global_raw = load_global_config(config_dir, issues=issues)
        registry = AgentRegistry(agents_dir, global_raw, issues=issues)
    return build_agent_avatars(registry.agent_dir)


def _fail(message: str) -> "typer.Exit":
    typer.echo(f"Error: {message}", err=True)
    return typer.Exit(code=1)


@avatar_app.command("set")
def avatar_set(
    agent_id: str = typer.Argument(..., help="Id del agente (solo agentes principales)."),
    file: Path = typer.Argument(..., help="Imagen (PNG, JPEG, WebP…): se recorta y recodifica."),
) -> None:
    """Pone o reemplaza el avatar del agente."""
    avatars = _avatars()
    try:
        data = file.expanduser().read_bytes()
    except OSError as exc:
        raise _fail(f"no pude leer '{file}': {exc.strerror or exc}")
    try:
        version = avatars.set(agent_id, data)
    except AgentNotFoundError:
        raise _fail(f"el agente '{agent_id}' no existe (o es un sub-agente: no tiene avatar).")
    except AvatarTooLargeError as exc:
        raise _fail(
            f"la imagen pesa {exc.size_bytes} bytes y el límite es {exc.limit_bytes} bytes."
        )
    except AvatarError as exc:
        raise _fail(str(exc))
    typer.echo(f"Avatar de '{agent_id}' actualizado (versión {version}).")


@avatar_app.command("rm")
def avatar_rm(
    agent_id: str = typer.Argument(..., help="Id del agente."),
) -> None:
    """Quita el avatar del agente (sin avatar no es un error)."""
    try:
        removed = _avatars().remove(agent_id)
    except AgentNotFoundError:
        raise _fail(f"el agente '{agent_id}' no existe (o es un sub-agente: no tiene avatar).")
    if removed:
        typer.echo(f"Avatar eliminado de '{agent_id}'.")
    else:
        typer.echo(f"'{agent_id}' no tenía avatar.")
