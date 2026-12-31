"""``ITool.aliases``: nombres que un modelo se inventa y que apuntan a una tool real."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.tools.registry import ToolRegistry


class _Tool(ITool):
    description = "x"
    parameters_schema = {"type": "object", "properties": {}}

    def __init__(self, name: str, *aliases: str) -> None:
        self.name = name
        self.aliases = frozenset(aliases)

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(tool_name=self.name, output="ok", success=True)


def _registry(*tools: ITool) -> ToolRegistry:
    registry = ToolRegistry(AsyncMock())
    for tool in tools:
        registry.register(tool)
    return registry


def test_alias_resolves_to_the_real_name():
    registry = _registry(_Tool("shell_exec", "bash"))
    assert registry.resolve_name("bash") == "shell_exec"
    assert registry.resolve_name("shell_exec") == "shell_exec"
    assert registry.resolve_name("nada") == "nada"


def test_a_real_name_wins_over_an_alias_in_any_order():
    for tools in (
        (_Tool("shell_exec", "bash"), _Tool("bash")),
        (_Tool("bash"), _Tool("shell_exec", "bash")),
    ):
        assert _registry(*tools).resolve_name("bash") == "bash"


def test_repeated_alias_keeps_the_first_and_warns(caplog):
    with caplog.at_level(logging.WARNING):
        registry = _registry(_Tool("uno", "bash"), _Tool("dos", "bash"))
    assert registry.resolve_name("bash") == "uno"
    assert "bash" in caplog.text and "dos" in caplog.text


def test_overwriting_a_tool_drops_its_old_aliases():
    registry = _registry(_Tool("uno", "viejo"), _Tool("uno", "nuevo"))
    assert registry.resolve_name("viejo") == "viejo"
    assert registry.resolve_name("nuevo") == "uno"


async def test_aliases_are_not_shown_nor_executable_by_name():
    """El alias lo resuelve el tool loop; el executor solo conoce nombres reales."""
    registry = _registry(_Tool("shell_exec", "bash"))
    assert "bash" not in str(registry.get_schemas())
    result = await registry.execute("bash", {}, operator=True)
    assert result.success is False
