"""The executor enforces operator privilege: every caller states whether it is operator.

The tool loop, the slash commands and the admin invoke all go through
``ToolRegistry.execute``; the check lives there so no caller can forget it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.tools.registry import ToolRegistry

_SCHEMA = {
    "type": "object",
    "properties": {"operation": {"type": "string", "enum": ["get", "set"]}},
}


class _Mixed(ITool):
    name = "mixta"
    description = "tool de prueba"
    parameters_schema = _SCHEMA
    requires_operator = True
    unlocked_operations = frozenset({"get"})
    operation_param = "operation"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def execute(self, **kwargs) -> ToolResult:
        self.calls.append(kwargs)
        return ToolResult(tool_name=self.name, output="ok", success=True)


def _registry() -> tuple[ToolRegistry, _Mixed]:
    tool = _Mixed()
    registry = ToolRegistry(AsyncMock())
    registry.register(tool)
    return registry, tool


async def test_privileged_call_from_non_operator_is_rejected_and_tool_does_not_run():
    registry, tool = _registry()

    result = await registry.execute("mixta", {"operation": "set"}, operator=False)

    assert result.success is False
    assert result.retryable is False
    assert result.output.startswith("PRIVILEGIO — la operación 'set' de la tool 'mixta'")
    assert result.error == result.output
    assert tool.calls == []


async def test_missing_operation_fails_closed_for_non_operator():
    registry, tool = _registry()

    result = await registry.execute("mixta", {}, operator=False)

    assert result.success is False
    assert result.output.startswith("PRIVILEGIO — la tool 'mixta'")
    assert tool.calls == []


async def test_unlocked_operation_runs_for_non_operator():
    registry, tool = _registry()

    result = await registry.execute("mixta", {"operation": "get"}, operator=False)

    assert result.success is True
    assert tool.calls == [{"operation": "get"}]


async def test_privileged_call_from_operator_runs():
    registry, tool = _registry()

    result = await registry.execute("mixta", {"operation": "set"}, operator=True)

    assert result.success is True
    assert tool.calls == [{"operation": "set"}]


async def test_unknown_tool_still_answers_not_found():
    registry, _ = _registry()

    result = await registry.execute("fantasma", {"x": 1}, operator=False)

    assert result.success is False
    assert result.error == "Tool no registrada: fantasma"


async def test_args_are_not_mixed_with_the_flag():
    # A tool argument literally named "operator" reaches the tool untouched.
    registry, tool = _registry()

    await registry.execute("mixta", {"operation": "get", "operator": "x"}, operator=False)

    assert tool.calls == [{"operation": "get", "operator": "x"}]
