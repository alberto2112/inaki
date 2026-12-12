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

MARKER = "MARCA-SECRETA-9137"


def _provider() -> GroqProvider:
    return GroqProvider(
        ResolvedLLMConfig(provider="groq", model="m", temperature=0.1, max_tokens=64, api_key="k")
    )


async def _provider_response(monkeypatch: pytest.MonkeyPatch, **message: object) -> None:
    provider = _provider()

    async def _request(_payload: dict) -> dict:
        return {"choices": [{"message": message}]}

    monkeypatch.setattr(provider, "_request", _request)
    await provider.complete([Message(role=Role.USER, content="hola")], "sys")


def _texts(caplog: pytest.LogCaptureFixture, min_level: int) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.levelno >= min_level)


async def test_provider_does_not_log_model_text_at_info(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    await _provider_response(monkeypatch, content=f"respuesta {MARKER}")
    assert MARKER not in _texts(caplog, logging.INFO)
    assert "Groq" in _texts(caplog, logging.INFO)


async def test_provider_does_not_log_tool_arguments_at_info(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    call = {"function": {"name": "buscar", "arguments": json.dumps({"q": MARKER})}}
    await _provider_response(monkeypatch, content="", tool_calls=[call])
    info = _texts(caplog, logging.INFO)
    assert MARKER not in info
    assert "buscar" in info  # el nombre de la tool sí


async def test_provider_logs_content_at_debug(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await _provider_response(monkeypatch, content=f"respuesta {MARKER}")
    assert MARKER in _texts(caplog, logging.DEBUG)


def _tools() -> MagicMock:
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)
    tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="buscar", output=f"salida {MARKER}", success=True)
    )
    return tools


async def _turn_with_tool() -> None:
    llm = AsyncMock()
    llm.thinking_active = False
    llm.complete.side_effect = [
        LLMResponse(
            text_blocks=[],
            tool_calls=[{"function": {"name": "buscar", "arguments": json.dumps({"q": MARKER})}}],
            raw="",
        ),
        LLMResponse.of_text("listo"),
    ]
    await run_tool_loop(
        llm=llm,
        tools=_tools(),
        messages=[Message(role=Role.USER, content=f"pregunta {MARKER}")],
        system_prompt="sys",
        tool_schemas=[{"name": "buscar"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="dev",
    )


async def test_tool_loop_does_not_log_args_or_output_at_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    await _turn_with_tool()
    info = _texts(caplog, logging.INFO)
    assert MARKER not in info
    assert "buscar" in info and "success=True" in info


async def test_tool_loop_logs_args_and_output_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await _turn_with_tool()
    assert MARKER in _texts(caplog, logging.DEBUG)


async def test_reroute_failure_logs_only_class_at_warning_and_text_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from inaki.kernel._tool_loop import _reroute_visible_tools

    async def failure(_text: str) -> list[dict]:
        raise RuntimeError(f"el embedder echó {MARKER}")

    caplog.set_level(logging.DEBUG)
    await _reroute_visible_tools(
        reroute_tools=failure,
        drained=[Message(role=Role.USER, content="hola")],
        tool_schemas=[],
        visible_names=set(),
        budget=2,
        agent_id="dev",
    )
    assert MARKER not in _texts(caplog, logging.INFO)
    assert "RuntimeError" in _texts(caplog, logging.WARNING)
    assert MARKER in _texts(caplog, logging.DEBUG)
