"""``inaki backup`` — export the instance's data to a backup ZIP, without the daemon.

Works with the daemon running or stopped: every database is copied with ``VACUUM INTO``,
which is consistent with a live writer. The config is validated with the same loader as
startup first: exporting an instance that does not load would pack paths nobody can trust.

Credentials never travel in this version: every ``secret`` field of the YAML layers is
removed, and ``secret.key``, ``tool_config.yaml``, paired devices, registration tokens and
``shell_exec`` / ``webhook`` scheduled tasks are left out (the manifest lists each one).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer

backup_app = typer.Typer(help="Copias de seguridad de la instancia (sin daemon).")


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


@backup_app.command("export")
def export(
    output: Optional[Path] = typer.Option(
        None,
        "--output",
        "-o",
        metavar="DIR",
        help="Carpeta donde dejar el ZIP (default: <home>/backups).",
    ),
    include_caches: bool = typer.Option(
        False,
        "--include-caches",
        help="Incluir cachés reconstruibles (embeddings, índices de knowledge, modelos, "
        "miniaturas): el ZIP pesa más pero el destino no tiene que re-indexar.",
    ),
) -> None:
    """Exporta TODA la instancia a un ZIP, sin credenciales."""
    from inaki.app.backup_plan import build_export_plan
    from inaki.backup.wiring import build_export_backup
    from inaki.config import AgentRegistry, ensure_user_config, load_global_config
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home
    from inaki.shared.errors import BackupError

    home = get_inaki_home()
    config_dir, agents_dir = home / "config", home / "agents"
    with config_boundary(str(home)):
        ensure_user_config(config_dir, agents_dir)
        global_cfg, global_raw = load_global_config(config_dir)
        registry = AgentRegistry(agents_dir, global_raw)

    try:
        plan = build_export_plan(
            home,
            global_cfg,
            registry,
            include_caches=include_caches,
            output_dir=output.expanduser() if output else None,
        )
        result = build_export_backup().execute(plan)
    except OSError as exc:
        typer.echo(f"Error: no pude leer la instancia: {exc}", err=True)
        raise typer.Exit(1) from exc
    except BackupError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc

    typer.echo(f"Copia creada: {result.path}")
    typer.echo(f"{result.entries} ficheros, {_human(result.size)} comprimido.")
    if result.omissions:
        typer.echo("No incluido:")
        for omission in result.omissions:
            typer.echo(f"  - {omission.what} ({omission.reason})")
    for warning in result.warnings:
        typer.echo(f"Aviso: {warning}")
