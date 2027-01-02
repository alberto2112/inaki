"""``inaki backup`` — export the instance's data to a backup ZIP, without the daemon.

Works with the daemon running or stopped: every database is copied with ``VACUUM INTO``,
which is consistent with a live writer. The config is validated with the same loader as
startup first: exporting an instance that does not load would pack paths nobody can trust.

Credentials stay out by default: every ``secret`` field of the YAML layers is removed, and
``secret.key``, ``tool_config.yaml``, paired devices, registration tokens and ``shell_exec``
/ ``webhook`` scheduled tasks are left out (the manifest lists each one). With
``--include-sensitive`` (a warning to accept, then a password) they travel encrypted in
``secrets.enc``. ``--agent`` and the other selectors export part of the instance: the
shared databases are cut to the selected agents' rows (``inaki backup inspect`` lists
what there is).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Optional, cast

import typer

from inaki.cli._common import reject_remote

if TYPE_CHECKING:
    from inaki.app.backup_catalog import CatalogItem
    from inaki.backup.selection import WorkspaceMode
    from inaki.config import AgentRegistry, GlobalConfig

backup_app = typer.Typer(help="Copias de seguridad de la instancia (sin daemon).")


@backup_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "backup")


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


_SENSITIVE_WARNING = """\
ATENCIÓN: vas a incluir datos sensibles en la copia.

Viajan cifrados con tu contraseña, dentro de secrets.enc:
  - las credenciales de la configuración (API keys, tokens de bots, contraseñas);
  - secret.key y config/tool_config.yaml (la config cifrada de las tools);
  - el certificado TLS del gateway y los dispositivos emparejados;
  - los tokens de registro de usuarios;
  - las tareas programadas con comandos o webhooks;
  - el estado de las extensiones en data/ (sesiones, cookies).

Quien tenga el ZIP y la contraseña tiene acceso a todo eso. Si la olvidás, esos datos no
se pueden recuperar. Guardá la copia en un lugar seguro.
"""


def _names(values: list[str] | None, none: bool, flag: str, no_flag: str) -> frozenset[str] | None:
    if none and values:
        typer.echo(f"Error: {flag} y {no_flag} se excluyen.", err=True)
        raise typer.Exit(2)
    if none:
        return frozenset()
    return frozenset(values) if values else None


def _password(password_file: Path | None) -> str:
    from inaki.backup.vault import read_password_file, validate_password
    from inaki.shared.errors import BackupError

    try:
        if password_file is not None:
            password = read_password_file(password_file.expanduser())
        else:
            password = typer.prompt(
                "Contraseña para los datos sensibles",
                hide_input=True,
                confirmation_prompt="Repetila",
            )
        validate_password(password)
    except BackupError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    except typer.Abort as exc:
        typer.echo(
            "Error: no se pudo leer la contraseña (¿sin terminal? usá --password-file).", err=True
        )
        raise typer.Exit(1) from exc
    return password


@backup_app.command("export")
def export(
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        metavar="DIR",
        help="Carpeta donde dejar el ZIP (default: <home>/backups).",
    ),
    agent: Optional[list[str]] = typer.Option(
        None,
        "--agent",
        metavar="ID",
        help="Exportar solo este agente principal (repetible). Las bases compartidas se "
        "recortan a sus filas. Default: todos.",
    ),
    no_agents: bool = typer.Option(False, "--no-agents", help="Ningún agente principal."),
    sub_agent: Optional[list[str]] = typer.Option(
        None, "--sub-agent", metavar="ID", help="Exportar solo este subagente (repetible)."
    ),
    no_sub_agents: bool = typer.Option(False, "--no-sub-agents", help="Ningún subagente."),
    no_config: bool = typer.Option(
        False, "--no-config", help="Sin config/global.yaml (los agentes llevan la suya)."
    ),
    db: Optional[list[str]] = typer.Option(
        None,
        "--db",
        metavar="KIND",
        help="Exportar solo esta base (repetible): memories, history, identity, scheduler, "
        "gateway, faces, telegram_files. Default: todas; con --agent, todas menos faces "
        "(no se puede recortar por agente).",
    ),
    no_dbs: bool = typer.Option(False, "--no-dbs", help="Ninguna base de datos."),
    workspace: Optional[str] = typer.Option(
        None,
        "--workspace",
        metavar="MODO",
        help="all (entero), referenced (solo los ficheros que mencionan las filas "
        "exportadas) o none. Default: all; con --agent, referenced.",
    ),
    ext: Optional[list[str]] = typer.Option(
        None, "--ext", metavar="NOMBRE", help="Exportar solo esta extensión compartida (repetible)."
    ),
    no_ext: bool = typer.Option(False, "--no-ext", help="Ninguna extensión compartida."),
    include_caches: bool = typer.Option(
        False,
        "--include-caches",
        help="Incluir cachés reconstruibles (embeddings, índices de knowledge, modelos, "
        "miniaturas): el ZIP pesa más pero el destino no tiene que re-indexar.",
    ),
    include_sensitive: bool = typer.Option(
        False,
        "--include-sensitive",
        help="Incluir credenciales y claves, cifradas con una contraseña (pide confirmación).",
    ),
    password_file: Optional[Path] = typer.Option(
        None,
        "--password-file",
        metavar="FICHERO",
        help="Leer la contraseña de este fichero en vez de pedirla (automatización).",
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Aceptar la advertencia de datos sensibles sin preguntar."
    ),
) -> None:
    """Exporta la instancia (o la parte elegida) a un ZIP. Sin credenciales salvo
    --include-sensitive, que las cifra con una contraseña."""
    from inaki.app.backup_plan import build_export_plan
    from inaki.backup.retention import purge_home_backups
    from inaki.backup.selection import Selection
    from inaki.backup.wiring import build_export_backup
    from inaki.shared.errors import BackupError

    if workspace is not None and workspace not in ("all", "referenced", "none"):
        typer.echo("Error: --workspace es all, referenced o none.", err=True)
        raise typer.Exit(2)
    if password_file is not None and not include_sensitive:
        typer.echo("Error: --password-file solo tiene sentido con --include-sensitive.", err=True)
        raise typer.Exit(2)
    selection = Selection(
        agents=_names(agent, no_agents, "--agent", "--no-agents"),
        sub_agents=_names(sub_agent, no_sub_agents, "--sub-agent", "--no-sub-agents"),
        config=not no_config,
        databases=_names(db, no_dbs, "--db", "--no-dbs"),
        workspace=cast("WorkspaceMode | None", workspace),  # checked above
        extensions=_names(ext, no_ext, "--ext", "--no-ext"),
        caches=include_caches,
    )

    home, global_cfg, registry = _load_instance()
    password: str | None = None
    if include_sensitive:
        typer.echo(_SENSITIVE_WARNING)
        if yes or typer.confirm("¿Aceptás incluir los datos sensibles?", default=False):
            password = _password(password_file)
            selection = replace(selection, sensitive=True)
        else:
            typer.echo("Datos sensibles descartados: la copia sale sin ellos.")

    try:
        plan = build_export_plan(
            home,
            global_cfg,
            registry,
            include_caches=include_caches,
            output_dir=output.expanduser() if output else None,
            selection=selection,
        )
        expired = purge_home_backups(
            home,
            plan.output_dir,
            days=global_cfg.backup.retention_days,
            now=datetime.now(timezone.utc),
        )
        result = build_export_backup().execute(plan, password=password)
    except OSError as exc:
        typer.echo(f"Error: no pude leer la instancia: {exc}", err=True)
        raise typer.Exit(1) from exc
    except BackupError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

    typer.echo(f"Copia creada: {result.path}")
    if expired:
        typer.echo(f"Borradas {len(expired)} copia(s) caducadas (backup.retention_days).")
    typer.echo(f"{result.entries} ficheros, {_human(result.size)} comprimido.")
    if password is not None:
        typer.echo("Datos sensibles cifrados en secrets.enc.")
    if result.omissions:
        typer.echo("No incluido:")
        for omission in result.omissions:
            typer.echo(f"  - {omission.what} ({omission.reason})")
    for warning in result.warnings:
        typer.echo(f"Aviso: {warning}")


def _load_instance() -> tuple[Path, GlobalConfig, AgentRegistry]:
    """Home, global config and agent registry, validated with the startup loader."""
    from inaki.config import AgentRegistry, ensure_user_config, load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home

    home = get_inaki_home()
    config_dir, agents_dir = home / "config", home / "agents"
    with config_boundary(str(home)):
        ensure_user_config(config_dir, agents_dir)
        issues = ConfigIssues(echo=True)
        global_cfg, global_raw = load_global_config(config_dir, issues=issues)
        registry = AgentRegistry(agents_dir, global_raw, issues=issues)
    return home, global_cfg, registry


@backup_app.command("inspect")
def inspect(
    as_json: bool = typer.Option(False, "--json", help="Salida en JSON (para la interfaz)."),
) -> None:
    """Lista lo que se puede exportar: tamaños, filas por agente y dependencias sugeridas."""
    import json

    from inaki.app.backup_catalog import build_catalog
    from inaki.shared.errors import BackupError

    home, global_cfg, registry = _load_instance()
    try:
        catalog = build_catalog(home, global_cfg, registry)
    except BackupError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    except OSError as exc:
        typer.echo(f"Error: no pude leer la instancia: {exc}", err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(json.dumps(catalog.to_dict(), ensure_ascii=False, indent=2))
        return

    def section(title: str, items: list[CatalogItem]) -> None:
        typer.echo(f"{title}:")
        if not items:
            typer.echo("  (ninguno)")
        for item in items:
            counts = ", ".join(f"{k}: {v}" for k, v in sorted(item.counts.items()))
            typer.echo(f"  {item.id}  {_human(item.size)}" + (f"  ({counts})" if counts else ""))
            for s in item.suggests:
                typer.echo(f"    sugiere {s.category} '{s.id}': {s.reason}")

    section("Agentes", catalog.agents)
    section("Subagentes", catalog.sub_agents)
    section("Bases de datos", catalog.databases)
    section("Extensiones", catalog.extensions)
    section("Workspaces", catalog.workspaces)
    typer.echo(f"Configuración: {_human(catalog.config_size)}")
    typer.echo(f"Cachés (--include-caches): {_human(catalog.caches_size)}")
    for warning in catalog.warnings:
        typer.echo(f"Aviso: {warning}")
