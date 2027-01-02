"""
config_cli — inspección de la configuración efectiva.

Sub-app de Typer:
  config show [--agent ID] [--origin] [--json] [--secrets]
  config get <ruta> [--agent ID] [--json]
  config web  [--port N] [--host H]   (vive en ``inaki/cli/config_web.py``: monta un canal)

Responde "¿qué config está viendo el runtime, y de dónde sale cada valor?" sin
tener que abrir los YAML y hacer el merge a mano. Los secretos SIEMPRE salen
redactados: el output está pensado para pegarse en un issue.

Acá se inyecta lo que el use case necesita (los defaults del schema y qué
campos son credenciales) para que el use case no lo conozca. Esa introspección
vive en ``inaki/config/introspection.py`` — la comparte con el container, que
arma la misma vista para la tool ``config`` del LLM.
"""

from __future__ import annotations

import json as json_lib
from typing import TYPE_CHECKING, Any, Optional

import typer

if TYPE_CHECKING:
    from inaki.config.use_cases.show_effective import ConfigWithOrigin, EffectiveField

config_app = typer.Typer(help="Inspeccionar y editar la configuración efectiva.")


def _build_use_case():
    from inaki.config.adapters.repaired_layers import RepairedLayers
    from inaki.config.adapters.yaml_repository import YamlRepository
    from inaki.config.home import get_inaki_home
    from inaki.config.introspection import schema_defaults, secret_paths
    from inaki.config.use_cases.show_effective import ShowEffectiveConfigUseCase

    home = get_inaki_home()
    return ShowEffectiveConfigUseCase(
        repo=RepairedLayers(YamlRepository(config_dir=home / "config", agents_dir=home / "agents")),
        defaults=schema_defaults(),
        secret_paths=secret_paths(),
    )


def _validated_view(agent: Optional[str]) -> "ConfigWithOrigin":
    """La config efectiva, tras comprobar que el arranque la aceptaría."""
    from inaki.config import AgentRegistry, ensure_user_config, load_global_config
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home
    from inaki.config.tolerance import ConfigIssues

    home = get_inaki_home()
    config_dir, agents_dir = home / "config", home / "agents"

    # Esta vista promete "la que ve el runtime, no la que está escrita" — y sin este
    # paso mentía. El use case mergea los YAML CRUDOS contra los defaults del
    # schema y NO valida: una config que aborta el arranque salía por acá con
    # exit 0, listando un `llm.api_key` legacy como credencial configurada y un
    # `schedulr:` como campo válido. El operador leía el OK de la única
    # herramienta de diagnóstico que tiene, mientras el daemon se negaba a
    # levantar por ese mismísimo campo. Una herramienta que no puede decir "esto
    # no carga" es peor que no tenerla.
    #
    # Se valida con el MISMO loader del arranque (global + todos los agentes +
    # unicidad de canal): así `show` no puede discrepar del daemon por
    # construcción. Que aborte por un agente distinto del consultado es
    # deliberado. Lo que el arranque ignora sale por stderr y NO aparece en la vista.
    with config_boundary(str(home)):
        ensure_user_config(config_dir, agents_dir)
        issues = ConfigIssues(echo=True)
        _, global_raw = load_global_config(config_dir, issues=issues)
        AgentRegistry(agents_dir, global_raw, issues=issues)

    from inaki.shared.errors import AgentNotFoundError

    try:
        return _build_use_case().execute(agent)
    except AgentNotFoundError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _echo_fields_json(agent_id: Optional[str], fields: "list[EffectiveField]") -> None:
    typer.echo(
        json_lib.dumps(
            {
                "agent": agent_id,
                "campos": [
                    {
                        "path": c.path,
                        "valor": c.value,
                        "origen": c.source,
                        "secreto": c.is_secret,
                        "configurado": c.configured,
                    }
                    for c in fields
                ],
            },
            indent=2,
            ensure_ascii=False,
            default=str,
        )
    )


@config_app.command("show")
def show(
    agent: Optional[str] = typer.Option(
        None, "--agent", "-a", help="Agente cuya config efectiva se muestra."
    ),
    origin: bool = typer.Option(
        False, "--origin", help="Anota de qué capa sale cada valor (default/global/agent)."
    ),
    json_output: bool = typer.Option(False, "--json", help="Salida JSON."),
    secrets: bool = typer.Option(
        False, "--secrets", help="Solo las credenciales: cuáles están puestas y cuáles faltan."
    ),
) -> None:
    """Muestra la config efectiva — la que ve el runtime, no la que está escrita.

    Los valores secretos salen siempre redactados: el output se puede pegar en
    un issue sin filtrar credenciales.
    """
    view = _validated_view(agent)
    fields = view.secrets() if secrets else view.fields

    if json_output:
        _echo_fields_json(view.agent_id, fields)
        return

    if not fields:
        typer.echo("(sin campos)" if not secrets else "(el schema no declara credenciales)")
        return

    width = max(len(c.path) for c in fields)
    for c in fields:
        mark = "🔒 " if c.is_secret else "   "
        line = f"{mark}{c.path.ljust(width)}  {c.value}"
        if origin:
            line += f"   [{c.source}]"
        typer.echo(line)


def _as_text(value: Any) -> str:
    """Un texto va tal cual (para ``$(inaki config get …)``); el resto, como JSON."""
    if isinstance(value, str):
        return value
    return json_lib.dumps(value, ensure_ascii=False, default=str)


@config_app.command("get")
def get(
    path: str = typer.Argument(..., metavar="RUTA", help="Ruta punteada. Ej: llm.model."),
    agent: Optional[str] = typer.Option(
        None, "--agent", "-a", help="Agente cuya config efectiva se lee."
    ),
    json_output: bool = typer.Option(False, "--json", help="Salida JSON, con el origen."),
) -> None:
    """Lee un valor de la config efectiva, o los campos de un bloque.

    Sale de los ficheros: no ve los cambios en memoria hechos con la tool `config`.
    Los secretos salen redactados.
    """
    from inaki.config.use_cases.runtime_config import suggest_paths

    view = _validated_view(agent)
    fields = [c for c in view.fields if c.path == path or c.path.startswith(f"{path}.")]
    if not fields:
        close = suggest_paths([c.path for c in view.fields], path)
        hint = f" ¿Quisiste decir {', '.join(close)}?" if close else ""
        typer.echo(f"Error: no existe el parámetro '{path}'.{hint}", err=True)
        raise typer.Exit(1)
    if json_output:
        _echo_fields_json(view.agent_id, fields)
    elif len(fields) == 1 and fields[0].path == path:
        typer.echo(_as_text(fields[0].value))
    else:
        width = max(len(c.path) for c in fields)
        for c in fields:
            typer.echo(f"{c.path.ljust(width)}  {_as_text(c.value)}")
