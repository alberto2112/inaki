"""El ``ext/`` privado de un agente principal: sus tools son solo de ese agente (S4)."""

from __future__ import annotations

import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from inaki.app.assembly import assemble
from inaki.config import AppConfig
from inaki.shared.errors import ConfigError
from tests.app.conftest import FakeRegistry, agent_cfg, global_cfg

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


def _extension(ext_dir: Path, name: str, tool: str) -> None:
    (ext_dir / name).mkdir(parents=True)
    (ext_dir / name / "manifest.py").write_text(
        textwrap.dedent(_MANIFEST.format(tool=tool)), encoding="utf-8"
    )


@pytest.fixture(autouse=True)
def _clean_manifest_modules() -> Iterator[None]:
    yield
    for k in [k for k in sys.modules if k.startswith("_inaki_ext_")]:
        del sys.modules[k]


def test_private_ext_tool_belongs_only_to_its_agent(
    home: Path, fake_edges: AsyncMock, tmp_path: Path
) -> None:
    private = tmp_path / "agents" / "main" / "dev" / "ext"
    _extension(private, "mia", "tool_privada")
    registry = FakeRegistry([agent_cfg("dev"), agent_cfg("otro")], private_exts={"dev": private})

    harness = assemble(global_cfg(), registry, config_dir=home / "config")  # type: ignore[arg-type]

    assert "tool_privada" in harness.agents["dev"].tools._tools
    assert "tool_privada" not in harness.agents["otro"].tools._tools


def test_private_extension_with_name_of_shared_one_is_error(
    home: Path, fake_edges: AsyncMock, tmp_path: Path
) -> None:
    """Las dos se importan como ``ext.<nombre>``: una reemplazaría a la otra en silencio."""
    shared = tmp_path / "compartido" / "ext"
    _extension(shared, "dup", "tool_compartida")
    private = tmp_path / "agents" / "main" / "dev" / "ext"
    _extension(private, "dup", "tool_privada")
    registry = FakeRegistry([agent_cfg("dev")], private_exts={"dev": private})
    cfg = global_cfg().model_copy(update={"app": AppConfig(ext_dirs=[str(shared)])})

    with pytest.raises(ConfigError) as exc:
        assemble(cfg, registry, config_dir=home / "config")  # type: ignore[arg-type]

    assert str(shared / "dup") in str(exc.value)
    assert str(private / "dup") in str(exc.value)


def test_two_agents_with_same_private_extension_is_error(
    home: Path, fake_edges: AsyncMock, tmp_path: Path
) -> None:
    a = tmp_path / "agents" / "main" / "a" / "ext"
    b = tmp_path / "agents" / "main" / "b" / "ext"
    _extension(a, "dup", "tool_a")
    _extension(b, "dup", "tool_b")
    registry = FakeRegistry([agent_cfg("a"), agent_cfg("b")], private_exts={"a": a, "b": b})

    with pytest.raises(ConfigError, match="dup"):
        assemble(global_cfg(), registry, config_dir=home / "config")  # type: ignore[arg-type]
