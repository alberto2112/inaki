"""Wiring del módulo tools: el store del Tool Config Protocol, el workspace y los builtins.

Único fichero del módulo con permiso para importar ``inaki.config``. Las tools
de un módulo de feature las arma el wiring de ESE módulo (memoria, knowledge,
perception, canales); acá solo las que no pertenecen a ninguno.
"""

from __future__ import annotations

import logging
from pathlib import Path

from inaki.config import AgentConfig
from inaki.kernel.domain.background_task import ChildReach
from inaki.kernel.ports.tool_port import ITool
from inaki.shared.path_resolution import PathResolver
from inaki.tools.builtin.edit_file import EditFileTool
from inaki.tools.builtin.patch_file import PatchFileTool
from inaki.tools.builtin.read_file import ReadFileTool
from inaki.tools.builtin.write_file import WriteFileTool
from inaki.tools.child_files import child_path_resolver
from inaki.tools.config_store import YamlToolConfigStore

logger = logging.getLogger(__name__)


def build_tool_config_store(config_dir: Path) -> YamlToolConfigStore:
    """El store compartido por namespace (``config/tool_config.yaml``) y su clave Fernet."""
    return YamlToolConfigStore(
        store_path=config_dir / "tool_config.yaml",
        key_path=config_dir.parent / "secret.key",
    )


def resolve_workspace(cfg: AgentConfig) -> Path:
    """Resuelve y crea el workspace del agente. Un workspace que no se puede crear
    aborta la construcción del agente: sin él no hay file tools que valgan."""
    workspace = Path(cfg.workspace.path).expanduser().resolve()
    try:
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error(
            "No se pudo crear el workspace '%s' para el agente '%s': %s", workspace, cfg.id, exc
        )
        raise
    logger.info(
        "Agente '%s': workspace='%s' containment='%s'", cfg.id, workspace, cfg.workspace.containment
    )
    return workspace


def build_builtin_tools(cfg: AgentConfig, *, workspace: Path) -> list[ITool]:
    """Las cuatro file tools sobre el workspace."""
    return _file_tools(cfg, workspace=workspace)


def build_child_file_tools(cfg: AgentConfig, reach: ChildReach) -> list[ITool]:
    """Las mismas cuatro para el hijo de UNA delegación de ``cfg``, con el alcance ``reach``."""
    workspace = Path(cfg.workspace.path).expanduser().resolve()
    resolver = child_path_resolver(
        reach, parent_workspace=workspace, containment=cfg.workspace.containment
    )
    return _file_tools(cfg, workspace=workspace, resolver=resolver)


def _file_tools(
    cfg: AgentConfig, *, workspace: Path, resolver: PathResolver | None = None
) -> list[ITool]:
    return [
        tool(workspace=workspace, containment=cfg.workspace.containment, resolver=resolver)
        for tool in (ReadFileTool, WriteFileTool, PatchFileTool, EditFileTool)
    ]
