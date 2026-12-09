"""El ``ext/`` privado de un agente principal: sus tools son solo de ese agente (S4)."""

from __future__ import annotations

import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from inaki.app.assembly import ensamblar
from inaki.config import AppConfig
from inaki.shared.errors import ConfigError
from tests.app.conftest import RegistryFalso, agent_cfg, global_cfg

_MANIFEST = """\
from inaki.kernel.ports.tool_port import ITool, ToolResult


class Privada(ITool):
    name = "{tool}"
    description = "tool de prueba"
    parameters_schema = {{"type": "object", "properties": {{}}}}

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(tool_name=self.name, output="ok", success=True)


TOOLS = [Privada]
"""


def _extension(ext_dir: Path, nombre: str, tool: str) -> None:
    (ext_dir / nombre).mkdir(parents=True)
    (ext_dir / nombre / "manifest.py").write_text(
        textwrap.dedent(_MANIFEST.format(tool=tool)), encoding="utf-8"
    )


@pytest.fixture(autouse=True)
def _limpiar_modulos_de_manifests() -> Iterator[None]:
    yield
    for k in [k for k in sys.modules if k.startswith("_inaki_ext_")]:
        del sys.modules[k]


def test_la_tool_del_ext_privado_es_solo_de_su_agente(
    home: Path, bordes_falsos: AsyncMock, tmp_path: Path
) -> None:
    privado = tmp_path / "agents" / "main" / "dev" / "ext"
    _extension(privado, "mia", "tool_privada")
    registry = RegistryFalso([agent_cfg("dev"), agent_cfg("otro")], ext_privados={"dev": privado})

    harness = ensamblar(global_cfg(), registry, config_dir=home / "config")  # type: ignore[arg-type]

    assert "tool_privada" in harness.agents["dev"].tools._tools
    assert "tool_privada" not in harness.agents["otro"].tools._tools


def test_una_extension_privada_con_el_nombre_de_una_compartida_es_error(
    home: Path, bordes_falsos: AsyncMock, tmp_path: Path
) -> None:
    """Las dos se importan como ``ext.<nombre>``: una reemplazaría a la otra en silencio."""
    compartido = tmp_path / "compartido" / "ext"
    _extension(compartido, "dup", "tool_compartida")
    privado = tmp_path / "agents" / "main" / "dev" / "ext"
    _extension(privado, "dup", "tool_privada")
    registry = RegistryFalso([agent_cfg("dev")], ext_privados={"dev": privado})
    cfg = global_cfg().model_copy(update={"app": AppConfig(ext_dirs=[str(compartido)])})

    with pytest.raises(ConfigError) as exc:
        ensamblar(cfg, registry, config_dir=home / "config")  # type: ignore[arg-type]

    assert str(compartido / "dup") in str(exc.value)
    assert str(privado / "dup") in str(exc.value)


def test_dos_agentes_con_la_misma_extension_privada_es_error(
    home: Path, bordes_falsos: AsyncMock, tmp_path: Path
) -> None:
    a = tmp_path / "agents" / "main" / "a" / "ext"
    b = tmp_path / "agents" / "main" / "b" / "ext"
    _extension(a, "dup", "tool_a")
    _extension(b, "dup", "tool_b")
    registry = RegistryFalso([agent_cfg("a"), agent_cfg("b")], ext_privados={"a": a, "b": b})

    with pytest.raises(ConfigError, match="dup"):
        ensamblar(global_cfg(), registry, config_dir=home / "config")  # type: ignore[arg-type]
