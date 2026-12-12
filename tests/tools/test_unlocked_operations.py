"""Privilegio POR OPERACIÓN: ``unlocked_operations`` / ``operation_param`` / ``operation_of``.

Una tool ``requires_operator`` con ``unlocked_operations`` vacía queda entera protegida
(el comportamiento histórico). Con operaciones desbloqueadas, solo esas corren sin
operador; el resto sigue protegido. Despacho y autorización salen de la MISMA función
(``operation_of``), y lo ausente falla cerrado. El registry valida la declaración al
REGISTRAR, no al ejecutar.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from inaki.kernel.ports.tool_port import ITool, IToolExecutor, ToolResult
from inaki.tools.registry import ToolRegistry

_SCHEMA = {
    "type": "object",
    "properties": {"operation": {"type": "string", "enum": ["get", "list", "set"]}},
}


def _tool(
    name: str = "mixta",
    *,
    requires_operator: bool = True,
    unlocked: frozenset[str] = frozenset({"get", "list"}),
    param: str | None = "operation",
    schema: dict | None = None,
) -> ITool:
    kind = type(
        "_Tool",
        (ITool,),
        {
            "name": name,
            "description": "tool de prueba",
            "parameters_schema": _SCHEMA if schema is None else schema,
            "requires_operator": requires_operator,
            "unlocked_operations": unlocked,
            "operation_param": param,
            "execute": lambda self, **kw: ToolResult(tool_name=name, output="ok", success=True),
        },
    )
    return kind()


def _registry(*tools: ITool) -> ToolRegistry:
    registry = ToolRegistry(AsyncMock())
    for tool in tools:
        registry.register(tool)
    return registry


# -- defaults de ITool ---------------------------------------------------------------


def test_defaults_itool_no_unlock_nothing():
    assert ITool.unlocked_operations == frozenset()
    assert ITool.operation_param is None


# -- operation_of -------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"operation": "get"}, "get"),
        ({"operation": "  SET "}, "set"),  # normaliza: mismo criterio que el despacho
        ({"operation": ""}, None),  # vacía = ausente
        ({"operation": "   "}, None),
        ({"operation": None}, None),
        ({}, None),
    ],
)
def test_operation_of_normalizes_and_returns_none_if_missing(kwargs, expected):
    assert _tool().operation_of(kwargs) == expected


def test_operation_of_without_operation_param_returns_none_even_if_is_value():
    assert _tool(unlocked=frozenset(), param=None).operation_of({"operation": "get"}) is None


def test_operation_of_respects_param_with_other_name():
    tool = _tool(
        param="action",
        schema={"type": "object", "properties": {"action": {"enum": ["get", "list", "set"]}}},
    )
    assert tool.operation_of({"action": "List"}) == "list"
    assert tool.operation_of({"operation": "list"}) is None


# -- IToolExecutor.requires_operator(tool_name, kwargs) ------------------------------


def test_operation_unlocked_no_requires_operator():
    registry = _registry(_tool())
    assert registry.requires_operator("mixta", {"operation": "get"}) is False
    assert registry.requires_operator("mixta", {"operation": "list"}) is False


def test_operation_no_unlocked_requires_operator():
    assert _registry(_tool()).requires_operator("mixta", {"operation": "set"}) is True


@pytest.mark.parametrize("kwargs", [{}, {"operation": ""}, {"operation": None}, {"otro": "get"}])
def test_operation_missing_fails_closed(kwargs):
    assert _registry(_tool()).requires_operator("mixta", kwargs) is True


def test_normalization_is_dispatch():
    """``GET`` con mayúsculas y espacios es la operación ``get``: la misma que va a despachar."""
    assert _registry(_tool()).requires_operator("mixta", {"operation": " GET "}) is False


def test_tool_privileged_without_unlocked_still_entire_protected():
    registry = _registry(_tool("entera", unlocked=frozenset(), param=None))
    assert registry.requires_operator("entera", {}) is True
    assert registry.requires_operator("entera", {"operation": "get"}) is True


def test_tool_common_and_tool_nonexistent_no_require_operator():
    common = _tool("comun", requires_operator=False, unlocked=frozenset(), param=None)
    registry = _registry(common)
    assert registry.requires_operator("comun", {"operation": "set"}) is False
    assert registry.requires_operator("no_existe", {"operation": "set"}) is False


def test_executor_exposes_operation_of_with_normalization_tool():
    registry = _registry(_tool())
    assert registry.operation_of("mixta", {"operation": " Set"}) == "set"
    assert registry.operation_of("mixta", {}) is None
    assert registry.operation_of("no_existe", {"operation": "set"}) is None


def test_default_operation_of_port_is_none():
    """No es autorización (eso es ``requires_operator``, abstracto): solo redacta el rechazo."""

    class _Minimal(IToolExecutor):
        def register(self, tool): ...
        async def execute(self, tool_name, **kwargs): ...
        def requires_operator(self, tool_name, kwargs): ...
        def get_schemas(self): ...
        async def get_schemas_relevant(self, query_embedding, top_k=5, min_score=0.0): ...
        async def get_schemas_relevant_with_scores(
            self, query_embedding, top_k=5, min_score=0.0
        ): ...

    assert _Minimal().operation_of("x", {"operation": "set"}) is None


# -- validación ruidosa al registrar -------------------------------------------------


def test_unlocked_with_requires_operator_false_is_contradiction():
    tool = _tool("contradictoria", requires_operator=False)
    with pytest.raises(ValueError, match="contradictoria") as exc:
        _registry(tool)
    assert "requires_operator" in str(exc.value)


def test_unlocked_without_operation_param_rejects():
    tool = _tool("sin_param", param=None)
    with pytest.raises(ValueError, match="sin_param") as exc:
        _registry(tool)
    assert "operation_param" in str(exc.value)


def test_unlocked_outside_enum_rejects_and_names_operation():
    tool = _tool("typo", unlocked=frozenset({"get", "lisst"}))
    with pytest.raises(ValueError, match="typo") as exc:
        _registry(tool)
    assert "lisst" in str(exc.value)


def test_unlocked_with_param_no_schema_rejects():
    tool = _tool("sin_enum", schema={"type": "object", "properties": {}})
    with pytest.raises(ValueError, match="sin_enum"):
        _registry(tool)


def test_unlocked_with_param_without_enum_rejects():
    tool = _tool("param_libre", schema={"type": "object", "properties": {"operation": {}}})
    with pytest.raises(ValueError, match="param_libre"):
        _registry(tool)


def test_rejection_no_leaves_tool_registered():
    registry = ToolRegistry(AsyncMock())
    with pytest.raises(ValueError):
        registry.register(_tool("fallida", requires_operator=False))
    assert "fallida" not in registry


def test_declaration_valid_registers():
    registry = _registry(_tool("valida"))
    assert "valida" in registry


# -- pisar una tool: perder privilegio por operación ----------------------------------


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


def test_override_with_unlocks_more_operations_logs_warning(caplog):
    registry = _registry(_tool("t", unlocked=frozenset({"get"})))

    with caplog.at_level(logging.WARNING, logger="inaki.tools.registry"):
        registry.register(_tool("t", unlocked=frozenset({"get", "set"})))

    warnings = _warnings(caplog)
    assert len(warnings) == 1 and "t" in warnings[0] and "set" in warnings[0]
    assert registry.requires_operator("t", {"operation": "set"}) is False


def test_override_entire_protected_with_partial_logs_warning(caplog):
    registry = _registry(_tool("t", unlocked=frozenset(), param=None))

    with caplog.at_level(logging.WARNING, logger="inaki.tools.registry"):
        registry.register(_tool("t", unlocked=frozenset({"list"})))

    warnings = _warnings(caplog)
    assert len(warnings) == 1 and "list" in warnings[0]


def test_override_partial_with_common_still_logging_warning(caplog):
    registry = _registry(_tool("t"))

    with caplog.at_level(logging.WARNING, logger="inaki.tools.registry"):
        registry.register(_tool("t", requires_operator=False, unlocked=frozenset(), param=None))

    assert len(_warnings(caplog)) == 1


@pytest.mark.parametrize(
    "before, after",
    [
        (frozenset({"get", "list"}), frozenset({"get", "list"})),  # igual
        (frozenset({"get", "list"}), frozenset({"get"})),  # más estricta
        (frozenset({"get"}), frozenset()),  # entera protegida: más estricta
    ],
)
def test_override_with_equal_more_protection_no_logs(caplog, before, after):
    registry = _registry(_tool("t", unlocked=before, param="operation" if before else None))

    with caplog.at_level(logging.WARNING, logger="inaki.tools.registry"):
        registry.register(_tool("t", unlocked=after, param="operation" if after else None))

    assert _warnings(caplog) == []
