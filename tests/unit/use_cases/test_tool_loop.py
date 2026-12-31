"""Tests unitarios para core/use_cases/_tool_loop.py — run_tool_loop."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ToolResult
from inaki.kernel.ports.channel_port import IIntermediateSink
from inaki.kernel._tool_loop import run_tool_loop
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.message import Message, Role

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _tool_call_response(tool_name: str, arguments: dict | None = None) -> LLMResponse:
    """Construye la respuesta estructurada que el LLM emitiría para llamar una tool."""
    return LLMResponse(
        text_blocks=[],
        tool_calls=[
            {
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps(arguments or {}),
                }
            }
        ],
        raw="",
    )


def _make_llm(*responses: LLMResponse | str, thinking_active: bool = False) -> AsyncMock:
    """LLM mock que devuelve las respuestas en orden.

    Acepta ``LLMResponse`` o ``str`` (los strings se envuelven con
    ``LLMResponse.of_text`` por conveniencia).

    ``thinking_active`` se expone como atributo regular del mock (no
    auto-generado por AsyncMock) para que el tool loop pueda decidir si
    emitir "Thinking..." al sink. Default ``False``.
    """
    llm = AsyncMock()
    normalized: list[LLMResponse] = [
        r if isinstance(r, LLMResponse) else LLMResponse.of_text(r) for r in responses
    ]
    llm.complete.side_effect = normalized
    llm.thinking_active = thinking_active
    return llm


def _make_tools(tool_name: str = "mytool", success: bool = True) -> MagicMock:
    """Tools mock que devuelve siempre un ToolResult exitoso (o fallido)."""
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)  # sin tools privilegiadas
    tools.resolve_name = MagicMock(side_effect=lambda name: name)  # sin alias
    tools.execute = AsyncMock(
        return_value=ToolResult(
            tool_name=tool_name,
            output="resultado de tool",
            success=success,
        )
    )
    return tools


def _base_messages() -> list[Message]:
    return [Message(role=Role.USER, content="Hola")]


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


async def test_happy_path_no_tool_calls_returns_immediately():
    """El LLM responde sin tool calls → el loop termina en la primera iteración."""
    llm = _make_llm("Respuesta directa sin tools")
    tools = _make_tools()

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Sos un asistente.",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="test-agent",
    )

    assert result == "Respuesta directa sin tools"
    assert llm.complete.call_count == 1
    tools.execute.assert_not_called()


async def test_happy_path_one_tool_call_then_final_response():
    """LLM pide una tool, luego responde sin más tool calls."""
    tool_call = _tool_call_response("mytool", {"key": "value"})
    final = "Respuesta final tras tool"

    llm = _make_llm(tool_call, final)
    tools = _make_tools()

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Sos un asistente.",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="test-agent",
    )

    assert result == final
    assert llm.complete.call_count == 2
    tools.execute.assert_called_once_with("mytool", {"key": "value"}, operator=False)


async def test_happy_path_multiple_tool_calls_then_final_response():
    """LLM pide tools en dos iteraciones, luego responde sin tools."""
    tool_call = _tool_call_response("mytool")

    llm = _make_llm(tool_call, tool_call, "Respuesta final")
    tools = _make_tools()

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Sos un asistente.",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="test-agent",
    )

    assert result == "Respuesta final"
    assert llm.complete.call_count == 3
    assert tools.execute.call_count == 2


async def test_tool_schemas_sent_sorted_by_name():
    """El routing entrega por score: el mismo set puede venir en otro orden.
    El loop lo normaliza por nombre para que el prefijo cacheable no cambie."""
    llm = _make_llm("ok")
    schemas = [{"type": "function", "function": {"name": name}} for name in ("zeta", "alfa", "mu")]

    await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=_base_messages(),
        system_prompt="Sos un asistente.",
        tool_schemas=schemas,
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="test-agent",
    )

    sent = llm.complete.call_args.kwargs["tools"]
    assert [s["function"]["name"] for s in sent] == ["alfa", "mu", "zeta"]
    # La lista del caller queda intacta.
    assert [s["function"]["name"] for s in schemas] == ["zeta", "alfa", "mu"]


async def test_does_not_mutate_original_messages():
    """El loop no muta la lista de mensajes original."""
    original = _base_messages()
    original_len = len(original)
    tool_call = _tool_call_response("mytool")

    llm = _make_llm(tool_call, "Listo")
    tools = _make_tools()

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=original,
        system_prompt="Prompt",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
    )

    assert len(original) == original_len


# ---------------------------------------------------------------------------
# Max iterations
# ---------------------------------------------------------------------------


async def test_max_iterations_raises_tool_loop_max_iterations_error():
    """Al agotar max_iterations sin respuesta final → raise ToolLoopMaxIterationsError."""
    tool_call_1 = _tool_call_response("mytool")
    tool_call_2 = _tool_call_response("mytool")
    # La tercera respuesta (última iteración) también es una tool call → agota el límite
    tool_call_last = _tool_call_response("mytool")
    # Fallback LLM call (sin tools) tras max_iterations → fuerza texto final.
    fallback = "Llegué al límite sin poder resolver."

    llm = _make_llm(tool_call_1, tool_call_2, tool_call_last, fallback)
    tools = _make_tools()

    with pytest.raises(ToolLoopMaxIterationsError) as exc_info:
        await run_tool_loop(
            llm=llm,
            tools=tools,
            messages=_base_messages(),
            system_prompt="Prompt",
            tool_schemas=[{"name": "mytool"}],
            max_iterations=3,
            circuit_breaker_threshold=10,
            agent_id="agent",
        )

    error = exc_info.value
    # El fallback sin tools rellena last_response con el texto forzado.
    assert error.last_response == fallback
    assert llm.complete.call_count == 4


async def test_max_iterations_last_response_is_the_last_llm_output():
    """El .last_response del error debe ser la última respuesta del LLM (no una anterior)."""
    responses = [
        _tool_call_response("tool_a"),
        _tool_call_response("tool_b"),
        _tool_call_response("tool_c"),
        "explicación final del LLM sin tools",  # fallback call
    ]

    llm = _make_llm(*responses)
    tools = _make_tools()

    with pytest.raises(ToolLoopMaxIterationsError) as exc_info:
        await run_tool_loop(
            llm=llm,
            tools=tools,
            messages=_base_messages(),
            system_prompt="Prompt",
            tool_schemas=[{"name": "mytool"}],
            max_iterations=3,
            circuit_breaker_threshold=10,
            agent_id="agent",
        )

    # Tras el fallback sin tools, last_response trae la explicación textual.
    assert exc_info.value.last_response == "explicación final del LLM sin tools"


async def test_max_iterations_one_iteration():
    """max_iterations=1 → si el único turno devuelve tool calls → raise."""
    tool_call = _tool_call_response("mytool")
    fallback = "no pude resolverlo en una sola iteración"

    llm = _make_llm(tool_call, fallback)
    tools = _make_tools()

    with pytest.raises(ToolLoopMaxIterationsError) as exc_info:
        await run_tool_loop(
            llm=llm,
            tools=tools,
            messages=_base_messages(),
            system_prompt="Prompt",
            tool_schemas=[{"name": "mytool"}],
            max_iterations=1,
            circuit_breaker_threshold=10,
            agent_id="agent",
        )

    assert exc_info.value.last_response == fallback


async def test_max_iterations_fallback_call_is_made_without_tools():
    """El fallback tras max_iterations debe llamar al LLM con tools=None."""
    tool_call = _tool_call_response("mytool")
    fallback = "explicación final"

    llm = _make_llm(tool_call, fallback)
    tools = _make_tools()

    with pytest.raises(ToolLoopMaxIterationsError):
        await run_tool_loop(
            llm=llm,
            tools=tools,
            messages=_base_messages(),
            system_prompt="Prompt",
            tool_schemas=[{"name": "mytool"}],
            max_iterations=1,
            circuit_breaker_threshold=10,
            agent_id="agent",
        )

    # Primera llamada: con tools. Segunda (fallback): tools=None.
    assert llm.complete.call_count == 2
    last_call_kwargs = llm.complete.call_args_list[-1].kwargs
    assert last_call_kwargs.get("tools") is None


async def test_max_iterations_fallback_failure_yields_empty_last_response():
    """Si el fallback LLM call falla, last_response queda vacío pero no se propaga la excepción del fallback."""
    tool_call = _tool_call_response("mytool")

    llm = AsyncMock()
    # Primera llamada devuelve tool_call, segunda (fallback) tira.
    llm.complete.side_effect = [tool_call, RuntimeError("LLM caído")]
    tools = _make_tools()

    with pytest.raises(ToolLoopMaxIterationsError) as exc_info:
        await run_tool_loop(
            llm=llm,
            tools=tools,
            messages=_base_messages(),
            system_prompt="Prompt",
            tool_schemas=[{"name": "mytool"}],
            max_iterations=1,
            circuit_breaker_threshold=10,
            agent_id="agent",
        )

    assert exc_info.value.last_response == ""


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------


async def test_circuit_breaker_blocks_after_threshold_failures():
    """Tras threshold fallos, el circuit breaker bloquea la tool y reporta CIRCUIT OPEN."""
    failing_result = ToolResult(tool_name="flaky", output="error", success=False)
    tool_call = _tool_call_response("flaky")
    threshold = 2

    # El LLM siempre pide la misma tool (vamos a llegar al breaker antes de max_iter)
    llm = _make_llm(tool_call, tool_call, tool_call, "Respuesta final")
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)  # sin tools privilegiadas
    tools.execute = AsyncMock(return_value=failing_result)

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "flaky"}],
        max_iterations=10,
        circuit_breaker_threshold=threshold,
        agent_id="agent",
    )

    # Después del circuit breaker abierto, el LLM recibe el mensaje CIRCUIT OPEN
    # y finalmente responde sin tool calls
    assert result == "Respuesta final"


async def test_circuit_breaker_does_not_execute_tripped_tool():
    """Una tool en circuito abierto NO se ejecuta (tools.execute no se llama)."""
    failing_result = ToolResult(
        tool_name="flaky",
        output="error",
        success=False,
        retryable=False,
    )
    tool_call = _tool_call_response("flaky")
    threshold = 1  # trip tras 1 fallo no-retryable

    # Iteración 1: fallo no-retryable → trip
    # Iteración 2: bloqueado, mensaje CIRCUIT OPEN al LLM
    # Iteración 3: LLM responde sin tools
    llm = _make_llm(tool_call, tool_call, "Respuesta sin tools")
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)  # sin tools privilegiadas
    tools.execute = AsyncMock(return_value=failing_result)

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "flaky"}],
        max_iterations=10,
        circuit_breaker_threshold=threshold,
        agent_id="agent",
    )

    # Threshold=1 → 1 fallo → trip. Solo se ejecuta 1 vez (la que falla).
    assert tools.execute.call_count == 1


async def test_circuit_breaker_not_tripped_for_retryable_errors():
    """Errores retryable (default) nunca disparan el circuit breaker."""
    failing_result = ToolResult(tool_name="flaky", output="error", success=False)
    tool_call = _tool_call_response("flaky")

    llm = _make_llm(tool_call, tool_call, "Final")
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)  # sin tools privilegiadas
    tools.execute = AsyncMock(return_value=failing_result)

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "flaky"}],
        max_iterations=10,
        circuit_breaker_threshold=3,
        agent_id="agent",
    )

    assert result == "Final"
    # 2 fallos, threshold=3 → no tripped → ambas ejecuciones ocurren
    assert tools.execute.call_count == 2


async def test_circuit_breaker_resets_on_success():
    """Una tool que falla y luego tiene éxito resetea el contador de fallos."""
    success_result = ToolResult(tool_name="mytool", output="ok", success=True)
    fail_result = ToolResult(tool_name="mytool", output="error", success=False)
    tool_call = _tool_call_response("mytool")

    # fallo → éxito → fallo → éxito → sin tools
    llm = _make_llm(tool_call, tool_call, tool_call, tool_call, "Final")
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)  # sin tools privilegiadas
    tools.execute = AsyncMock(
        side_effect=[fail_result, success_result, fail_result, success_result]
    )

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=10,
        circuit_breaker_threshold=2,
        agent_id="agent",
    )

    assert result == "Final"
    assert tools.execute.call_count == 4


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


async def test_empty_tool_schemas_passes_none_to_llm():
    """Con tool_schemas=[] → el LLM recibe tools=None (no lista vacía)."""
    llm = _make_llm("Respuesta")
    tools = _make_tools()

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
    )

    call_kwargs = llm.complete.call_args
    # El tercer argumento (tools=) debe ser None cuando la lista está vacía
    assert call_kwargs.kwargs.get("tools") is None or (
        len(call_kwargs.args) >= 3 and call_kwargs.args[2] is None
    )


async def test_malformed_json_args_fall_back_to_empty_kwargs():
    """Si los argumentos de la tool no son JSON válido, la tool se llama con kwargs vacíos."""
    raw_call = LLMResponse(
        text_blocks=[],
        tool_calls=[
            {
                "function": {
                    "name": "mytool",
                    "arguments": "no-es-json",
                }
            }
        ],
        raw="",
    )

    llm = _make_llm(raw_call, "Final")
    tools = _make_tools()

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
    )

    assert result == "Final"
    tools.execute.assert_called_once_with("mytool", {}, operator=False)


# ---------------------------------------------------------------------------
# Intermediate sink
# ---------------------------------------------------------------------------


class _RecordingSink(IIntermediateSink):
    """Sink de test que registra en orden todos los mensajes emitidos.
    Hereda el ``thinking()`` no-op del contrato: no muestra el indicador."""

    def __init__(self) -> None:
        self.emitted: list[str] = []

    async def emit(self, text: str) -> None:
        self.emitted.append(text)


async def test_intermediate_sink_receives_text_blocks_before_tool_execution():
    """Si el LLM emite texto + tool_calls en la misma respuesta, el sink
    recibe ese texto ANTES de que se ejecute la tool."""
    narrating_call = LLMResponse(
        text_blocks=["Ok, voy a buscar esto."],
        tool_calls=[{"function": {"name": "mytool", "arguments": "{}"}}],
        raw="",
    )
    llm = _make_llm(narrating_call, "Listo, encontrado.")
    tools = _make_tools()
    sink = _RecordingSink()

    # tools.execute debe observar que el sink ya recibió el mensaje
    emitted_at_tool_time: list[list[str]] = []

    async def _observe_execute(name, args, *, operator):
        emitted_at_tool_time.append(list(sink.emitted))
        return ToolResult(tool_name=name, output="ok", success=True)

    tools.execute = AsyncMock(side_effect=_observe_execute)

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
        intermediate_sink=sink,
    )

    assert result == "Listo, encontrado."
    assert sink.emitted == ["Ok, voy a buscar esto."]
    # Cuando la tool se ejecutó, el sink YA había recibido el mensaje intermedio
    assert emitted_at_tool_time == [["Ok, voy a buscar esto."]]


async def test_intermediate_sink_not_called_when_response_is_final_text():
    """Si el LLM responde directamente sin tool_calls, el sink NO se invoca —
    el mensaje final se entrega vía return, no vía sink."""
    llm = _make_llm("Respuesta directa.")
    tools = _make_tools()
    sink = _RecordingSink()

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
        intermediate_sink=sink,
    )

    assert result == "Respuesta directa."
    assert sink.emitted == []


async def test_intermediate_sink_skips_empty_text_blocks():
    """Si el LLM emite tool_calls SIN texto, no se empuja string vacío al sink."""
    silent_call = LLMResponse(
        text_blocks=[],
        tool_calls=[{"function": {"name": "mytool", "arguments": "{}"}}],
        raw="",
    )
    llm = _make_llm(silent_call, "Final")
    tools = _make_tools()
    sink = _RecordingSink()

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
        intermediate_sink=sink,
    )

    assert sink.emitted == []


# ---------------------------------------------------------------------------
# Thinking mode
# ---------------------------------------------------------------------------


class _RecordingSinkWithThinking(_RecordingSink):
    """Sink que SÍ muestra el indicador (como un outbound con ``shows_thinking``)."""

    async def thinking(self) -> None:
        await self.emit("Thinking...")


async def test_thinking_indicator_emitted_once_when_thinking_active():
    """Cuando el provider tiene thinking_active=True, el sink recibe ``thinking()``
    UNA SOLA vez al inicio del turno, no por cada iteración."""
    tool_call = LLMResponse(
        text_blocks=[],
        tool_calls=[{"function": {"name": "mytool", "arguments": "{}"}}],
        thinking="razonando...",
        raw="",
    )
    final = LLMResponse(text_blocks=["listo"], tool_calls=[], thinking="cerrando", raw="")
    llm = _make_llm(tool_call, final, thinking_active=True)
    tools = _make_tools()
    sink = _RecordingSinkWithThinking()

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
        intermediate_sink=sink,
    )

    assert result == "listo"
    # Solo UN "Thinking..." pese a haber dos iteraciones del LLM.
    assert sink.emitted.count("Thinking...") == 1


async def test_thinking_indicator_not_emitted_when_thinking_inactive():
    llm = _make_llm("respuesta directa", thinking_active=False)
    tools = _make_tools()
    sink = _RecordingSink()

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
        intermediate_sink=sink,
    )

    assert "Thinking..." not in sink.emitted


async def test_thinking_indicator_suppressed_when_indicator_disabled():
    """thinking_active=True pero el sink no muestra el indicador (default de
    ``IIntermediateSink.thinking``) → no se emite 'Thinking...'."""
    llm = _make_llm("respuesta directa", thinking_active=True)
    tools = _make_tools()
    sink = _RecordingSink()

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
        intermediate_sink=sink,
    )

    assert "Thinking..." not in sink.emitted


async def test_thinking_propagates_to_working_messages_during_tool_loop():
    """El thinking del LLMResponse se propaga al Message del working_messages
    para que en la próxima iteración llegue como ``reasoning_content`` al provider."""
    tool_call = LLMResponse(
        text_blocks=[],
        tool_calls=[{"function": {"name": "mytool", "arguments": "{}"}}],
        thinking="paso 1: necesito llamar la tool",
        raw="",
    )
    final_response = LLMResponse(text_blocks=["ok"], tool_calls=[], thinking="paso 2", raw="")
    llm = _make_llm(tool_call, final_response, thinking_active=True)
    tools = _make_tools()

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
    )

    # En la SEGUNDA llamada al LLM, los working_messages deben incluir el
    # assistant message del primer turno con su thinking propagado.
    second_call_args = llm.complete.await_args_list[1].args
    working_messages = second_call_args[0]
    asst_msg = next(m for m in working_messages if m.role == Role.ASSISTANT and m.tool_calls)
    assert asst_msg.thinking == "paso 1: necesito llamar la tool"


async def test_provider_content_propagates_to_working_messages():
    """El blob opaco del provider (thinking firmado de Anthropic) viaja al
    Message del assistant para la próxima iteración, sin que el kernel lo
    interprete."""
    blob = {"content": [{"type": "thinking", "thinking": "", "signature": "s"}], "huella": "h"}
    tool_call = LLMResponse(
        text_blocks=[],
        tool_calls=[{"id": "c1", "function": {"name": "mytool", "arguments": "{}"}}],
        provider_content=blob,
        raw="",
    )
    llm = _make_llm(tool_call, LLMResponse(text_blocks=["ok"], raw=""))
    tools = _make_tools()

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=[{"name": "mytool"}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
    )

    working_messages = llm.complete.await_args_list[1].args[0]
    asst_msg = next(m for m in working_messages if m.role == Role.ASSISTANT and m.tool_calls)
    assert asst_msg.provider_content == blob


# ---------------------------------------------------------------------------
# Throttle del provider (request_delay_seconds)
# ---------------------------------------------------------------------------


async def test_throttle_sleeps_between_calls_but_not_before_first():
    """Con request_delay_seconds > 0: duerme antes de cada llamada salvo la primera.

    Secuencia: tool_call → tool_call → final = 3 llamadas a llm.complete().
    Esperamos exactamente 2 sleeps (antes de la 2ª y la 3ª), cada uno con el
    delay configurado. La PRIMERA llamada nunca se demora.
    """
    llm = _make_llm(
        _tool_call_response("mytool"),
        _tool_call_response("mytool"),
        "Respuesta final",
    )
    tools = _make_tools()

    with patch("inaki.kernel._tool_loop.asyncio.sleep", new=AsyncMock()) as sleep_mock:
        result = await run_tool_loop(
            llm=llm,
            tools=tools,
            messages=_base_messages(),
            system_prompt="Prompt",
            tool_schemas=[{"name": "mytool"}],
            max_iterations=5,
            circuit_breaker_threshold=3,
            agent_id="agent",
            request_delay_seconds=2.0,
        )

    assert result == "Respuesta final"
    assert llm.complete.await_count == 3
    assert sleep_mock.await_count == 2
    # Todos los sleeps usan el delay configurado.
    for call in sleep_mock.await_args_list:
        assert call.args == (2.0,)


async def test_throttle_no_sleep_on_single_llm_call():
    """Una sola llamada al provider (sin tool calls) → sin sleeps."""
    llm = _make_llm("Respuesta directa")
    tools = _make_tools()

    with patch("inaki.kernel._tool_loop.asyncio.sleep", new=AsyncMock()) as sleep_mock:
        await run_tool_loop(
            llm=llm,
            tools=tools,
            messages=_base_messages(),
            system_prompt="Prompt",
            tool_schemas=[{"name": "mytool"}],
            max_iterations=5,
            circuit_breaker_threshold=3,
            agent_id="agent",
            request_delay_seconds=2.0,
        )

    sleep_mock.assert_not_awaited()


async def test_throttle_disabled_by_default_no_sleep():
    """Sin pasar request_delay_seconds (default 0.0) → nunca duerme, ni con varias iteraciones."""
    llm = _make_llm(
        _tool_call_response("mytool"),
        _tool_call_response("mytool"),
        "Respuesta final",
    )
    tools = _make_tools()

    with patch("inaki.kernel._tool_loop.asyncio.sleep", new=AsyncMock()) as sleep_mock:
        await run_tool_loop(
            llm=llm,
            tools=tools,
            messages=_base_messages(),
            system_prompt="Prompt",
            tool_schemas=[{"name": "mytool"}],
            max_iterations=5,
            circuit_breaker_threshold=3,
            agent_id="agent",
        )

    sleep_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# tool-page-in — el LLM llama una tool fuera del set visible pero registrada
# ---------------------------------------------------------------------------


def _openai_schema(name: str) -> dict:
    return {"type": "function", "function": {"name": name, "description": f"{name} desc"}}


async def test_page_in_adds_schema_for_following_iterations():
    """El LLM llama `delegate` (no visible); el schema entra al set y la
    siguiente llamada al LLM lo ve — el fallo de página se resuelve."""
    llm = _make_llm(
        _tool_call_response("delegate", {"agent_id": "deep_research", "task": "x"}),
        "Respuesta final",
    )
    tools = _make_tools(tool_name="delegate")
    visible = [_openai_schema("web_search")]
    catalog = [_openai_schema("web_search"), _openai_schema("delegate")]

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=visible,
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
        page_in_schemas=catalog,
    )

    # La ejecución de la tool procedió normalmente...
    tools.execute.assert_awaited_once()
    # ...y la SEGUNDA llamada al LLM ya vio el schema paginado.
    second_call_tools = llm.complete.await_args_list[1].kwargs["tools"]
    names = [sch["function"]["name"] for sch in second_call_tools]
    assert names == ["web_search", "delegate"]


async def test_page_in_does_not_mutate_caller_list():
    """El loop trabaja sobre una copia: la lista de schemas del caller (que
    puede ser la del RoutingOutcome) queda intacta tras un page-in."""
    llm = _make_llm(
        _tool_call_response("delegate", {"agent_id": "r", "task": "x"}),
        "Respuesta final",
    )
    tools = _make_tools(tool_name="delegate")
    visible = [_openai_schema("web_search")]
    catalog = [_openai_schema("web_search"), _openai_schema("delegate")]

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=visible,
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
        page_in_schemas=catalog,
    )

    assert [sch["function"]["name"] for sch in visible] == ["web_search"]


async def test_page_in_disabled_without_catalog():
    """Sin `page_in_schemas` (one-shot / legacy) el set visible no cambia
    aunque el LLM llame una tool desconocida."""
    llm = _make_llm(
        _tool_call_response("delegate", {"agent_id": "r", "task": "x"}),
        "Respuesta final",
    )
    tools = _make_tools(tool_name="delegate")
    visible = [_openai_schema("web_search")]

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=visible,
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
    )

    second_call_tools = llm.complete.await_args_list[1].kwargs["tools"]
    assert [sch["function"]["name"] for sch in second_call_tools] == ["web_search"]


async def test_page_in_ignores_nonexistent_tool_in_catalog():
    """Una tool que no existe ni en el catálogo no se pagina: el set visible
    queda igual y la ejecución sigue su curso normal (el registry devuelve
    su error de 'tool no registrada')."""
    llm = _make_llm(
        _tool_call_response("fantasma"),
        "Respuesta final",
    )
    tools = _make_tools(tool_name="fantasma")
    visible = [_openai_schema("web_search")]
    catalog = [_openai_schema("web_search"), _openai_schema("delegate")]

    await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=_base_messages(),
        system_prompt="Prompt",
        tool_schemas=visible,
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent",
        page_in_schemas=catalog,
    )

    second_call_tools = llm.complete.await_args_list[1].kwargs["tools"]
    assert [sch["function"]["name"] for sch in second_call_tools] == ["web_search"]
