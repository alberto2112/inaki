"""``ITool.interruptible``: la tool declara si un /stop puede cortarla a mitad."""

from __future__ import annotations

from unittest.mock import AsyncMock

from inaki.agents.delegation.delegate_tool import DelegateTool
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.tools.registry import ToolRegistry


class _Plain(ITool):
    name = "plain"
    description = "x"
    parameters_schema = {"type": "object", "properties": {}}

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(tool_name=self.name, output="", success=True)


class _Long(_Plain):
    name = "long"
    interruptible = True


def test_registry_reports_what_the_tool_declares():
    registry = ToolRegistry(embedder=AsyncMock())
    registry.register(_Plain())
    registry.register(_Long())
    assert registry.interruptible("plain", {}) is False
    assert registry.interruptible("long", {}) is True
    assert registry.interruptible("no_existe", {}) is False


def test_delegate_is_interruptible_only_while_it_waits():
    """En background solo encola: cortarla a mitad dejaría la delegación a medio registrar."""
    tool = DelegateTool.__new__(DelegateTool)
    assert tool.can_interrupt({"agent_id": "x", "task": "t", "wait": True}) is True
    assert tool.can_interrupt({"agent_id": "x", "task": "t"}) is False
    assert tool.can_interrupt({"agent_id": "x", "task": "t", "wait": False}) is False
