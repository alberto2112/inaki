"""Wiring del módulo config: la tool ``config`` (lectura y ``set``) que el LLM invoca y la UI web de config.

El snapshot se arma en el ARRANQUE porque acá vive la config ya validada que el
proceso usa: la tool no vuelve a tocar disco en ningún turno. Un reload
reconstruye el agente entero, así que el snapshot no puede quedar viejo
(convención "tool config — solo lectura, y el valor sale de MEMORIA").
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from inaki.config.adapters.yaml_repository import YamlRepository
from inaki.config.adapters.repaired_layers import RepairedLayers
from inaki.config.boundary import operator_errors
from inaki.config.home import get_inaki_home
from inaki.config.introspection import (
    SchemaField,
    schema_fields,
    schema_defaults,
    paths_fixed_at_runtime,
    secret_paths,
)
from inaki.config.merge import deep_merge
from inaki.config.ports import IReloadRequester
from inaki.config.runtime_overrides import RuntimeOverrides
from inaki.config.schema import AgentConfig, GlobalConfig
from inaki.config.tools.config_tool import ConfigTool, ConfigWrite
from inaki.config.tolerance import ConfigIssue, ConfigIssues
from inaki.config.use_cases.apply_changes import ApplyConfigChangesUseCase
from inaki.config.use_cases.manage_agents import ManageAgentsUseCase
from inaki.config.use_cases.manage_providers import ManageProvidersUseCase
from inaki.config.use_cases.runtime_config import RuntimeConfigUseCase
from inaki.config.use_cases.runtime_overrides import (
    ConstructionRejectedError,
    ManageOverridesUseCase,
)
from inaki.config.use_cases.show_effective import ShowEffectiveConfigUseCase
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import ConfigError

if TYPE_CHECKING:
    from inaki.config.loader import AgentRegistry

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConfigWeb:
    """Lo que la UI web de config consume: la vista efectiva, el carril de edición
    validado, la ayuda del schema y la lista de agentes. Quien la sirve (el admin
    server del daemon o ``inaki config web``) no conoce loader ni repo."""

    show: ShowEffectiveConfigUseCase
    apply: ApplyConfigChangesUseCase
    schema: list[SchemaField]
    issues: Callable[[], list[str]]
    """Lo que el arranque ignora hoy de los YAML o, si no carga, por qué."""
    agents: Callable[[], tuple[list[str], list[str]]]
    """``() -> (agentes regulares, sub-agentes)``, leídos de disco en cada llamada."""
    manage_agents: ManageAgentsUseCase
    manage_providers: ManageProvidersUseCase
    is_global_only: Callable[[str], bool]
    """``path -> True`` si ningún agente puede pisarlo (lo que el loader rechazaría)."""
    daemon: bool
    """``True`` en el admin server: la UI ofrece recargar el daemon tras guardar."""


def _load(
    config_dir: Path, agents_dir: Path, overrides: RuntimeOverrides
) -> tuple[GlobalConfig, AgentRegistry, ConfigIssues]:
    """La carga del arranque (global + todos los agentes), con lo que ignoraría."""
    from inaki.config.loader import AgentRegistry, load_global_config

    issues = ConfigIssues()
    global_cfg, global_raw = load_global_config(
        config_dir, runtime=overrides.global_layer(), issues=issues
    )
    registry = AgentRegistry(
        agents_dir, global_raw, runtime_per_agent=overrides.layers_per_agent(), issues=issues
    )
    return global_cfg, registry, issues


def build_config_web(*, daemon: bool) -> ConfigWeb:
    """La UI edita SOLO lo que arranca: ``validate`` es el loader del arranque entero
    (global + todos los agentes + unicidad de canal), y el use case deshace la
    escritura si lo rechaza (``borde-de-config``: una vista que no valida con el
    mismo loader puede decir "todo bien" sobre lo que no arranca)."""
    from inaki.config.loader import is_global_only_path

    home = get_inaki_home()
    config_dir, agents_dir = home / "config", home / "agents"
    repo = YamlRepository(config_dir=config_dir, agents_dir=agents_dir)

    def validate() -> set[ConfigIssue]:
        return set(_load(config_dir, agents_dir, RuntimeOverrides())[2])

    def current_issues() -> list[str]:
        try:
            return sorted(str(issue) for issue in validate())
        except operator_errors() as exc:
            return [str(exc)]

    return ConfigWeb(
        show=ShowEffectiveConfigUseCase(
            repo=RepairedLayers(repo), defaults=schema_defaults(), secret_paths=secret_paths()
        ),
        apply=ApplyConfigChangesUseCase(repo, validate),
        schema=schema_fields(),
        issues=current_issues,
        agents=lambda: (repo.list_agents(), repo.list_sub_agents()),
        manage_agents=ManageAgentsUseCase(repo, validate),
        manage_providers=ManageProvidersUseCase(repo, validate),
        is_global_only=is_global_only_path,
        daemon=daemon,
    )


def build_config_tool(
    global_cfg: GlobalConfig,
    agent_cfg: AgentConfig,
    overrides: RuntimeOverrides | None = None,
    *,
    reloader: IReloadRequester | None = None,
    verify_construction: Callable[[GlobalConfig, list[AgentConfig]], None] | None = None,
    get_channel_context: Callable[[], ChannelContext | None] | None = None,
    has_outbound: Callable[[str], bool] | None = None,
    config_dir: Path | None = None,
    agents_dir: Path | None = None,
) -> ConfigTool:
    """La tool ``config`` de UN agente: lectura siempre, ``set`` solo si hay de dónde aplicarlo.

    El VALOR sale de los objetos ya validados (``global_cfg`` como base, ``agent_cfg``
    encima: el mismo orden de capas del loader), no del merge de los YAML: es lo
    único que responde con qué está corriendo el proceso. El ORIGEN de cada valor
    sí sale de la vista de disco, leída en este mismo instante, cuando disco y
    memoria todavía coinciden.

    ``overrides`` es la capa de ``set``: los objetos validados YA la traen
    aplicada (el loader la apila), así que acá solo aporta QUÉ hojas están pisadas
    para marcarlas con el origen ``runtime``. Se lee en el mismo instante que el
    disco. ``None`` → sin overrides (tests, arranques sueltos).

    La operación ``set`` (privilegiada) existe SOLO con ``reloader``: sin quien reconstruya
    el daemon un cambio aceptado quedaría guardado sin que nada lo aplique (``inaki chat``,
    sub-agentes), y la tool se construye de solo lectura. Con ``reloader`` el resto de las
    dependencias de escritura son obligatorias: degradar a solo lectura en silencio
    escondería un wiring incompleto.

    ``set`` valida con ``validate``: el carril del arranque entero (``load_global_config`` +
    el ``AgentRegistry`` de TODOS los agentes —un override global que rompa a otro agente se
    rechaza— con la capa candidata aplicada) y después ``verify_construction``. Esa segunda
    etapa la arma el composition root con las factories de LLM y embedding (``config`` no
    puede importarlas) y la recibe inyectada. Un fallo de la etapa 2 sale como
    ``ConstructionRejectedError`` para que el rechazo diga que fue el adapter y no el
    schema. Lo que ni el loader ni la verificación ven (transcripción, fuentes de knowledge,
    arranque de un canal) falla recién al reconstruir el daemon: ese fallo sale con exit 1 y
    pierde los overrides.

    ``config_dir``/``agents_dir`` salen del home de la instancia salvo que se pasen.
    """
    in_memory = deep_merge(global_cfg.model_dump(), agent_cfg.model_dump())
    reading = RuntimeConfigUseCase(
        in_memory_config=in_memory,
        sources=_config_origins(agent_cfg.id),
        secret_paths=secret_paths(),
        paths_runtime=overrides.paths_runtime(agent_cfg.id) if overrides else frozenset(),
    )
    if reloader is None:
        return ConfigTool(reading)

    missing = [
        name
        for name, value in (
            ("overrides", overrides),
            ("verify_construction", verify_construction),
            ("get_channel_context", get_channel_context),
            ("has_outbound", has_outbound),
        )
        if value is None
    ]
    if missing:
        raise ValueError(
            f"La operación 'set' de la tool config (agente '{agent_cfg.id}') recibió un "
            f"reloader pero le faltan: {', '.join(missing)}."
        )
    assert overrides is not None and verify_construction is not None
    assert get_channel_context is not None and has_outbound is not None
    return ConfigTool(
        reading,
        write=ConfigWrite(
            uc=_manage_overrides(
                agent_cfg.id,
                overrides,
                reloader,
                verify_construction,
                config_dir=config_dir,
                agents_dir=agents_dir,
            ),
            get_channel_context=get_channel_context,
            has_outbound=has_outbound,
        ),
    )


def _manage_overrides(
    agent_id: str,
    overrides: RuntimeOverrides,
    reloader: IReloadRequester,
    verify_construction: Callable[[GlobalConfig, list[AgentConfig]], None],
    *,
    config_dir: Path | None,
    agents_dir: Path | None,
) -> ManageOverridesUseCase:
    home = get_inaki_home()
    config_dir = config_dir or home / "config"
    agents_dir = agents_dir or home / "agents"

    def validate(candidate: RuntimeOverrides) -> dict[str, Any]:
        already = set(_load(config_dir, agents_dir, RuntimeOverrides())[2])
        global_cfg, registry, issues = _load(config_dir, agents_dir, candidate)
        # Un cambio nuevo no se acepta a medias: lo que el arranque ignoraría POR él, se rechaza.
        fresh = [str(issue) for issue in issues if issue not in already]
        if fresh:
            raise ConfigError("; ".join(fresh))
        try:
            verify_construction(global_cfg, registry.list_all())
        except ConstructionRejectedError:
            raise
        except operator_errors() as exc:
            raise ConstructionRejectedError(str(exc)) from exc
        agent_cfg = registry.get(agent_id)
        if agent_cfg is None:
            raise ConfigError(f"El agente '{agent_id}' ya no existe en {agents_dir}.")
        return deep_merge(global_cfg.model_dump(), agent_cfg.model_dump())

    return ManageOverridesUseCase(
        agent_id=agent_id,
        overrides=overrides,
        reloader=reloader,
        validate=validate,
        fixed_paths=paths_fixed_at_runtime(),
    )


def _config_origins(agent_id: str) -> dict[str, str]:
    """Mapa ``path -> capa`` leyendo los YAML. ``{}`` si no se pueden leer.

    Degradar acá es legítimo y no toca ningún valor: lo que se pierde es la
    anotación de procedencia, y el snapshot la reporta como ``desconocido`` en
    vez de inventar ``default``. Se degrada por una dependencia EXTERNA (el
    filesystem), nunca por la config en sí.
    """
    home = get_inaki_home()
    try:
        view = ShowEffectiveConfigUseCase(
            repo=RepairedLayers(
                YamlRepository(config_dir=home / "config", agents_dir=home / "agents")
            ),
            defaults=schema_defaults(),
            secret_paths=secret_paths(),
        ).execute(agent_id)
    except Exception:
        logger.warning(
            "Agente '%s': no se pudieron leer las capas de config desde %s. "
            "La tool `config` sigue sirviendo los valores en memoria, pero sin "
            "decir de qué capa sale cada uno.",
            agent_id,
            home,
            exc_info=True,
        )
        return {}
    return {field.path: field.source for field in view.fields}
