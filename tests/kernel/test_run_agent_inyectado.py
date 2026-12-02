"""``RunAgentUseCase.execute_inyectado``: turno con historial que manda el cliente.

El turno efímero del canal Android: el historial vive en el dispositivo y viaja
en cada turno. El servidor corre el MISMO turno (digest, routing, tool loop) pero
nunca toca ``history.db`` y devuelve los mensajes nuevos para que el cliente los
guarde.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.inflight import ColaInflight
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ToolResult
from inaki.kernel.run_agent import RunAgentUseCase, TurnoInyectado
from inaki.shared.channel_context import ChannelContext, TurnScope, current_turn_scope
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role

_IDENTIDAD = IdentityScope("user", "alberto")


@pytest.fixture
def raiz(tmp_path):
    from inaki.config.home import set_inaki_home

    home = tmp_path / ".inaki"
    (home / "users").mkdir(parents=True)
    (home / "mem").mkdir()
    set_inaki_home(home)
    yield home
    set_inaki_home(None)


def _uc(
    raiz, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, history, tools, **upd
):
    settings = build_run_agent_settings(agent_config)
    memoria = settings.memory.model_copy(
        update={"digest_template": str(raiz / "mem" / "digest_{agent_id}_{channel}_{chat_id}.md")}
    )
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=history,
        tools=tools,
        settings=settings.model_copy(update={"memory": memoria, **upd}),
    )


@pytest.fixture
def uc(
    raiz, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    return _uc(
        raiz,
        agent_config,
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    )


def _ctx() -> ChannelContext:
    return ChannelContext(channel_type="android", user_id="alberto", chat_id="eph-1")


async def _inyectado(uc: RunAgentUseCase, texto: str = "hola", **kw) -> TurnoInyectado:
    params: dict = {
        "historial": [],
        "estado": None,
        "user_input": texto,
        "ctx": _ctx(),
        "channel": "android",
        "chat_id": "eph-1",
        "identidad": _IDENTIDAD,
        "intermediate_sink": None,
        "es_operador": False,
    }
    params.update(kw)
    return await uc.execute_inyectado(**params)


def _tool_call(nombre: str = "web_search", call_id: str = "call_1") -> LLMResponse:
    return LLMResponse(
        text_blocks=["busco"],
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": nombre, "arguments": json.dumps({})},
            }
        ],
        raw="",
    )


# --- No toca history.db --------------------------------------------------------


async def test_no_lee_ni_escribe_history_db(uc, mock_history):
    resultado = await _inyectado(uc)

    assert resultado.respuesta == "Respuesta de test"
    for metodo in (
        "load",
        "load_state",
        "append",
        "last_row_id",
        "save_state",
        "save_identity",
        "load_identity",
        "load_user_messages_since",
    ):
        getattr(mock_history, metodo).assert_not_awaited()


async def test_el_tool_loop_no_recibe_history_store_sino_la_cola(uc):
    cola = ColaInflight()
    visto: list[dict] = []

    async def loop_espia(*_a, **kw):
        visto.append(kw)
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=loop_espia):
        await _inyectado(uc, inflight=cola)

    assert visto[0]["history_store"] is None
    cola.encolar(Message(role=Role.USER, content="en vuelo"))
    drenados = await visto[0]["inflight"].pendientes()
    assert [m.content for m in drenados] == ["en vuelo"]


async def test_publica_el_scope_con_la_identidad_explicita(uc):
    vistos: list[TurnScope | None] = []

    async def loop_espia(*_a, **_kw):
        vistos.append(current_turn_scope())
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=loop_espia):
        await _inyectado(uc)

    assert vistos == [TurnScope("android", "eph-1", _IDENTIDAD)]


# --- Historial del cliente: entra validado y recortado -------------------------


async def test_el_historial_del_cliente_llega_al_llm(uc, mock_llm):
    historial = [
        Message(role=Role.USER, content="me salió la ferritina en 18"),
        Message(role=Role.ASSISTANT, content="depende del rango"),
    ]
    await _inyectado(uc, texto="¿y la hemoglobina?", historial=historial)

    enviados = mock_llm.complete.await_args.args[0]
    assert [m.content for m in enviados][:2] == ["me salió la ferritina en 18", "depende del rango"]
    assert enviados[-1].content.endswith("¿y la hemoglobina?")


async def test_el_historial_del_cliente_se_normaliza(uc, mock_llm):
    """Un tool result huérfano del cliente no llega al provider (sería un 400)."""
    historial = [
        Message(role=Role.TOOL, content="huérfano", tool_call_id="call_x"),
        Message(role=Role.USER, content="u1"),
    ]
    await _inyectado(uc, historial=historial)

    enviados = mock_llm.complete.await_args.args[0]
    assert all(m.role != Role.TOOL for m in enviados)


async def test_el_historial_del_cliente_respeta_la_ventana_por_conversacion(
    raiz, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    uc = _uc(
        raiz,
        agent_config,
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
        historial_max_mensajes=2,
    )
    historial = [Message(role=Role.USER, content=f"u{i}") for i in range(5)]

    await _inyectado(uc, texto="nuevo", historial=historial)

    enviados = [m.content for m in mock_llm.complete.await_args.args[0]]
    assert "u2" not in enviados
    assert any(c.endswith("u4") for c in enviados)


# --- Mensajes nuevos que vuelven al cliente ------------------------------------


async def test_devuelve_user_y_assistant_final(uc):
    resultado = await _inyectado(uc, texto="hola")

    assert [(m.role, m.content) for m in resultado.mensajes_nuevos][-1] == (
        Role.ASSISTANT,
        "Respuesta de test",
    )
    assert resultado.mensajes_nuevos[0].role == Role.USER
    assert resultado.mensajes_nuevos[0].content.endswith("hola")


async def test_devuelve_el_grupo_protocolar_del_turno(uc, mock_llm, mock_tools):
    mock_llm.complete = AsyncMock(side_effect=[_tool_call(), LLMResponse.of_text("encontré 3")])
    mock_tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="web_search", output="resultados", success=True)
    )

    resultado = await _inyectado(uc, texto="buscá casas")

    roles = [m.role for m in resultado.mensajes_nuevos]
    assert roles == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]
    assert resultado.mensajes_nuevos[1].tool_calls
    assert resultado.mensajes_nuevos[2].tool_call_id == "call_1"
    assert resultado.respuesta == "encontré 3"


async def test_un_tool_result_largo_vuelve_recortado_y_sin_ref(
    raiz, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """Misma vista que una persistente, pero sin prometer un ``tool_output`` que
    no existe: en un turno efímero el output completo no se guarda en ningún lado."""
    uc = _uc(
        raiz,
        agent_config,
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
        persist_tool_result_max_chars=100,
    )
    mock_llm.complete = AsyncMock(side_effect=[_tool_call(), LLMResponse.of_text("listo")])
    mock_tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="web_search", output="x" * 1000, success=True)
    )

    resultado = await _inyectado(uc)

    tool_msg = next(m for m in resultado.mensajes_nuevos if m.role == Role.TOOL)
    assert len(tool_msg.content) < 400
    assert "ref=" not in tool_msg.content
    assert "tool_output" not in tool_msg.content
    mock_history.append.assert_not_awaited()


async def test_un_mensaje_en_vuelo_vuelve_en_su_posicion(uc, mock_llm, mock_tools):
    cola = ColaInflight()

    async def llm(messages, system_prompt, tools=None):  # noqa: ARG001
        if llm.n == 0:
            llm.n += 1
            cola.encolar(Message(role=Role.USER, content="y que admita perros"))
            return _tool_call()
        return LLMResponse.of_text("tres casas con perros")

    llm.n = 0
    mock_llm.complete = AsyncMock(side_effect=llm)
    mock_tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="web_search", output="r", success=True)
    )

    resultado = await _inyectado(uc, texto="buscá casas", inflight=cola)

    contenidos = [m.content for m in resultado.mensajes_nuevos]
    assert contenidos.index("y que admita perros") > contenidos.index("r")
    assert contenidos[-1] == "tres casas con perros"


async def test_el_estado_sticky_va_y_vuelve_por_el_cliente(uc, mock_history):
    estado = ConversationState(sticky_tools={"web_search": 2})

    resultado = await _inyectado(uc, estado=estado)

    assert isinstance(resultado.estado, ConversationState)
    mock_history.load_state.assert_not_awaited()
    mock_history.save_state.assert_not_awaited()


async def test_usa_el_tracer_que_recibe(uc):
    eventos: list[str] = []

    class _Tracer:
        def bind(self, **_ctx):
            return self

        def trace(self, evento, **_campos):
            eventos.append(evento)

    await _inyectado(uc, tracer=_Tracer())

    assert "turn.start" in eventos
    assert "turn.end" in eventos


# --- execute() no cambia --------------------------------------------------------


async def test_execute_persistente_sigue_igual(uc, mock_history):
    await uc.execute("hola", channel="telegram", chat_id="42")

    mock_history.load.assert_awaited()
    mock_history.append.assert_awaited()


# --- Sin rastro (T4) ------------------------------------------------------------


async def test_el_turno_inyectado_corre_sin_rastro(uc):
    visto: list[dict] = []

    async def loop_espia(*_a, **kw):
        visto.append(kw)
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=loop_espia):
        await _inyectado(uc)

    assert visto[0]["sin_rastro"] is True


async def test_el_turno_persistente_puede_dejar_rastro(uc):
    visto: list[dict] = []

    async def loop_espia(*_a, **kw):
        visto.append(kw)
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=loop_espia):
        await uc.execute("hola", channel="telegram", chat_id="42")

    assert visto[0]["sin_rastro"] is False


async def test_en_un_turno_efimero_delegate_sync_no_se_ejecuta(uc, mock_llm, mock_tools):
    """Regresión del verificador de T4: un hijo ``delegate(wait=True)`` corría con las
    tools del padre sin saber que el turno era efímero y podía escribir memoria."""
    from inaki.agents.delegation.delegate_tool import DelegateTool

    mock_tools.leaves_trace = lambda nombre, kwargs: (
        DelegateTool.__new__(DelegateTool).leaves_trace(kwargs) if nombre == "delegate" else False
    )
    mock_tools.operation_of = lambda nombre, kwargs: None
    mock_tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="delegate", output="hecho", success=True)
    )
    mock_llm.complete = AsyncMock(
        side_effect=[
            LLMResponse(
                text_blocks=[],
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "delegate",
                            "arguments": json.dumps(
                                {"agent_id": "dev", "task": "guardá esto en memoria", "wait": True}
                            ),
                        },
                    }
                ],
                raw="",
            ),
            LLMResponse.of_text("no puedo delegar acá"),
        ]
    )

    resultado = await _inyectado(uc)

    mock_tools.execute.assert_not_awaited()
    rechazo = next(m for m in resultado.mensajes_nuevos if m.role == Role.TOOL)
    assert "SIN RASTRO" in rechazo.content
