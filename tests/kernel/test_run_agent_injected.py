"""``RunAgentUseCase.execute_injected``: turno con historial que manda el cliente.

El turno efímero del canal gateway: el historial vive en el dispositivo y viaja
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
from inaki.kernel.domain.inflight import InflightQueue
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ToolResult
from inaki.kernel.run_agent import RunAgentUseCase, InjectedTurn
from inaki.shared.channel_context import ChannelContext, TurnScope, current_turn_scope
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role

_IDENTITY = IdentityScope("user", "alberto")


@pytest.fixture
def root(tmp_path):
    from inaki.config.home import set_inaki_home

    home = tmp_path / ".inaki"
    (home / "users").mkdir(parents=True)
    (home / "mem").mkdir()
    set_inaki_home(home)
    yield home
    set_inaki_home(None)


def _uc(
    root, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, history, tools, **upd
):
    settings = build_run_agent_settings(agent_config)
    memory = settings.memory.model_copy(
        update={"digest_template": str(root / "mem" / "digest_{agent_id}_{channel}_{chat_id}.md")}
    )
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=history,
        tools=tools,
        settings=settings.model_copy(update={"memory": memory, **upd}),
    )


@pytest.fixture
def uc(
    root, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    return _uc(
        root,
        agent_config,
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    )


def _ctx() -> ChannelContext:
    return ChannelContext(channel_type="gateway", user_id="alberto", chat_id="eph-1")


async def _injected(uc: RunAgentUseCase, text: str = "hola", **kw) -> InjectedTurn:
    params: dict = {
        "history": [],
        "status": None,
        "user_input": text,
        "ctx": _ctx(),
        "channel": "gateway",
        "chat_id": "eph-1",
        "identity": _IDENTITY,
        "intermediate_sink": None,
        "is_operator": False,
    }
    params.update(kw)
    return await uc.execute_injected(**params)


def _tool_call(name: str = "web_search", call_id: str = "call_1") -> LLMResponse:
    return LLMResponse(
        text_blocks=["busco"],
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps({})},
            }
        ],
        raw="",
    )


# --- No toca history.db --------------------------------------------------------


async def test_does_not_read_or_write_history_db(uc, mock_history):
    result = await _injected(uc)

    assert result.response == "Respuesta de test"
    for method in (
        "load",
        "load_state",
        "append",
        "last_row_id",
        "save_state",
        "save_identity",
        "load_identity",
        "load_user_messages_since",
    ):
        getattr(mock_history, method).assert_not_awaited()


async def test_tool_loop_receives_queue_not_history_store(uc):
    tail = InflightQueue()
    seen: list[dict] = []

    async def spy_loop(*_a, **kw):
        seen.append(kw)
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=spy_loop):
        await _injected(uc, inflight=tail)

    assert seen[0]["history_store"] is None
    tail.enqueue(Message(role=Role.USER, content="en vuelo"))
    drained = await seen[0]["inflight"].pending()
    assert [m.content for m in drained] == ["en vuelo"]


async def test_publishes_scope_with_explicit_identity(uc):
    seen: list[TurnScope | None] = []

    async def spy_loop(*_a, **_kw):
        seen.append(current_turn_scope())
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=spy_loop):
        await _injected(uc)

    assert seen == [TurnScope("gateway", "eph-1", _IDENTITY)]


# --- Historial del cliente: entra validado y recortado -------------------------


async def test_client_history_reaches_llm(uc, mock_llm):
    history = [
        Message(role=Role.USER, content="me salió la ferritina en 18"),
        Message(role=Role.ASSISTANT, content="depende del rango"),
    ]
    await _injected(uc, text="¿y la hemoglobina?", history=history)

    sent = mock_llm.complete.await_args.args[0]
    assert [m.content for m in sent][:2] == ["me salió la ferritina en 18", "depende del rango"]
    assert sent[-1].content.endswith("¿y la hemoglobina?")


async def test_client_history_is_normalized(uc, mock_llm):
    """Un tool result huérfano del cliente no llega al provider (sería un 400)."""
    history = [
        Message(role=Role.TOOL, content="huérfano", tool_call_id="call_x"),
        Message(role=Role.USER, content="u1"),
    ]
    await _injected(uc, history=history)

    sent = mock_llm.complete.await_args.args[0]
    assert all(m.role != Role.TOOL for m in sent)


async def test_client_history_respects_per_conversation_window(
    root, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    uc = _uc(
        root,
        agent_config,
        mock_llm,
        mock_memory,
        mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
        history_max_messages=2,
    )
    history = [Message(role=Role.USER, content=f"u{i}") for i in range(5)]

    await _injected(uc, text="nuevo", history=history)

    sent = [m.content for m in mock_llm.complete.await_args.args[0]]
    assert "u2" not in sent
    assert any(c.endswith("u4") for c in sent)


# --- Mensajes nuevos que vuelven al cliente ------------------------------------


async def test_returns_user_and_final_assistant(uc):
    result = await _injected(uc, text="hola")

    assert [(m.role, m.content) for m in result.new_messages][-1] == (
        Role.ASSISTANT,
        "Respuesta de test",
    )
    assert result.new_messages[0].role == Role.USER
    assert result.new_messages[0].content.endswith("hola")


async def test_returns_turn_protocol_group(uc, mock_llm, mock_tools):
    mock_llm.complete = AsyncMock(side_effect=[_tool_call(), LLMResponse.of_text("encontré 3")])
    mock_tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="web_search", output="resultados", success=True)
    )

    result = await _injected(uc, text="buscá casas")

    roles = [m.role for m in result.new_messages]
    assert roles == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]
    assert result.new_messages[1].tool_calls
    assert result.new_messages[2].tool_call_id == "call_1"
    assert result.response == "encontré 3"


async def test_long_tool_result_returns_trimmed_and_without_ref(
    root, agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    """Misma vista que una persistente, pero sin prometer un ``tool_output`` que
    no existe: en un turno efímero el output completo no se guarda en ningún lado."""
    uc = _uc(
        root,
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

    result = await _injected(uc)

    tool_msg = next(m for m in result.new_messages if m.role == Role.TOOL)
    assert len(tool_msg.content) < 400
    assert "ref=" not in tool_msg.content
    assert "tool_output" not in tool_msg.content
    mock_history.append.assert_not_awaited()


async def test_in_flight_message_returns_in_its_position(uc, mock_llm, mock_tools):
    tail = InflightQueue()

    async def llm(messages, system_prompt, tools=None):  # noqa: ARG001
        if llm.n == 0:
            llm.n += 1
            tail.enqueue(Message(role=Role.USER, content="y que admita perros"))
            return _tool_call()
        return LLMResponse.of_text("tres casas con perros")

    llm.n = 0
    mock_llm.complete = AsyncMock(side_effect=llm)
    mock_tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="web_search", output="r", success=True)
    )

    result = await _injected(uc, text="buscá casas", inflight=tail)

    contents = [m.content for m in result.new_messages]
    assert contents.index("y que admita perros") > contents.index("r")
    assert contents[-1] == "tres casas con perros"


async def test_sticky_state_goes_and_returns_via_client(uc, mock_history):
    status = ConversationState(sticky_tools={"web_search": 2})

    result = await _injected(uc, status=status)

    assert isinstance(result.status, ConversationState)
    mock_history.load_state.assert_not_awaited()
    mock_history.save_state.assert_not_awaited()


async def test_uses_the_tracer_it_receives(uc):
    events: list[str] = []

    class _Tracer:
        def bind(self, **_ctx):
            return self

        def trace(self, event, **_fields):
            events.append(event)

    await _injected(uc, tracer=_Tracer())

    assert "turn.start" in events
    assert "turn.end" in events


# --- execute() no cambia --------------------------------------------------------


async def test_persistent_execute_stays_the_same(uc, mock_history):
    await uc.execute("hola", channel="telegram", chat_id="42")

    mock_history.load.assert_awaited()
    mock_history.append.assert_awaited()


# --- Sin rastro (T4) ------------------------------------------------------------


async def test_injected_turn_runs_without_trace(uc):
    seen: list[dict] = []

    async def spy_loop(*_a, **kw):
        seen.append(kw)
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=spy_loop):
        await _injected(uc)

    assert seen[0]["without_trace"] is True


async def test_persistent_turn_can_leave_trace(uc):
    seen: list[dict] = []

    async def spy_loop(*_a, **kw):
        seen.append(kw)
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=spy_loop):
        await uc.execute("hola", channel="telegram", chat_id="42")

    assert seen[0]["without_trace"] is False


async def test_in_ephemeral_turn_delegate_sync_is_not_executed(uc, mock_llm, mock_tools):
    """Regresión del verificador de T4: un hijo ``delegate(wait=True)`` corría con las
    tools del padre sin saber que el turno era efímero y podía escribir memoria."""
    from inaki.agents.delegation.delegate_tool import DelegateTool

    mock_tools.leaves_trace = lambda name, kwargs: (
        DelegateTool.__new__(DelegateTool).leaves_trace(kwargs) if name == "delegate" else False
    )
    mock_tools.operation_of = lambda name, kwargs: None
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

    result = await _injected(uc)

    mock_tools.execute.assert_not_awaited()
    rejection = next(m for m in result.new_messages if m.role == Role.TOOL)
    assert "SIN RASTRO" in rejection.content
