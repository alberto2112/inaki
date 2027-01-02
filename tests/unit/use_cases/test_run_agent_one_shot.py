"""
Tests unitarios para core/use_cases/run_agent_one_shot.py.

Cobertura de requisitos:
- REQ-OS-1: no carga ni persiste historial, no lee digest
- REQ-OS-2: system_prompt del caller se usa verbatim (o default del agente si None)
- REQ-OS-3: timeout (asyncio.TimeoutError) y max_iterations (ToolLoopMaxIterationsError) propagados
- REQ-OS-4: get_schemas() completo, sin RAG
- REQ-OS-5: allow-list (settings.allowed_tools) recorta el schema al subset declarado
- REQ-DG-9: tool "delegate" excluida del schema antes de pasarla al loop
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.kernel.domain.agent_settings import OneShotSettings
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.delegation_transcript_port import NullDelegationTranscript
from inaki.kernel.ports.tool_port import ToolResult
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.message import Message, Role

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_settings(agent_id: str = "test-child") -> OneShotSettings:
    return OneShotSettings(
        agent_id=agent_id,
        system_prompt="Sos un agente de test.",
        circuit_breaker_threshold=2,
    )


def _make_llm(response: str = "Resultado final") -> AsyncMock:
    llm = AsyncMock()
    llm.complete.return_value = LLMResponse.of_text(response)
    return llm


def _make_tools(schemas: list[dict] | None = None) -> MagicMock:
    tools = MagicMock()
    tools.get_schemas.return_value = schemas if schemas is not None else []
    # El loop real consulta el privilegio de operador antes de ejecutar: un MagicMock
    # sin configurar es truthy y rechazaría toda tool.
    tools.requires_operator.return_value = False
    tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="mytool", output="ok", success=True)
    )
    return tools


def _make_use_case(
    llm: AsyncMock | None = None,
    tools: MagicMock | None = None,
    settings: OneShotSettings | None = None,
) -> RunAgentOneShotUseCase:
    return RunAgentOneShotUseCase(
        llm=llm or _make_llm(),
        tools=tools or _make_tools(),
        settings=settings or _make_settings(),
    )


# ---------------------------------------------------------------------------
# REQ-OS-1 — No carga ni persiste historial; no lee digest
# ---------------------------------------------------------------------------


async def test_req_os1_no_history_port_used():
    """
    REQ-OS-1: RunAgentOneShotUseCase no toca ningún port de historial.
    El use case no recibe IHistoryStore en su constructor — la ausencia del
    parámetro garantiza que no puede llamar a ningún método de persistencia.
    """
    uc = _make_use_case()

    # El use case no tiene atributo de historial — no se inyecta por construcción.
    assert not hasattr(uc, "_history"), (
        "RunAgentOneShotUseCase no debe tener un port de historial inyectado"
    )


async def test_req_os1_no_memory_digest_port_used():
    """REQ-OS-1: No se inyecta port de memoria vectorial (digest)."""
    uc = _make_use_case()
    assert not hasattr(uc, "_memory"), (
        "RunAgentOneShotUseCase no debe tener un port de memoria vectorial"
    )


async def test_req_os1_messages_start_clean_with_only_task():
    """
    REQ-OS-1: El primer (y único) mensaje enviado al loop de tools es el `task`
    del caller, sin historial previo cargado.
    """
    llm = _make_llm("respuesta")
    tools = _make_tools()
    cfg = _make_settings()
    uc = RunAgentOneShotUseCase(llm=llm, tools=tools, settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "respuesta"

        await uc.execute(
            task="Hacé algo",
            system_prompt="Prompt de override",
            max_iterations=5,
            timeout_seconds=30,
        )

        _, kwargs = mock_loop.call_args
        messages_sent: list[Message] = kwargs["messages"]

        assert len(messages_sent) == 1, (
            f"Solo debe enviarse 1 mensaje (la tarea), pero se enviaron {len(messages_sent)}"
        )
        assert messages_sent[0].role == Role.USER
        assert messages_sent[0].content == "Hacé algo"


# ---------------------------------------------------------------------------
# REQ-OS-2 — system_prompt del caller usado verbatim
# ---------------------------------------------------------------------------


async def test_req_os2_override_prompt_used_verbatim():
    """
    REQ-OS-2: Cuando system_prompt no es None, se pasa al loop exactamente
    como lo entregó el caller — sin merges, wrappers ni modificaciones.
    """
    override = "Sos un clasificador especializado."
    cfg = _make_settings()
    uc = _make_use_case(settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="Clasificá esto",
            system_prompt=override,
            max_iterations=3,
            timeout_seconds=10,
        )

        _, kwargs = mock_loop.call_args
        assert kwargs["system_prompt"] == override, (
            f"El system_prompt enviado al loop debe ser el override verbatim. "
            f"Recibido: {kwargs['system_prompt']!r}"
        )


async def test_req_os2_none_prompt_uses_agent_default():
    """
    REQ-OS-2: Cuando system_prompt es None, usa el system_prompt por defecto del agente.
    No debe aparecer el digest ni sections extra.
    """
    cfg = _make_settings()
    assert cfg.system_prompt == "Sos un agente de test."

    uc = _make_use_case(settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="Tarea sin override",
            system_prompt=None,
            max_iterations=3,
            timeout_seconds=10,
        )

        _, kwargs = mock_loop.call_args
        assert kwargs["system_prompt"] == cfg.system_prompt, (
            "Con system_prompt=None debe usar el base system_prompt del agente"
        )


async def test_req_os2_override_does_not_contain_default_prompt():
    """
    REQ-OS-2: El override NO debe mezclarse con el prompt por defecto del agente.
    """
    cfg = _make_settings()
    override = "Override completamente diferente."
    uc = _make_use_case(settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="tarea",
            system_prompt=override,
            max_iterations=3,
            timeout_seconds=10,
        )

        _, kwargs = mock_loop.call_args
        sent_prompt = kwargs["system_prompt"]

        assert cfg.system_prompt not in sent_prompt, (
            "El prompt por defecto del agente NO debe aparecer cuando hay override"
        )
        assert sent_prompt == override


# ---------------------------------------------------------------------------
# REQ-OS-3 — Propagación de límites
# ---------------------------------------------------------------------------


async def test_req_os3_timeout_propagates():
    """
    REQ-OS-3: Si run_tool_loop tarda más que timeout_seconds, se propaga
    asyncio.TimeoutError al caller sin capturarlo en este use case.
    """
    cfg = _make_settings()
    llm = _make_llm()
    tools = _make_tools()
    uc = RunAgentOneShotUseCase(llm=llm, tools=tools, settings=cfg)

    async def _slow_loop(**kwargs):
        await asyncio.sleep(10)  # duerme mucho más que el timeout

    with patch("inaki.kernel.run_agent_one_shot.run_tool_loop", side_effect=_slow_loop):
        with pytest.raises(asyncio.TimeoutError):
            await uc.execute(
                task="tarea",
                system_prompt="prompt",
                max_iterations=5,
                timeout_seconds=1,
            )


async def test_req_os3_max_iterations_error_propagates():
    """
    REQ-OS-3: Si run_tool_loop lanza ToolLoopMaxIterationsError,
    el use case la propaga sin capturarla.
    """
    cfg = _make_settings()
    uc = _make_use_case(settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop",
        new_callable=AsyncMock,
        side_effect=ToolLoopMaxIterationsError(last_response="última respuesta"),
    ):
        with pytest.raises(ToolLoopMaxIterationsError) as exc_info:
            await uc.execute(
                task="tarea",
                system_prompt="prompt",
                max_iterations=3,
                timeout_seconds=30,
            )

        assert exc_info.value.last_response == "última respuesta"


async def test_req_os3_max_iterations_passed_to_loop():
    """
    REQ-OS-3: El valor de max_iterations se pasa directamente a run_tool_loop.
    """
    cfg = _make_settings()
    uc = _make_use_case(settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="tarea",
            system_prompt="prompt",
            max_iterations=7,
            timeout_seconds=30,
        )

        _, kwargs = mock_loop.call_args
        assert kwargs["max_iterations"] == 7


# ---------------------------------------------------------------------------
# REQ-OS-4 — Toolkit completo sin RAG
# ---------------------------------------------------------------------------


async def test_req_os4_full_schemas_no_rag():
    """
    REQ-OS-4: Se llama a get_schemas() (no a get_schemas_relevant).
    RAG no se invoca. Las schemas llegan completas al loop (asumiendo que
    ninguna se llama "delegate" en este test).

    Note: schemas use the ToolRegistry nested format:
    {"type": "function", "function": {"name": ..., "description": ...}}
    """
    schema_a = {"type": "function", "function": {"name": "read_file", "description": "Lee archivo"}}
    schema_b = {
        "type": "function",
        "function": {"name": "write_file", "description": "Escribe archivo"},
    }
    schema_c = {
        "type": "function",
        "function": {"name": "web_search", "description": "Busca en web"},
    }

    tools = _make_tools(schemas=[schema_a, schema_b, schema_c])
    uc = _make_use_case(tools=tools)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="tarea",
            system_prompt="prompt",
            max_iterations=5,
            timeout_seconds=30,
        )

        # get_schemas llamado (no get_schemas_relevant)
        tools.get_schemas.assert_called_once()
        assert not hasattr(tools, "get_schemas_relevant") or (
            not tools.get_schemas_relevant.called
        ), "RAG (get_schemas_relevant) no debe invocarse en one-shot"

        # Las tres schemas llegan al loop (filter is a no-op since none is "delegate")
        _, kwargs = mock_loop.call_args
        schemas_sent = kwargs["tool_schemas"]
        sent_names = {s["function"]["name"] for s in schemas_sent}

        assert "read_file" in sent_names
        assert "write_file" in sent_names
        assert "web_search" in sent_names


# ---------------------------------------------------------------------------
# REQ-DG-9 — Recursión prevenida por construcción
# ---------------------------------------------------------------------------


async def test_req_dg9_delegate_tool_excluded_from_child_schemas():
    """
    REQ-DG-9: La tool "delegate" se excluye del schema antes de pasarlo al loop.
    El hijo no puede emitir una llamada a delegate aunque su registry la tenga.
    Este es el test crítico de prevención de recursión por construcción.

    Note: schemas use the ToolRegistry nested format:
    {"type": "function", "function": {"name": ..., "description": ...}}
    The filter in RunAgentOneShotUseCase uses s.get("function", {}).get("name").
    """
    schema_delegate = {
        "type": "function",
        "function": {"name": "delegate", "description": "Delega a otro agente"},
    }
    schema_other_a = {
        "type": "function",
        "function": {"name": "read_file", "description": "Lee archivo"},
    }
    schema_other_b = {"type": "function", "function": {"name": "git_tool", "description": "Git"}}

    tools = _make_tools(schemas=[schema_other_a, schema_delegate, schema_other_b])
    uc = _make_use_case(tools=tools)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="tarea de delegación",
            system_prompt="prompt",
            max_iterations=5,
            timeout_seconds=30,
        )

        _, kwargs = mock_loop.call_args
        schemas_sent = kwargs["tool_schemas"]
        sent_names = [s["function"]["name"] for s in schemas_sent]

        assert "delegate" not in sent_names, (
            f"La tool 'delegate' NO debe aparecer en los schemas del hijo. "
            f"Schemas enviados: {sent_names}"
        )


async def test_background_tasks_tool_excluded_from_child():
    """bg-stuck-task: el hijo recibe las tools del caller, pero ``background_tasks``
    opera sobre las delegaciones del PADRE — un hijo que la viera podría
    cancelarse a sí mismo o a sus hermanos."""
    schema_bg = {
        "type": "function",
        "function": {"name": "background_tasks", "description": "Lista/cancela bg-N"},
    }
    schema_other = {
        "type": "function",
        "function": {"name": "read_file", "description": "Lee archivo"},
    }
    tools = _make_tools(schemas=[schema_other, schema_bg])
    uc = _make_use_case(tools=tools)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"
        await uc.execute(task="t", system_prompt="p", max_iterations=5, timeout_seconds=30)

        _, kwargs = mock_loop.call_args
        sent_names = [sch["function"]["name"] for sch in kwargs["tool_schemas"]]
        assert sent_names == ["read_file"]


async def test_req_dg9_non_delegate_tools_preserved():
    """
    REQ-DG-9 (corolario): Solo "delegate" se filtra; las demás tools llegan
    íntegras al loop del hijo.
    """
    schema_delegate = {
        "type": "function",
        "function": {"name": "delegate", "description": "Delegar"},
    }
    schema_a = {"type": "function", "function": {"name": "read_file", "description": "Leer"}}
    schema_b = {"type": "function", "function": {"name": "write_file", "description": "Escribir"}}

    tools = _make_tools(schemas=[schema_a, schema_delegate, schema_b])
    uc = _make_use_case(tools=tools)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="tarea",
            system_prompt="prompt",
            max_iterations=5,
            timeout_seconds=30,
        )

        _, kwargs = mock_loop.call_args
        schemas_sent = kwargs["tool_schemas"]
        sent_names = {s["function"]["name"] for s in schemas_sent}

        assert sent_names == {"read_file", "write_file"}, (
            f"Solo 'delegate' debe filtrarse. Recibido: {sent_names}"
        )


async def test_req_dg9_no_delegate_in_registry_passes_all():
    """
    REQ-DG-9 (edge case): Si el registro del hijo no tiene "delegate",
    todas las schemas pasan íntegras (el filtro es un no-op).
    """
    schema_a = {"type": "function", "function": {"name": "read_file", "description": "Leer"}}
    schema_b = {"type": "function", "function": {"name": "patch_file", "description": "Parchear"}}

    tools = _make_tools(schemas=[schema_a, schema_b])
    uc = _make_use_case(tools=tools)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="tarea sin delegate en registry",
            system_prompt="prompt",
            max_iterations=5,
            timeout_seconds=30,
        )

        _, kwargs = mock_loop.call_args
        schemas_sent = kwargs["tool_schemas"]
        sent_names = {s["function"]["name"] for s in schemas_sent}

        assert sent_names == {"read_file", "patch_file"}


# ---------------------------------------------------------------------------
# REQ-OS-5 — Allow-list de tools (flujo delegate)
# ---------------------------------------------------------------------------


async def test_req_os5_allowlist_restricts_to_subset():
    """
    REQ-OS-5: Con allowed_tools poblado, el hijo ve SOLO ese subset del registry
    del caller. Las tools fuera de la lista no llegan al loop.
    """
    schema_a = {"type": "function", "function": {"name": "read_file", "description": "Leer"}}
    schema_b = {"type": "function", "function": {"name": "write_file", "description": "Escribir"}}
    schema_c = {"type": "function", "function": {"name": "web_search", "description": "Buscar"}}

    tools = _make_tools(schemas=[schema_a, schema_b, schema_c])
    cfg = OneShotSettings(
        agent_id="child",
        system_prompt="prompt",
        allowed_tools=frozenset({"read_file", "web_search"}),
    )
    uc = _make_use_case(tools=tools, settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(task="tarea", system_prompt="prompt", max_iterations=5, timeout_seconds=30)

        _, kwargs = mock_loop.call_args
        sent_names = {s["function"]["name"] for s in kwargs["tool_schemas"]}

        assert sent_names == {"read_file", "web_search"}, (
            f"Solo el subset de la allow-list debe llegar al loop. Recibido: {sent_names}"
        )


async def test_req_os5_none_allowlist_passes_all():
    """REQ-OS-5: allowed_tools=None (default) = sin restricción, todas las tools pasan."""
    schema_a = {"type": "function", "function": {"name": "read_file", "description": "Leer"}}
    schema_b = {"type": "function", "function": {"name": "write_file", "description": "Escribir"}}

    tools = _make_tools(schemas=[schema_a, schema_b])
    cfg = OneShotSettings(agent_id="child", system_prompt="prompt", allowed_tools=None)
    uc = _make_use_case(tools=tools, settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(task="tarea", system_prompt="prompt", max_iterations=5, timeout_seconds=30)

        _, kwargs = mock_loop.call_args
        sent_names = {s["function"]["name"] for s in kwargs["tool_schemas"]}

        assert sent_names == {"read_file", "write_file"}


async def test_req_os5_nonexistent_name_ignored():
    """
    REQ-OS-5: Un nombre en la allow-list que no existe en el registry se ignora
    (intersección) — nunca AMPLÍA sobre el registry del caller.
    """
    schema_a = {"type": "function", "function": {"name": "read_file", "description": "Leer"}}

    tools = _make_tools(schemas=[schema_a])
    cfg = OneShotSettings(
        agent_id="child",
        system_prompt="prompt",
        allowed_tools=frozenset({"read_file", "tool_que_no_existe"}),
    )
    uc = _make_use_case(tools=tools, settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(task="tarea", system_prompt="prompt", max_iterations=5, timeout_seconds=30)

        _, kwargs = mock_loop.call_args
        sent_names = {s["function"]["name"] for s in kwargs["tool_schemas"]}

        assert sent_names == {"read_file"}, (
            f"Un nombre inexistente debe ignorarse. Recibido: {sent_names}"
        )


async def test_req_os5_delegate_excluded_even_if_in_allowlist():
    """
    REQ-OS-5 + REQ-DG-9: 'delegate' se excluye SIEMPRE, aunque esté en la allow-list.
    La prevención de recursión no se puede burlar vía allow-list.
    """
    schema_delegate = {
        "type": "function",
        "function": {"name": "delegate", "description": "Delegar"},
    }
    schema_a = {"type": "function", "function": {"name": "read_file", "description": "Leer"}}

    tools = _make_tools(schemas=[schema_a, schema_delegate])
    cfg = OneShotSettings(
        agent_id="child",
        system_prompt="prompt",
        allowed_tools=frozenset({"read_file", "delegate"}),
    )
    uc = _make_use_case(tools=tools, settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(task="tarea", system_prompt="prompt", max_iterations=5, timeout_seconds=30)

        _, kwargs = mock_loop.call_args
        sent_names = {s["function"]["name"] for s in kwargs["tool_schemas"]}

        assert sent_names == {"read_file"}, (
            f"'delegate' debe excluirse aunque esté en la allow-list. Recibido: {sent_names}"
        )


async def test_req_os5_empty_allowlist_yields_no_tools():
    """
    REQ-OS-5 (edge): allowed_tools=frozenset() (lista vacía explícita) = ninguna tool.
    Distinto de None (todas). El sub que declara `tools.allowed: []` no expone ninguna.
    """
    schema_a = {"type": "function", "function": {"name": "read_file", "description": "Leer"}}
    schema_b = {"type": "function", "function": {"name": "write_file", "description": "Escribir"}}

    tools = _make_tools(schemas=[schema_a, schema_b])
    cfg = OneShotSettings(agent_id="child", system_prompt="prompt", allowed_tools=frozenset())
    uc = _make_use_case(tools=tools, settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(task="tarea", system_prompt="prompt", max_iterations=5, timeout_seconds=30)

        _, kwargs = mock_loop.call_args
        sent_names = {s["function"]["name"] for s in kwargs["tool_schemas"]}

        assert sent_names == set(), f"Allow-list vacía = ninguna tool. Recibido: {sent_names}"


# ---------------------------------------------------------------------------
# Smoke test — constructor injection shape
# ---------------------------------------------------------------------------


async def test_constructor_injection_shape():
    """Verifica que el use case se instancia correctamente con los tres args."""
    llm = _make_llm()
    tools = _make_tools()
    cfg = _make_settings()

    uc = RunAgentOneShotUseCase(llm=llm, tools=tools, settings=cfg)

    assert uc._llm is llm
    assert uc._tools is tools
    assert uc._cfg is cfg


async def test_execute_returns_string_response():
    """El método execute retorna el string que devuelve run_tool_loop."""
    uc = _make_use_case()

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "Resultado esperado del agente"

        result = await uc.execute(
            task="tarea",
            system_prompt="prompt",
            max_iterations=5,
            timeout_seconds=30,
        )

    assert result == "Resultado esperado del agente"


async def test_circuit_breaker_threshold_from_agent_config():
    """
    El circuit_breaker_threshold que se pasa al loop es el del OneShotSettings
    del agente hijo (no un valor hardcodeado).
    """
    cfg = _make_settings()
    # _make_settings tiene circuit_breaker_threshold=2
    assert cfg.circuit_breaker_threshold == 2

    uc = _make_use_case(settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="tarea",
            system_prompt="prompt",
            max_iterations=5,
            timeout_seconds=30,
        )

        _, kwargs = mock_loop.call_args
        assert kwargs["circuit_breaker_threshold"] == 2


async def test_agent_id_passed_to_loop():
    """El agent_id pasado a run_tool_loop es el del agente hijo."""
    cfg = _make_settings(agent_id="child-specialist")
    uc = _make_use_case(settings=cfg)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"

        await uc.execute(
            task="tarea",
            system_prompt="prompt",
            max_iterations=5,
            timeout_seconds=30,
        )

        _, kwargs = mock_loop.call_args
        assert kwargs["agent_id"] == "child-specialist"


# ---------------------------------------------------------------------------
# config-set-efimero — el hijo NUNCA hereda el privilegio de operador
# ---------------------------------------------------------------------------


async def test_one_shot_does_not_pass_operator_turn_to_loop():
    """
    El one-shot (delegación sync/async) llama a ``run_tool_loop`` sin la señal de
    operador: el hijo queda en el default ``False`` aunque el padre sea un turno
    de operador. Si alguien la agregara acá, un hijo heredaría el privilegio.
    """
    uc = _make_use_case()

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"
        await uc.execute(task="x", system_prompt=None, max_iterations=3, timeout_seconds=10)

    assert "turno_de_operador" not in mock_loop.call_args.kwargs


async def test_one_shot_does_not_execute_privileged_operation():
    """Comportamiento de punta a punta: el LLM del hijo pide `config` con `set` y el
    loop real la rechaza sin ejecutarla (el hijo nunca es turno de operador)."""
    llm = AsyncMock()
    llm.thinking_active = False
    llm.complete.side_effect = [
        LLMResponse(
            text_blocks=[],
            tool_calls=[
                {
                    "id": "c1",
                    "function": {
                        "name": "config",
                        "arguments": '{"operation": "set", "path": "llm.model", "value": "x"}',
                    },
                }
            ],
        ),
        LLMResponse.of_text("no pude"),
    ]
    tools = _make_tools()
    tools.requires_operator.side_effect = lambda name, kwargs: (
        name == "config" and kwargs.get("operation") == "set"
    )
    uc = RunAgentOneShotUseCase(llm=llm, tools=tools, settings=_make_settings())

    response = await uc.execute(
        task="cambiá tu modelo", system_prompt=None, max_iterations=4, timeout_seconds=10
    )

    assert response == "no pude"
    tools.execute.assert_not_called()


async def test_one_shot_executes_config_read():
    """La misma tool `config`, con una operación desbloqueada, SÍ corre en el hijo."""
    llm = AsyncMock()
    llm.thinking_active = False
    llm.complete.side_effect = [
        LLMResponse(
            text_blocks=[],
            tool_calls=[
                {
                    "id": "c1",
                    "function": {
                        "name": "config",
                        "arguments": '{"operation": "get", "path": "llm.model"}',
                    },
                }
            ],
        ),
        LLMResponse.of_text("uso tal modelo"),
    ]
    tools = _make_tools()
    tools.requires_operator.side_effect = lambda name, kwargs: (
        name == "config" and kwargs.get("operation") == "set"
    )
    tools.execute.return_value = ToolResult(
        tool_name="config", output="llm.model = 'm'", success=True
    )
    uc = RunAgentOneShotUseCase(llm=llm, tools=tools, settings=_make_settings())

    response = await uc.execute(
        task="qué modelo usás", system_prompt=None, max_iterations=4, timeout_seconds=10
    )

    assert response == "uso tal modelo"
    tools.execute.assert_awaited_once_with(
        "config", {"operation": "get", "path": "llm.model"}, operator=False
    )


async def test_config_no_longer_excluded_from_child():
    """El hijo ve `config`: el kernel le rechaza `set` en la ejecución (nunca es turno de
    operador), así que esconder la tool entera le quitaría también la lectura."""
    schema_config = {
        "type": "function",
        "function": {"name": "config", "description": "Lee y cambia la config"},
    }
    schema_other = {
        "type": "function",
        "function": {"name": "read_file", "description": "Lee archivo"},
    }
    tools = _make_tools(schemas=[schema_other, schema_config])
    uc = _make_use_case(tools=tools)

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"
        await uc.execute(task="t", system_prompt="p", max_iterations=5, timeout_seconds=30)

        _, kwargs = mock_loop.call_args
        sent_names = [sch["function"]["name"] for sch in kwargs["tool_schemas"]]
        assert sent_names == ["read_file", "config"]


# ---------------------------------------------------------------------------
# bg-delegation-transcript — NullDelegationTranscript (port del recorder)
# ---------------------------------------------------------------------------


async def test_null_transcript_trace_starts_empty_and_record_saves_nothing():
    """Modo degradado: el recorder nulo no persiste, pero ``trace`` sigue siendo una
    lista usable — el reporte de fallo honesto no depende del disco."""
    null = NullDelegationTranscript()
    assert null.trace == []

    await null.record(Message(role=Role.USER, content="hola"))

    # record es un no-op: ni lanza ni toca el espejo en memoria.
    assert null.trace == []


async def test_null_transcript_trace_is_own_mutable_list_per_instance():
    """Quien consume ``trace`` (el tool loop) le hace append: no puede compartirse."""
    a, b = NullDelegationTranscript(), NullDelegationTranscript()

    a.trace.append(Message(role=Role.USER, content="x"))

    assert [m.content for m in a.trace] == ["x"]
    assert b.trace == []


# ---------------------------------------------------------------------------
# bg-delegation-transcript — recorder en execute() (REQ-BGP-2, REQ-BGP-8 S2)
# ---------------------------------------------------------------------------


class _RecorderFake:
    """Recorder de prueba: ``trace`` en memoria + ``record`` que apunta lo recibido."""

    def __init__(self, *, failure: bool = False) -> None:
        self.trace: list[Message] = []
        self.recorded: list[Message] = []
        self._fails = failure

    async def record(self, message: Message) -> None:
        if self._fails:
            raise OSError("disco lleno")
        self.recorded.append(message)


def _tool_call(call_id: str, name: str) -> dict:
    return {"id": call_id, "function": {"name": name, "arguments": "{}"}}


def _uc_without_delay(**kwargs) -> RunAgentOneShotUseCase:
    """Use case con ``request_delay_seconds=0`` (el default espacia 2 s cada llamada al LLM)."""
    cfg = _make_settings().model_copy(update={"request_delay_seconds": 0.0})
    return _make_use_case(settings=cfg, **kwargs)


def _llm_with_one_tool(final: str = "listo") -> AsyncMock:
    llm = AsyncMock()
    llm.complete.side_effect = [
        LLMResponse(text_blocks=["voy a mirar"], tool_calls=[_tool_call("c1", "shell_exec")]),
        LLMResponse.of_text(final),
    ]
    return llm


async def test_recorder_receives_user_assistant_tool_and_final_in_order():
    recorder = _RecorderFake()
    uc = _uc_without_delay(llm=_llm_with_one_tool("terminé"))

    result = await uc.execute(
        task="investigá X",
        system_prompt="p",
        max_iterations=5,
        timeout_seconds=30,
        recorder=recorder,
    )

    assert result == "terminé"
    assert [m.role for m in recorder.recorded] == [
        Role.USER,
        Role.ASSISTANT,
        Role.TOOL,
        Role.ASSISTANT,
    ]
    assert recorder.recorded[0].content == "investigá X"
    assert recorder.recorded[1].tool_calls == [_tool_call("c1", "shell_exec")]
    assert recorder.recorded[2].tool_call_id == "c1"
    assert recorder.recorded[3].content == "terminé"
    assert recorder.recorded[3].tool_calls is None
    # El espejo en memoria tiene EXACTAMENTE lo mismo, en el mismo orden.
    assert recorder.trace == recorder.recorded


async def test_timeout_mid_tool_leaves_unpaired_tool_call_in_trace():
    """REQ-BGP-2 S2: el assistant con tool_call ``c1`` figura SIN su tool result."""
    recorder = _RecorderFake()
    llm = AsyncMock()
    llm.complete.return_value = LLMResponse(tool_calls=[_tool_call("c1", "shell_exec")])
    tools = _make_tools()

    async def _hung_tool(*_a, **_k):
        await asyncio.sleep(30)

    tools.execute = AsyncMock(side_effect=_hung_tool)
    uc = _uc_without_delay(llm=llm, tools=tools)

    with pytest.raises(asyncio.TimeoutError):
        await uc.execute(
            task="t", system_prompt="p", max_iterations=5, timeout_seconds=1, recorder=recorder
        )

    assert [m.role for m in recorder.trace] == [Role.USER, Role.ASSISTANT]
    assert recorder.trace[1].tool_calls == [_tool_call("c1", "shell_exec")]
    assert recorder.recorded == recorder.trace


async def test_max_iterations_annotates_last_response_and_reraises():
    """REQ-OS-3 intacto: el error se propaga igual; solo se agrega el último texto."""
    recorder = _RecorderFake()
    uc = _make_use_case()

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop",
        new_callable=AsyncMock,
        side_effect=ToolLoopMaxIterationsError(last_response="me quedé a medias"),
    ):
        with pytest.raises(ToolLoopMaxIterationsError) as exc_info:
            await uc.execute(
                task="t", system_prompt="p", max_iterations=3, timeout_seconds=30, recorder=recorder
            )

    assert exc_info.value.last_response == "me quedé a medias"
    assert [m.role for m in recorder.recorded] == [Role.USER, Role.ASSISTANT]
    assert recorder.recorded[1].content == "me quedé a medias"


async def test_max_iterations_with_empty_last_response_does_not_annotate_empty_assistant():
    recorder = _RecorderFake()
    uc = _make_use_case()

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop",
        new_callable=AsyncMock,
        side_effect=ToolLoopMaxIterationsError(last_response="   "),
    ):
        with pytest.raises(ToolLoopMaxIterationsError):
            await uc.execute(
                task="t", system_prompt="p", max_iterations=3, timeout_seconds=30, recorder=recorder
            )

    assert [m.role for m in recorder.recorded] == [Role.USER]


async def test_recorder_that_raises_does_not_kill_turn_and_warns_once(caplog):
    """REQ-BGP-8 S2: el hijo sigue y entrega; el trace en memoria sigue completo."""
    recorder = _RecorderFake(failure=True)
    uc = _uc_without_delay(llm=_llm_with_one_tool("terminé igual"))

    with caplog.at_level(logging.WARNING, logger="inaki.kernel.run_agent_one_shot"):
        result = await uc.execute(
            task="t", system_prompt="p", max_iterations=5, timeout_seconds=30, recorder=recorder
        )

    assert result == "terminé igual"
    assert [m.role for m in recorder.trace] == [
        Role.USER,
        Role.ASSISTANT,
        Role.TOOL,
        Role.ASSISTANT,
    ]
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and r.name == "inaki.kernel.run_agent_one_shot"
    ]
    assert len(warnings) == 1
    assert "disco lleno" in warnings[0].getMessage()


async def test_without_recorder_loop_receives_no_hooks():
    """Camino sync sin cambios: ``tool_trace`` y ``persist_message`` quedan en None."""
    uc = _make_use_case()

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"
        await uc.execute(task="t", system_prompt="p", max_iterations=5, timeout_seconds=30)

        _, kwargs = mock_loop.call_args
        assert kwargs.get("tool_trace") is None
        assert kwargs.get("persist_message") is None


async def test_with_recorder_loop_receives_recorder_trace_and_a_persist():
    recorder = _RecorderFake()
    uc = _make_use_case()

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"
        await uc.execute(
            task="t", system_prompt="p", max_iterations=5, timeout_seconds=30, recorder=recorder
        )

        _, kwargs = mock_loop.call_args
        assert kwargs["tool_trace"] is recorder.trace
        assert callable(kwargs["persist_message"])


# ---------------------------------------------------------------------------
# delegation-resume — historial_previo (reanudación de un hijo pausado, REQ-RES-5)
# ---------------------------------------------------------------------------


def _paused_history() -> list[Message]:
    """Lo que un hijo dejó al pausar: user, assistant+tool_calls, tool result, pregunta final."""
    return [
        Message(role=Role.USER, content="investigá X"),
        Message(role=Role.ASSISTANT, content="voy a mirar", tool_calls=[_tool_call("c1", "ls")]),
        Message(role=Role.TOOL, content="a.txt", tool_call_id="c1"),
        Message(role=Role.ASSISTANT, content="¿Cuál de los dos formatos preferís?"),
    ]


async def test_prior_history_reaches_llm_in_order_followed_by_new_user():
    """REQ-RES-5: el hijo ve lo que ya había hecho y, al final, la respuesta recibida."""
    previous = _paused_history()
    uc = _make_use_case()

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"
        await uc.execute(
            task="el formato A",
            system_prompt="p",
            max_iterations=5,
            timeout_seconds=30,
            previous_history=previous,
        )

        _, kwargs = mock_loop.call_args
        sent: list[Message] = kwargs["messages"]

    assert sent[:-1] == previous
    assert sent[-1].role == Role.USER
    assert sent[-1].content == "el formato A"
    assert len(sent) == len(previous) + 1


async def test_prior_history_does_not_mutate_caller_sequence():
    previous = _paused_history()
    copy = list(previous)
    uc = _make_use_case()

    with patch(
        "inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock
    ) as mock_loop:
        mock_loop.return_value = "ok"
        await uc.execute(
            task="r",
            system_prompt="p",
            max_iterations=5,
            timeout_seconds=30,
            previous_history=previous,
        )

    assert previous == copy


async def test_with_prior_history_only_new_user_is_annotated():
    """El historial rehidratado ya vive en el trace del recorder reabierto: ni se graba
    de nuevo ni se duplica en ``trace``."""
    previous = _paused_history()
    recorder = _RecorderFake()
    recorder.trace.extend(previous)
    uc = _uc_without_delay(llm=_llm_with_one_tool("terminé"))

    result = await uc.execute(
        task="el formato A",
        system_prompt="p",
        max_iterations=5,
        timeout_seconds=30,
        recorder=recorder,
        previous_history=previous,
    )

    assert result == "terminé"
    # Solo lo NUEVO se grabó: el user de la respuesta + assistant/tool/final del tramo.
    assert [m.role for m in recorder.recorded] == [
        Role.USER,
        Role.ASSISTANT,
        Role.TOOL,
        Role.ASSISTANT,
    ]
    assert recorder.recorded[0].content == "el formato A"
    # El espejo es el historial intacto (mismos objetos, mismo orden) + lo nuevo, sin repetidos.
    assert recorder.trace[: len(previous)] == previous
    assert recorder.trace[len(previous) :] == recorder.recorded
    assert len(recorder.trace) == len(previous) + len(recorder.recorded)


async def test_with_prior_history_llm_sees_full_history_on_first_call():
    previous = _paused_history()
    recorder = _RecorderFake()
    recorder.trace.extend(previous)
    llm = _make_llm("fin")
    uc = _uc_without_delay(llm=llm)

    await uc.execute(
        task="el formato A",
        system_prompt="p",
        max_iterations=5,
        timeout_seconds=30,
        recorder=recorder,
        previous_history=previous,
    )

    messages_to_llm = llm.complete.call_args.args[0]
    assert [m.content for m in messages_to_llm[:-1]] == [m.content for m in previous]
    assert messages_to_llm[-1].content == "el formato A"


async def test_recorder_with_trace_different_from_prior_history_fails_loudly():
    """Un recorder que no es el reabierto de ESTE historial contaminaría el transcript
    durable (seq repetidos o saltos): se corta ANTES de llamar al LLM ni grabar nada."""
    previous = _paused_history()
    recorder = _RecorderFake()  # trace vacío: no coincide con los 4 mensajes
    llm = _make_llm("no debería llamarse")
    uc = _uc_without_delay(llm=llm)

    with pytest.raises(ValueError, match="historial_previo"):
        await uc.execute(
            task="r",
            system_prompt="p",
            max_iterations=5,
            timeout_seconds=30,
            recorder=recorder,
            previous_history=previous,
        )

    llm.complete.assert_not_called()
    assert recorder.recorded == []
    assert recorder.trace == []


async def test_prior_history_without_recorder_does_not_trigger_guard():
    """Sin recorder no hay transcript que desalinear: el guard no aplica."""
    previous = _paused_history()
    llm = _make_llm("fin")
    uc = _uc_without_delay(llm=llm)

    result = await uc.execute(
        task="r", system_prompt="p", max_iterations=5, timeout_seconds=30, previous_history=previous
    )

    assert result == "fin"
    assert len(llm.complete.call_args.args[0]) == len(previous) + 1


async def test_empty_prior_history_behaves_as_without_history():
    recorder = _RecorderFake()
    uc = _uc_without_delay(llm=_llm_with_one_tool("terminé"))

    await uc.execute(
        task="t",
        system_prompt="p",
        max_iterations=5,
        timeout_seconds=30,
        recorder=recorder,
        previous_history=(),
    )

    assert [m.role for m in recorder.trace] == [
        Role.USER,
        Role.ASSISTANT,
        Role.TOOL,
        Role.ASSISTANT,
    ]
    assert recorder.trace == recorder.recorded


# ---------------------------------------------------------------------------
# REQ-OS-5 / REQ-DG-9 — lo que el hijo no puede usar tampoco se ejecuta
# ---------------------------------------------------------------------------


def _schema(name: str) -> dict:
    return {"type": "function", "function": {"name": name, "description": name}}


async def _run_calling(called: str, allowed: frozenset[str] | None) -> tuple[MagicMock, AsyncMock]:
    """Un hijo cuyo LLM nombra ``called`` y después cierra."""
    tools = _make_tools(schemas=[_schema("read_file"), _schema("shell_exec"), _schema("delegate")])
    tools.resolve_name.side_effect = lambda name: {"bash": "shell_exec"}.get(name, name)
    tools.unavailable_names.return_value = frozenset()
    call = {"id": "c1", "type": "function", "function": {"name": called, "arguments": "{}"}}
    llm = AsyncMock()
    llm.complete.side_effect = [
        LLMResponse(tool_calls=[call]),
        LLMResponse.of_text("listo"),
    ]
    cfg = OneShotSettings(
        agent_id="child", system_prompt="p", allowed_tools=allowed, request_delay_seconds=0
    )
    uc = _make_use_case(llm=llm, tools=tools, settings=cfg)
    assert (
        await uc.execute(task="t", system_prompt="p", max_iterations=5, timeout_seconds=30)
        == "listo"
    )
    return tools, llm


@pytest.mark.parametrize(
    ("called", "allowed"),
    [
        ("shell_exec", frozenset({"read_file"})),
        ("bash", frozenset({"read_file"})),
        ("read_file", frozenset()),
        ("delegate", None),
        ("delegate", frozenset({"delegate"})),
    ],
)
async def test_a_tool_outside_the_allow_list_is_not_executed(
    called: str, allowed: frozenset[str] | None
) -> None:
    """Ocultarla del schema no alcanza: el modelo la puede nombrar igual."""
    tools, llm = await _run_calling(called, allowed)

    tools.execute.assert_not_awaited()
    answer = llm.complete.await_args_list[1].args[0][-1]
    assert answer.role is Role.TOOL and answer.tool_ok is False
    assert called in answer.content


@pytest.mark.parametrize(
    ("called", "ran", "allowed"),
    [
        ("read_file", "read_file", frozenset({"read_file"})),
        ("shell_exec", "shell_exec", None),
        ("bash", "shell_exec", frozenset({"shell_exec"})),
    ],
)
async def test_an_allowed_tool_still_runs(
    called: str, ran: str, allowed: frozenset[str] | None
) -> None:
    tools, _ = await _run_calling(called, allowed)

    assert tools.execute.await_args_list[0].args[0] == ran
