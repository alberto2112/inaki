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
from inaki.extensions import descubrir_extensiones
from inaki.extensions.loader import extensiones_en
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.knowledge_port import IKnowledgeSource
from inaki.kernel.ports.tool_config_port import IToolConfigStore
from inaki.skills.yaml_skill_repo import YamlSkillRepository
from inaki.shared.errors import ConfigError
from inaki.tools.registry import ToolRegistry, instanciar_tool

logger = logging.getLogger(__name__)


def registrar_extensiones(
    ext_dirs: Sequence[str],
    *,
    tools: ToolRegistry,
    skills: YamlSkillRepository,
    knowledge_sources: list[IKnowledgeSource],
    config_store: IToolConfigStore,
    agent_cfg: AgentConfig,
    global_cfg: GlobalConfig,
    embedder: IEmbeddingProvider,
) -> None:
    """Tools (con el Tool Config Protocol), skills y fuentes de knowledge de nivel (3).

    ``knowledge_sources`` es la lista VIVA que ya tiene el orquestador: las
    fuentes de extensiones entran detrás de (1) memoria y (2) config sin
    reconstruirlo. Una tool que colisiona con una ya registrada se saltea con
    ``WARNING``: los builtins ganan. Lo mismo una que el registry rechaza por una
    declaración de privilegio incoherente (``unlocked_operations``).
    """
    for ext in descubrir_extensiones(ext_dirs):
        for tool_cls in ext.tools:
            try:
                tool = instanciar_tool(tool_cls, config_store=config_store)
            except Exception as exc:
                logger.warning(
                    "Extensión '%s': falló al instanciar %r (%s) — skipping tool",
                    ext.nombre,
                    tool_cls,
                    exc,
                )
                continue
            if tool.name in tools:
                logger.warning(
                    "Extensión '%s': tool '%s' ya registrada — skipping (colisión)",
                    ext.nombre,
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
                    ext.nombre,
                    tool.name,
                    exc,
                )
                continue
            logger.info("Extensión '%s': tool '%s' registrada", ext.nombre, tool.name)
        for skill_path in ext.skills:
            skills.add_file(skill_path)
            logger.info("Extensión '%s': skill '%s' añadida", ext.nombre, skill_path.name)
        for factory in ext.knowledge_sources:
            try:
                fuente = factory(agent_cfg, global_cfg, embedder)
            except Exception as exc:
                logger.warning(
                    "Extensión '%s': factory de knowledge source falló (%s) — skipping",
                    ext.nombre,
                    exc,
                )
                continue
            knowledge_sources.append(fuente)
            logger.info(
                "Extensión '%s': knowledge source '%s' registrada", ext.nombre, fuente.source_id
            )


def verificar_ext_privados(
    ext_dirs_compartidos: Iterable[str], privados: Mapping[str, Path]
) -> dict[str, Path]:
    """Valida los ``ext/`` privados (agente → carpeta) y los devuelve tal cual.

    Cada extensión se importa como ``ext.<nombre>`` sea cual sea su carpeta, así
    que dos con el mismo nombre (una privada y una compartida, o las de dos
    agentes) se pisarían en ``sys.modules``: un agente correría el código del
    otro sin aviso. Un choque en el que interviene una privada aborta con
    ``ConfigError`` nombrando las dos carpetas.
    """
    vistos: dict[str, Path] = {}
    for ext_dir in ext_dirs_compartidos:
        for nombre, carpeta in extensiones_en(Path(ext_dir).expanduser().resolve()).items():
            vistos.setdefault(nombre, carpeta)
    choques: list[str] = []
    for privado in privados.values():
        for nombre, carpeta in extensiones_en(privado).items():
            if nombre in vistos:
                choques.append(f"  '{nombre}': {vistos[nombre]} y {carpeta}")
            else:
                vistos[nombre] = carpeta
    if choques:
        raise ConfigError(
            "Extensiones con el mismo nombre (se importan todas como `ext.<nombre>` y una "
            "pisaría a la otra):\n" + "\n".join(choques) + "\nRenombrá una de cada par."
        )
    return dict(privados)
