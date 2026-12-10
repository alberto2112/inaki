"""Ni el texto del usuario ni el del modelo llegan a un log INFO (L12 de gateway-channel).

Los logs de INFO dicen qué pasó (proveedor, tool, éxito, tamaños); el contenido (args y
salida de tools, respuesta del modelo) solo sale a DEBUG.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel._tool_loop import run_tool_loop
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ToolResult
from inaki.llm.base import ResolvedLLMConfig
from inaki.llm.groq import GroqProvider
from inaki.shared.message import Message, Role

MARCA = "MARCA-SECRETA-9137"


def _provider() -> GroqProvider:
    return GroqProvider(
        ResolvedLLMConfig(provider="groq", model="m", temperature=0.1, max_tokens=64, api_key="k")
    )


async def _respuesta_del_provider(monkeypatch: pytest.MonkeyPatch, **mensaje: object) -> None:
    provider = _provider()

    async def _request(_payload: dict) -> dict:
        return {"choices": [{"message": mensaje}]}

    monkeypatch.setattr(provider, "_request", _request)
    await provider.complete([Message(role=Role.USER, content="hola")], "sys")


def _textos(caplog: pytest.LogCaptureFixture, nivel_min: int) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.levelno >= nivel_min)


async def test_el_provider_no_loguea_el_texto_del_modelo_a_info(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    await _respuesta_del_provider(monkeypatch, content=f"respuesta {MARCA}")
    assert MARCA not in _textos(caplog, logging.INFO)
    assert "Groq" in _textos(caplog, logging.INFO)


async def test_el_provider_no_loguea_los_argumentos_de_tool_a_info(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    llamada = {"function": {"name": "buscar", "arguments": json.dumps({"q": MARCA})}}
    await _respuesta_del_provider(monkeypatch, content="", tool_calls=[llamada])
    info = _textos(caplog, logging.INFO)
    assert MARCA not in info
    assert "buscar" in info  # el nombre de la tool sí


async def test_el_provider_loguea_el_contenido_a_debug(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await _respuesta_del_provider(monkeypatch, content=f"respuesta {MARCA}")
    assert MARCA in _textos(caplog, logging.DEBUG)


def _tools() -> MagicMock:
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)
    tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="buscar", output=f"salida {MARCA}", success=True)
    )
    return tools


async def _turno_con_tool() -> None:
    llm = AsyncMock()
    llm.thinking_active = False
    llm.complete.side_effect = [
        LLMResponse(
            text_blocks=[],
            tool_calls=[{"function": {"name": "buscar", "arguments": json.dumps({"q": MARCA})}}],
            raw="",
        ),
        LLMResponse.of_text("listo"),
    ]
    await run_tool_loop(
        llm=llm,
        tools=_tools(),
        messages=[Message(role=Role.USER, content=f"pregunta {MARCA}")],
        system_prompt="sys",
        tool_schemas=[{"name": "buscar"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="dev",
    )


async def test_el_tool_loop_no_loguea_args_ni_salida_a_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    await _turno_con_tool()
    info = _textos(caplog, logging.INFO)
    assert MARCA not in info
    assert "buscar" in info and "success=True" in info


async def test_el_tool_loop_loguea_args_y_salida_a_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await _turno_con_tool()
    assert MARCA in _textos(caplog, logging.DEBUG)


async def test_el_fallo_del_reroute_loguea_solo_la_clase_a_warning_y_el_texto_a_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from inaki.kernel._tool_loop import _reroute_visible_tools

    async def falla(_texto: str) -> list[dict]:
        raise RuntimeError(f"el embedder echó {MARCA}")

    caplog.set_level(logging.DEBUG)
    await _reroute_visible_tools(
        reroute_tools=falla,
        drained=[Message(role=Role.USER, content="hola")],
        tool_schemas=[],
        visible_names=set(),
        budget=2,
        agent_id="dev",
    )
    assert MARCA not in _textos(caplog, logging.INFO)
    assert "RuntimeError" in _textos(caplog, logging.WARNING)
    assert MARCA in _textos(caplog, logging.DEBUG)
