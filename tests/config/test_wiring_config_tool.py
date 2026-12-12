"""``build_config_tool`` marca con el origen ``runtime`` lo que pisó ``config_set``.

El VALOR sale de los objetos validados (que ya traen la capa de overrides aplicada por
el loader); el store solo aporta QUÉ hojas están pisadas. El origen de disco se parchea
para no depender del home de la máquina.
"""

from __future__ import annotations

from unittest.mock import patch

from inaki.config.runtime_overrides import OverrideEntry, RuntimeOverrides
from inaki.config.wiring import build_config_tool
from tests.app.conftest import global_cfg


def _build(agent_config, overrides):
    agent_config.llm.model = "gpt-5-mini"  # lo que el loader ya dejó aplicado
    with patch(
        "inaki.config.wiring._config_origins",
        return_value={"llm.model": "agent", "llm.temperature": "global"},
    ):
        return build_config_tool(global_cfg(), agent_config, overrides)


async def test_agent_override_shows_as_runtime(agent_config):
    store = RuntimeOverrides()
    store.add(OverrideEntry.for_target(agent_config.id, "llm.model", "gpt-5-mini"), None)

    tool = _build(agent_config, store)

    model = await tool.execute(operation="get", path="llm.model")
    temperature = await tool.execute(operation="get", path="llm.temperature")
    assert "gpt-5-mini" in model.output and "[runtime]" in model.output
    assert "[global]" in temperature.output


async def test_other_agents_override_does_not_mark_mine(agent_config):
    store = RuntimeOverrides()
    store.add(OverrideEntry.for_target("otro-agente", "llm.model", "x"), None)

    tool = _build(agent_config, store)

    model = await tool.execute(operation="get", path="llm.model")
    assert "[agent]" in model.output
    assert "[runtime]" not in model.output


async def test_without_store_there_is_no_runtime_origin(agent_config):
    tool = _build(agent_config, None)

    model = await tool.execute(operation="get", path="llm.model")
    assert "[agent]" in model.output
