"""Comandos de operación contra el daemon: ``inspect``, ``reload``, ``consolidate`` y ``gen-docs``."""

from __future__ import annotations

import json
from typing import Optional

import typer

from inaki.cli import _common


def inspect(
    ctx: typer.Context,
    message: str = typer.Argument(
        ...,
        metavar="MESSAGE",
        help="Mensaje para inspeccionar el pipeline RAG (sin llamar al LLM)",
    ),
    agent: Optional[str] = typer.Option(
        None,
        "--agent",
        metavar="AGENT_ID",
        help="ID del agente (default: agente por defecto del global)",
    ),
) -> None:
    """Inspecciona el pipeline RAG para un mensaje sin llamar al LLM."""
    remote_url: Optional[str] = ctx.obj.get("remote_url") if ctx.obj else None
    remote_key: Optional[str] = ctx.obj.get("remote_key") if ctx.obj else None
    config_dir, _ = _common.resolve_dirs()

    client, global_config = _common.build_daemon_client(config_dir, remote_url, remote_key)
    _common.require_daemon(client)
    agent_id = agent or global_config.app.default_agent
    import json

    result = _common.handle_daemon_errors(lambda: client.inspect(agent_id, message))
    print(json.dumps(result, indent=2, ensure_ascii=False))


def reload(
    ctx: typer.Context,
) -> None:
    """Reinicia el daemon: cierra todos los canales, recarga config y vuelve a levantar."""
    remote_url: Optional[str] = ctx.obj.get("remote_url") if ctx.obj else None
    remote_key: Optional[str] = ctx.obj.get("remote_key") if ctx.obj else None
    config_dir, _ = _common.resolve_dirs()

    client, _ = _common.build_daemon_client(config_dir, remote_url, remote_key)
    _common.require_daemon(client)

    response = _common.handle_daemon_errors(lambda: client.daemon_reload())
    # El reload manual descarta los cambios de runtime (``config set``): se avisa cuáles
    # antes de reiniciar. Un daemon anterior a la feature no trae el campo.
    discarded = (response or {}).get("overrides_descartados") or []
    if discarded:
        print(f"Se descartan {len(discarded)} cambio(s) de runtime:")
        for line in discarded:
            print(f"  - {line}")
    print("Daemon reiniciando...")


def gen_docs() -> None:
    """[dev] Regenera la documentación derivada del schema de configuración.

    Dos artefactos, una sola fuente (los docstrings del schema):
      - `docs/config-reference.md`   — referencia exhaustiva de campos.
      - `config/global.example.yaml` — referencia comentada en formato YAML.

    Tooling de desarrollo: solo tiene sentido desde el repo. El test de drift
    `test_config_docs_drift.py` falla si alguno quedó desincronizado del
    schema — correr esto lo resuelve.
    """
    from pathlib import Path

    from inaki.config.docs import generate_config_reference, generate_global_example

    root = Path(__file__).resolve().parents[2]
    artifacts = (
        (root / "docs" / "config-reference.md", generate_config_reference),
        (root / "config" / "global.example.yaml", generate_global_example),
    )
    for target, generate in artifacts:
        if not target.parent.is_dir():
            typer.echo(f"error: no existe {target.parent} (¿fuera del repo?)", err=True)
            raise typer.Exit(1)
        target.write_text(generate(), encoding="utf-8")
        typer.echo(f"✓ regenerado {target}")


def consolidate(
    ctx: typer.Context,
    agent: Optional[str] = typer.Option(
        None,
        "--agent",
        metavar="AGENT_ID",
        help="Consolida solo ese agente; falla si tiene memories.consolidation.enabled en false. "
        "Default: todos los que la tienen encendida.",
    ),
) -> None:
    """Consolida la memoria ahora, vía el daemon."""
    remote_url: Optional[str] = ctx.obj.get("remote_url") if ctx.obj else None
    remote_key: Optional[str] = ctx.obj.get("remote_key") if ctx.obj else None
    config_dir, _ = _common.resolve_dirs()

    client, _ = _common.build_daemon_client(config_dir, remote_url, remote_key)
    _common.require_daemon(client)
    result = _common.handle_daemon_errors(lambda: client.consolidate(agent))
    print(json.dumps(result, indent=2, ensure_ascii=False))
