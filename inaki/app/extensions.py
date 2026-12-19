"""Registro de extensiones: lo que declara cada ``manifest.py`` va a tres registros.

Es del composition root porque una extensión aporta a TRES módulos a la vez
(tools, skills, knowledge) y ninguno de los tres debe conocer a los otros. El
descubrimiento (recorrer ``app.ext_dirs``, importar manifests) es de
``inaki.extensions``; acá solo se instancia y se registra.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from inaki.config import AgentConfig, GlobalConfig
from inaki.extensions import discover_extensions
from inaki.extensions.loader import extensions_in
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.knowledge_port import IKnowledgeSource
from inaki.kernel.ports.tool_config_port import IToolConfigStore
from inaki.skills.yaml_skill_repo import YamlSkillRepository
from inaki.shared.errors import ConfigError
from inaki.tools.registry import ToolRegistry, instantiate_tool

logger = logging.getLogger(__name__)


def register_extensions(
    ext_dirs: Sequence[str],
    *,
    tools: ToolRegistry,
    skills: YamlSkillRepository,
    knowledge_sources: list[IKnowledgeSource],
    config_store: IToolConfigStore,
    agent_cfg: AgentConfig,
    global_cfg: GlobalConfig,
    embedder: IEmbeddingProvider,
    owners: dict[str, str] | None = None,
) -> None:
    """Tools (con el Tool Config Protocol), skills y fuentes de knowledge de nivel (3).

    ``knowledge_sources`` es la lista VIVA que ya tiene el orquestador: las
    fuentes de extensiones entran detrás de (1) memoria y (2) config sin
    reconstruirlo. Una tool que colisiona con una ya registrada se saltea con
    ``WARNING``: los builtins ganan. Lo mismo una que el registry rechaza por una
    declaración de privilegio incoherente (``unlocked_operations``).

    Corre una vez por agente (principales y sub-agentes): el detalle por tool, skill y
    fuente va a DEBUG y cada agente deja UNA línea INFO con el resumen.

    ``owners`` recibe ``tool -> extensión`` de cada tool que SÍ quedó registrada (no las
    salteadas por colisión ni las rechazadas): el catálogo del backup lo usa para
    sugerir la extensión de una tool que un agente usa.
    """
    found = False
    n_tools = n_skills = n_sources = 0
    for ext in discover_extensions(ext_dirs):
        found = True
        for tool_cls in ext.tools:
            try:
                tool = instantiate_tool(tool_cls, config_store=config_store)
            except Exception as exc:
                logger.warning(
                    "Extensión '%s': falló al instanciar %r (%s) — skipping tool",
                    ext.name,
                    tool_cls,
                    exc,
                )
                continue
            if tool.name in tools:
                logger.warning(
                    "Extensión '%s': tool '%s' ya registrada — skipping (colisión)",
                    ext.name,
                    tool.name,
                )
                continue
            try:
                tools.register(tool)
            except ValueError as exc:
                # Declaración de privilegio incoherente (`unlocked_operations`): saltearla
                # falla cerrado — una tool que no existe no se ejecuta — y el daemon arranca.
                logger.warning(
                    "Extensión '%s': tool '%s' rechazada al registrar (%s) — skipping tool",
                    ext.name,
                    tool.name,
                    exc,
                )
                continue
            n_tools += 1
            if owners is not None:
                owners[tool.name] = ext.name
            logger.debug("Extensión '%s': tool '%s' registrada", ext.name, tool.name)
        for skill_path in ext.skills:
            skills.add_file(skill_path)
            n_skills += 1
            logger.debug("Extensión '%s': skill '%s' añadida", ext.name, skill_path.name)
        for factory in ext.knowledge_sources:
            try:
                source = factory(agent_cfg, global_cfg, embedder)
            except Exception as exc:
                logger.warning(
                    "Extensión '%s': factory de knowledge source falló (%s) — skipping",
                    ext.name,
                    exc,
                )
                continue
            knowledge_sources.append(source)
            n_sources += 1
            logger.debug(
                "Extensión '%s': knowledge source '%s' registrada", ext.name, source.source_id
            )
    if found:
        logger.info(
            "Agente '%s': extensiones → %d tools, %d skills, %d knowledge sources",
            agent_cfg.id,
            n_tools,
            n_skills,
            n_sources,
        )


def verify_private_exts(
    shared_ext_dirs: Iterable[str], privates: Mapping[str, Path]
) -> dict[str, Path]:
    """Valida los ``ext/`` privados (agente → carpeta) y los devuelve tal cual.

    Cada extensión se importa como ``ext.<nombre>`` sea cual sea su carpeta, así
    que dos con el mismo nombre (una privada y una compartida, o las de dos
    agentes) se pisarían en ``sys.modules``: un agente correría el código del
    otro sin aviso. Un choque en el que interviene una privada aborta con
    ``ConfigError`` nombrando las dos carpetas.
    """
    seen: dict[str, Path] = {}
    for ext_dir in shared_ext_dirs:
        for name, directory in extensions_in(Path(ext_dir).expanduser().resolve()).items():
            seen.setdefault(name, directory)
    conflicts: list[str] = []
    for private in privates.values():
        for name, directory in extensions_in(private).items():
            if name in seen:
                conflicts.append(f"  '{name}': {seen[name]} y {directory}")
            else:
                seen[name] = directory
    if conflicts:
        raise ConfigError(
            "Extensiones con el mismo nombre (se importan todas como `ext.<nombre>` y una "
            "pisaría a la otra):\n" + "\n".join(conflicts) + "\nRenombrá una de cada par."
        )
    return dict(privates)
