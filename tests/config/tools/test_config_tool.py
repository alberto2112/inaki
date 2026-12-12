"""Tests de ``ConfigTool`` — el acceso del agente a su propia config.

La tool es una capa de formato sobre ``RuntimeConfigUseCase``, así que acá se
prueba lo que es responsabilidad SUYA: que un fallo no se disfrace de éxito,
que un path que no existe devuelva por dónde seguir en vez de un "no" pelado, y
que un secreto venga con la instrucción explícita de no inventar su valor.
"""

from __future__ import annotations

import pytest

from inaki.config.tools.config_tool import _MAX_FIELDS, ConfigTool
from inaki.config.use_cases.runtime_config import RuntimeConfigUseCase

_SECRETS = frozenset({"providers.*.api_key"})


def _tool(memory: dict, sources: dict[str, str] | None = None) -> ConfigTool:
    return ConfigTool(
        runtime_config=RuntimeConfigUseCase(
            in_memory_config=memory,
            sources=sources,
            secret_paths=_SECRETS,
        )
    )


@pytest.fixture
def tool() -> ConfigTool:
    return _tool(
        {
            "llm": {"model": "gpt-4o", "temperature": 0.3},
            "providers": {"openai": {"api_key": "sk-secreto"}},
        },
        {"llm.model": "agent", "llm.temperature": "global"},
    )


async def test_get_returns_value_and_origin_layer(tool: ConfigTool) -> None:
    res = await tool.execute(operation="get", path="llm.model")

    assert res.success
    assert "llm.model" in res.output
    assert "gpt-4o" in res.output
    assert "agent" in res.output


async def test_get_of_secret_does_not_expose_value_and_says_so(tool: ConfigTool) -> None:
    res = await tool.execute(operation="get", path="providers.openai.api_key")

    assert res.success
    assert "sk-secreto" not in res.output
    assert "credential" in res.output.lower()


async def test_get_of_nonexistent_path_fails_and_names_neighbors(tool: ConfigTool) -> None:
    """Un "no existe" pelado empuja al modelo a inventar el valor que no encontró."""
    res = await tool.execute(operation="get", path="llm.modelo")

    assert not res.success
    assert "llm.model" in res.output


async def test_get_of_unknown_section_refers_to_list(tool: ConfigTool) -> None:
    res = await tool.execute(operation="get", path="inventado.total")

    assert not res.success
    assert "list" in res.output


async def test_get_without_path_fails(tool: ConfigTool) -> None:
    res = await tool.execute(operation="get")

    assert not res.success
    assert "path" in res.output


async def test_config_failure_is_never_retryable(tool: ConfigTool) -> None:
    """El snapshot está en memoria: reintentar devuelve exactamente lo mismo."""
    res = await tool.execute(operation="get", path="no.existe")

    assert not res.success
    assert res.retryable is False


async def test_list_with_prefix_limits_to_subtree(tool: ConfigTool) -> None:
    res = await tool.execute(operation="list", prefix="llm")

    assert res.success
    assert "llm.model" in res.output
    assert "providers" not in res.output


async def test_list_without_prefix_returns_all(tool: ConfigTool) -> None:
    res = await tool.execute(operation="list")

    assert res.success
    assert "llm.model" in res.output
    assert "providers.openai.api_key" in res.output


async def test_list_never_leaks_a_secret(tool: ConfigTool) -> None:
    res = await tool.execute(operation="list")

    assert "sk-secreto" not in res.output


async def test_list_of_nonexistent_prefix_fails(tool: ConfigTool) -> None:
    res = await tool.execute(operation="list", prefix="inventado")

    assert not res.success


async def test_unknown_operation_fails_naming_the_valid_ones(tool: ConfigTool) -> None:
    res = await tool.execute(operation="set", path="llm.model")

    assert not res.success
    assert "get" in res.output and "list" in res.output


async def test_without_operation_fails(tool: ConfigTool) -> None:
    res = await tool.execute()

    assert not res.success


async def test_list_cuts_at_ceiling_and_says_how_to_narrow() -> None:
    """Volcar la config entera se come el presupuesto de tokens del turno."""
    memory = {"bloque": {f"campo_{i:03d}": i for i in range(_MAX_FIELDS + 10)}}
    res = await _tool(memory).execute(operation="list")

    assert res.success
    assert "10 more" in res.output
    assert "prefix" in res.output


async def test_tool_offers_no_write_operation(tool: ConfigTool) -> None:
    """Cambiar config en caliente no existe: los valores se ligan al construir.

    Si alguien agrega un ``set`` acá sin resolver antes el rebind del runtime,
    la tool y el proceso empiezan a discrepar en silencio.
    """
    assert tool.parameters_schema["properties"]["operation"]["enum"] == ["get", "list"]


# ---------------------------------------------------------------------------
# Origen ``runtime`` (config-set-efimero)
# ---------------------------------------------------------------------------


def _tool_with_runtime() -> ConfigTool:
    return ConfigTool(
        runtime_config=RuntimeConfigUseCase(
            in_memory_config={"llm": {"model": "gpt-5-mini", "temperature": 0.3}},
            sources={"llm.model": "agent", "llm.temperature": "global"},
            secret_paths=_SECRETS,
            paths_runtime=frozenset({"llm.model"}),
        )
    )


async def test_get_of_runtime_value_marks_it_and_explains_how_it_is_lost() -> None:
    res = await _tool_with_runtime().execute(operation="get", path="llm.model")

    assert res.success
    assert "gpt-5-mini" in res.output
    assert "[runtime]" in res.output
    assert "operation 'set'" in res.output
    assert "config_set" not in res.output
    assert "reload" in res.output.lower()


async def test_get_of_disk_value_does_not_add_runtime_line() -> None:
    res = await _tool_with_runtime().execute(operation="get", path="llm.temperature")

    assert res.success
    assert "[global]" in res.output
    assert "changed at runtime" not in res.output


async def test_list_marks_runtime_origin_only_where_appropriate() -> None:
    res = await _tool_with_runtime().execute(operation="list", prefix="llm")

    lines = {line.split(" = ")[0]: line for line in res.output.splitlines() if " = " in line}
    assert lines["llm.model"].endswith("[runtime]")
    assert lines["llm.temperature"].endswith("[global]")


def test_description_of_tool_without_write_is_read_only() -> None:
    desc = _tool_with_runtime().description

    assert "read-only" in desc
    assert "[runtime]" in desc
    assert "config_set" not in desc
    # La frase vieja negaba el cambio en caliente: ya no es cierta.
    assert "cannot be changed from here" not in desc
