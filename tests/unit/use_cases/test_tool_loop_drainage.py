"""Tests de la drainage de history.db en el tool loop (in-flight-message-injection).

Verifica el comportamiento del feature ``in-flight-message-injection``:
- Los mensajes ``role=user`` que aparecen en ``history.db`` mientras el tool loop
  está corriendo se drenan en los checkpoints A (antes del llm.complete) y B
  (después del batch de tool_calls).
- El contador de iteraciones se resetea cuando hay drain no-vacío.
- Cuando no se pasa ``history_store`` y/o ``scope``, el loop corre en modo legacy.
"""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.history_port import IHistoryStore, PendingBatch
from inaki.kernel.ports.scope_registry_port import Scope
from inaki.kernel.ports.tool_port import ToolResult
from inaki.kernel._tool_loop import run_tool_loop
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.message import Message, Role

# ---------------------------------------------------------------------------
# Fake de IHistoryStore — solo load() es significativo; el resto son no-ops.
# ---------------------------------------------------------------------------


class _FakeHistoryStore(IHistoryStore):
    """Stub mínimo para tests del drainage.

    El test muta directamente ``self.messages`` para simular que un inbound
    adapter persistió un mensaje nuevo mientras el tool loop corre. El rowid
    sintético de cada mensaje es su índice + 1 (lista append-only).
    """

    def __init__(self, initial: list[Message] | None = None) -> None:
        self.messages: list[Message] = list(initial or [])

    async def load(
        self,
        agent_id: str,
        channel: str | None = None,
        chat_id: str | None = None,
        before_id: int | None = None,
    ) -> list[Message]:
        return list(self.messages)

    async def last_row_id(
        self,
        agent_id: str,
        channel: str = "",
        chat_id: str = "",
    ) -> int:
        return len(self.messages)

    async def retention_horizon(
        self,
        agent_id: str,
        channel: str | None = None,
        chat_id: str | None = None,
    ) -> datetime | None:
        return None

    async def load_user_messages_since(
        self,
        agent_id: str,
        after_id: int,
        channel: str = "",
        chat_id: str = "",
    ) -> tuple[int, list[Message]]:
        new = [
            (idx + 1, m)
            for idx, m in enumerate(self.messages)
            if idx + 1 > after_id and m.role == Role.USER
        ]
        if not new:
            return after_id, []
        return new[-1][0], [m for _, m in new]

    # Métodos no usados por el tool loop — stubs para satisfacer el ABC.
    async def take_waiting(self, *args, **kwargs) -> list[Message]:  # noqa: ARG002
        return []

    async def withdraw_queued(self, *args, **kwargs) -> list[tuple[int, str]] | None:  # noqa: ARG002
        return []

    async def enrich_queued(self, *args, **kwargs) -> bool:  # noqa: ARG002
        return False

    async def last_queued_id(self, *args, **kwargs) -> int:  # noqa: ARG002
        return 0

    async def append(self, *args, **kwargs) -> int | None:  # noqa: ARG002
        return None

    async def get_tool_output(self, *args, **kwargs) -> str | None:  # noqa: ARG002
        return None

    async def update_content(self, *args, **kwargs) -> bool:  # noqa: ARG002
        return False

    async def load_full(self, *args, **kwargs) -> list[Message]:  # noqa: ARG002
        return list(self.messages)

    async def load_page(self, *args, **kwargs) -> list[tuple[int, Message]]:  # noqa: ARG002
        return []

    async def search(self, *args, **kwargs) -> list[Message]:  # noqa: ARG002
        return list(self.messages)

    async def load_uninfused_by_identity(self, *args, **kwargs) -> list[PendingBatch]:  # noqa: ARG002
        return []

    async def mark_infused_ids(self, *args, **kwargs) -> int:  # noqa: ARG002
        return 0

    async def count_uninfused(self, *args, **kwargs) -> int:  # noqa: ARG002
        return 0

    async def trim(self, *args, **kwargs) -> None:  # noqa: ARG002
        return None

    async def clear(self, *args, **kwargs) -> None:  # noqa: ARG002
        return None

    async def load_page_after(self, *args, **kwargs) -> list[tuple[int, Message]]:  # noqa: ARG002
        return []

    async def find_client_message(
        self, agent_id: str, channel: str, chat_id: str, client_message_id: str
    ) -> int | None:
        return None

    async def message_roles(self, *args, **kwargs) -> dict:  # noqa: ARG002
        return {}

    async def is_user_message(self, *args, **kwargs) -> bool:  # noqa: ARG002
        return False

    async def delete_message(self, *args, **kwargs) -> None:  # noqa: ARG002
        return None

    async def delete_from(self, *args, **kwargs) -> int:  # noqa: ARG002
        return 0

    async def load_state(self, *args, **kwargs) -> ConversationState:  # noqa: ARG002
        return ConversationState(sticky_skills={}, sticky_tools={})

    async def save_state(self, *args, **kwargs) -> None:  # noqa: ARG002
        return None

    async def load_identity(self, *args, **kwargs) -> None:  # noqa: ARG002
        return None

    async def save_identity(self, *args, **kwargs) -> None:  # noqa: ARG002
        return None

    async def load_instructions(self, *args, **kwargs) -> str:  # noqa: ARG002
        return ""

    async def save_instructions(self, *args, **kwargs) -> None:  # noqa: ARG002
        return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _tool_call_response(tool_name: str = "search") -> LLMResponse:
    return LLMResponse(
        text_blocks=[],
        tool_calls=[
            {
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps({}),
                }
            }
        ],
        raw="",
    )


def _make_tools(success: bool = True) -> AsyncMock:
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)  # sin tools privilegiadas
    tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="search", output="resultado", success=success)
    )
    return tools


_SCOPE: Scope = ("agent1", "telegram", "chat1")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_drained_message_is_visible_to_llm_in_next_iteration():
    """Escenario Paris: M2 aparece en history durante iter 1; iter 2 lo ve."""
    initial_msg = Message(role=Role.USER, content="estudio mercado peluquería")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0
    seen_paris_in_iter_2 = False

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count, seen_paris_in_iter_2
        call_count += 1
        if call_count == 1:
            # Durante iter 1, simulamos que el inbound adapter persistió un
            # mensaje nuevo en history (como haría el branch busy).
            history.messages.append(Message(role=Role.USER, content="incluí Paris"))
            return _tool_call_response()
        # iter 2: checkpoint A drenó "incluí Paris" antes de esta llamada.
        seen_paris_in_iter_2 = any(m.content == "incluí Paris" for m in messages)
        return LLMResponse.of_text("Listo, estudio incluye Paris")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
    )

    assert result == "Listo, estudio incluye Paris"
    assert seen_paris_in_iter_2, "iter 2 debía ver 'incluí Paris' en working_messages"


async def test_counter_resets_when_drain_returns_messages():
    """Con max_iterations=2 y un push en iter 2, deben caber al menos 2 iteraciones más."""
    initial_msg = Message(role=Role.USER, content="primera tarea")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _tool_call_response()
        if call_count == 2:
            # Después del batch de iter 2, simulamos el push del usuario.
            # checkpoint B lo drena → iteration vuelve a 0.
            history.messages.append(Message(role=Role.USER, content="ahora hacé otra cosa"))
            return _tool_call_response()
        # Sin reset, llamar 3+ veces sería imposible con max_iterations=2.
        # Si llegamos acá, el reset funcionó.
        return LLMResponse.of_text("ok hecho")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=2,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
    )

    assert result == "ok hecho"
    # 3 llamadas demuestra que con max=2 el reset permitió la tercera.
    assert call_count == 3


async def test_reset_cap_bounds_turn_under_infinite_pushes():
    """Un usuario que empuja un mensaje en CADA iteración no puede alargar el
    turno indefinidamente: tras ``_MAX_INFLIGHT_ITER_RESETS`` resets, el
    contador avanza y el loop termina (bug reportado: 6 pokes → ~8.5 min).

    Con max_iterations=1 y cap=3: el drain resetea 3 veces (llamadas 1-3) y en
    la 4ª ya no resetea → el loop corta y lanza ToolLoopMaxIterationsError.
    """
    from inaki.kernel._tool_loop import _MAX_INFLIGHT_ITER_RESETS

    initial_msg = Message(role=Role.USER, content="tarea")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        # El usuario empuja un mensaje nuevo en cada llamada → checkpoint B
        # siempre drena algo. Con texto no vacío evitamos la llamada fallback.
        history.messages.append(Message(role=Role.USER, content=f"poke {call_count}"))
        return LLMResponse(
            text_blocks=["sigo trabajando"],
            tool_calls=[{"function": {"name": "search", "arguments": "{}"}}],
            raw="",
        )

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    with pytest.raises(ToolLoopMaxIterationsError):
        await run_tool_loop(
            llm=llm,
            tools=_make_tools(),
            messages=[initial_msg],
            system_prompt="x",
            tool_schemas=[],
            max_iterations=1,
            circuit_breaker_threshold=99,  # sin circuit breaker (tool success)
            agent_id="agent1",
            history_store=history,
            scope=_SCOPE,
        )

    # Exactamente cap+1 llamadas: cap resets + la que ya no resetea y corta.
    assert call_count == _MAX_INFLIGHT_ITER_RESETS + 1


async def test_empty_drain_does_not_reset_counter():
    """Sin pushes nuevos, el loop respeta max_iterations exactamente como antes."""
    initial_msg = Message(role=Role.USER, content="hola")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        return (
            _tool_call_response()
        )  # SIEMPRE devuelve tool_calls → loop nunca termina por respuesta final

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    try:
        await run_tool_loop(
            llm=llm,
            tools=_make_tools(),
            messages=[initial_msg],
            system_prompt="x",
            tool_schemas=[],
            max_iterations=3,
            circuit_breaker_threshold=10,
            agent_id="agent1",
            history_store=history,
            scope=_SCOPE,
        )
        assert False, "Debería haber alcanzado max_iterations"
    except ToolLoopMaxIterationsError:
        pass

    # 3 iteraciones LLM + 1 fallback call sin tools (recuperación de last_text vacío).
    assert call_count == 4


async def test_backward_compat_no_history_store():
    """Sin history_store, el loop corre como antes (sin drainage)."""
    initial_msg = Message(role=Role.USER, content="hola")

    llm = AsyncMock()
    llm.complete = AsyncMock(return_value=LLMResponse.of_text("respuesta"))
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        # SIN history_store ni scope — modo legacy.
    )

    assert result == "respuesta"
    assert llm.complete.await_count == 1


async def test_backward_compat_scope_without_history():
    """Pasar scope sin history_store NO debe activar drainage (defensive)."""
    initial_msg = Message(role=Role.USER, content="hola")

    llm = AsyncMock()
    llm.complete = AsyncMock(return_value=LLMResponse.of_text("respuesta"))
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=None,
        scope=_SCOPE,
    )

    assert result == "respuesta"


async def test_drained_messages_are_not_re_drained():
    """Un mensaje drenado en checkpoint A NO se re-drena en checkpoint B de la misma iteración."""
    initial_msg = Message(role=Role.USER, content="hola")
    history = _FakeHistoryStore(initial=[initial_msg])
    # Simulamos que ya había un mensaje pending ANTES de iniciar el loop
    # (debería drenarse en checkpoint A de iter 1, pero el initial_user_count
    # ya lo cuenta — así que NO se drena).
    history.messages.append(Message(role=Role.USER, content="ya estaba"))

    call_count = 0
    seen_messages_in_iter_2: list[Message] = []

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return _tool_call_response()
        seen_messages_in_iter_2.extend(messages)
        return LLMResponse.of_text("fin")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    # IMPORTANTE: messages contiene los DOS user-msgs porque ambos estaban en
    # history al iniciar el loop. initial_user_count = 2. Cualquier otro
    # role=user en history posterior se drenaría — pero acá no hay.
    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg, history.messages[1]],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
    )

    assert result == "fin"
    # Solo deberían estar los 2 mensajes iniciales como role=user — sin duplicados.
    user_contents = [m.content for m in seen_messages_in_iter_2 if m.role == Role.USER]
    assert user_contents.count("hola") == 1
    assert user_contents.count("ya estaba") == 1


async def test_cursor_respects_coalesce_without_duplicating():
    """Escenario history-derived (flush de grupo) con coalesce: la DB tiene 3
    user-msgs [u1, u2, u3] fusionados en un solo bloque para el LLM. Con el
    cursor por rowid (bootstrap = MAX(id) = 3), NINGUNO se re-drena — el viejo
    conteo sobre messages coalesced reinyectaba u2/u3 como "historial clonado".
    """
    u1 = Message(role=Role.USER, content="u1")
    u2 = Message(role=Role.USER, content="u2")
    u3 = Message(role=Role.USER, content="u3")
    history = _FakeHistoryStore(initial=[u1, u2, u3])
    coalesced = Message(role=Role.USER, content="u1\nu2\nu3")

    seen_user_msgs: list[str] = []

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        seen_user_msgs.extend(m.content for m in messages if m.role == Role.USER)
        return LLMResponse.of_text("ok")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[coalesced],  # lo que ve el LLM tras coalesce
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
    )

    # El LLM solo debería ver el bloque coalesced — sin re-inyecciones de u2/u3.
    assert seen_user_msgs == ["u1\nu2\nu3"]


async def test_cursor_drains_new_msg_post_coalesce():
    """Con coalesce + cursor, los mensajes GENUINAMENTE nuevos siguen drenándose."""
    u1 = Message(role=Role.USER, content="u1")
    u2 = Message(role=Role.USER, content="u2")
    history = _FakeHistoryStore(initial=[u1, u2])
    coalesced = Message(role=Role.USER, content="u1\nu2")

    call_count = 0
    seen_messages_iter_2: list[str] = []

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Durante iter 1, llega un mensaje genuinamente nuevo.
            history.messages.append(Message(role=Role.USER, content="cancela todo"))
            return _tool_call_response()
        # iter 2: checkpoint A drenó "cancela todo".
        seen_messages_iter_2.extend(m.content for m in messages if m.role == Role.USER)
        return LLMResponse.of_text("entendido, cancelado")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[coalesced],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
        history_cursor=2,  # el caller pasa el baseline exacto (2 filas en DB)
    )

    assert result == "entendido, cancelado"
    # iter 2 ve el bloque coalesced ORIGINAL + el nuevo drenado, sin duplicar u1/u2.
    assert seen_messages_iter_2 == ["u1\nu2", "cancela todo"]


async def test_cursor_immune_to_full_max_messages_window():
    """Regresión del bug "para" (2026-07-12): con la ventana `max_messages`
    LLENA, un mensaje user nuevo expulsa una fila user vieja del borde y el
    CONTEO de users sobre load() no crece → el drain viejo quedaba ciego y el
    mensaje jamás llegaba al LLM. El cursor por rowid lo ve SIEMPRE.

    Simulación: el fake ventanea load() a las últimas 4 filas. La fila que sale
    al entrar "para" es role=user → user-count constante. El drain por cursor
    debe drenar "para" igual.
    """

    class _WindowedFake(_FakeHistoryStore):
        _WINDOW = 4

        async def load(self, agent_id, channel=None, chat_id=None):  # noqa: ARG002
            return list(self.messages[-self._WINDOW :])

    # Ventana llena: [u_old, a1, u_prev, a2] — el próximo append expulsa u_old.
    history = _WindowedFake(
        initial=[
            Message(role=Role.USER, content="u_old"),
            Message(role=Role.ASSISTANT, content="a1"),
            Message(role=Role.USER, content="u_prev"),
            Message(role=Role.ASSISTANT, content="a2"),
        ]
    )

    call_count = 0
    seen_for = False

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count, seen_for
        call_count += 1
        if call_count == 1:
            history.messages.append(Message(role=Role.USER, content="para"))
            return _tool_call_response()
        seen_for = any(m.content == "para" for m in messages if m.role == Role.USER)
        return LLMResponse.of_text("ok, paro")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=list(history.messages),
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
    )

    assert result == "ok, paro"
    assert seen_for, "el 'para' debía llegar al LLM aunque la ventana no crezca"


async def test_drain_at_checkpoint_b_after_tools():
    """Push DURANTE la ejecución de tools (entre LLM call y checkpoint B) se drena en B."""
    initial_msg = Message(role=Role.USER, content="hola")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0
    seen_paris_in_iter_2 = False

    # Tools mock con side_effect que simula el push DURANTE la ejecución de la tool.
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)  # sin tools privilegiadas

    async def tools_exec(tool_name, args, *, operator):  # noqa: ARG001
        # Simula que mientras la tool corre (segundos), el inbound persistió un msg.
        history.messages.append(Message(role=Role.USER, content="incluí Paris"))
        return ToolResult(tool_name=tool_name, output="ok", success=True)

    tools.execute = AsyncMock(side_effect=tools_exec)

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count, seen_paris_in_iter_2
        call_count += 1
        if call_count == 1:
            return _tool_call_response()
        seen_paris_in_iter_2 = any(m.content == "incluí Paris" for m in messages)
        return LLMResponse.of_text("hecho")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
    )

    assert result == "hecho"
    # Importante: el mensaje "incluí Paris" llegó DURANTE la ejecución de la tool
    # de iter 1 — checkpoint B (después del batch) o checkpoint A de iter 2 lo verá.
    assert seen_paris_in_iter_2


# ---------------------------------------------------------------------------
# Checkpoint C — drain antes de devolver la respuesta final
# ---------------------------------------------------------------------------


def _schema(name: str) -> dict:
    return {"type": "function", "function": {"name": name, "description": "", "parameters": {}}}


async def test_checkpoint_c_absorbs_message_arrived_during_final_response():
    """Un mensaje que aterriza mientras el LLM compone la respuesta final NO se pierde.

    Antes del checkpoint C esto era el bug del "ACK que miente": el usuario
    recibía "lo incorporo a lo que estoy haciendo", nadie lo drenaba, y el
    mensaje dormía en history.db hasta el próximo turno.
    """
    initial_msg = Message(role=Role.USER, content="hacé X")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0
    saw_correction = False
    saw_draft = False

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count, saw_correction, saw_draft
        call_count += 1
        if call_count == 1:
            # El usuario escribe MIENTRAS se genera esta respuesta "final".
            history.messages.append(Message(role=Role.USER, content="esperá, mejor Y"))
            return LLMResponse.of_text("Listo: X resuelto")
        saw_correction = any(m.content == "esperá, mejor Y" for m in messages)
        saw_draft = any(m.content == "Listo: X resuelto" for m in messages)
        return LLMResponse.of_text("Listo: Y resuelto")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
    )

    assert result == "Listo: Y resuelto", "la respuesta final debe contemplar la corrección"
    assert saw_correction, "el LLM debía ver el mensaje in-flight"
    assert saw_draft, "el borrador queda en working_messages: el LLM no pierde su trabajo"


async def test_checkpoint_c_without_drain_returns_as_always():
    """Regresión: sin mensajes nuevos, el checkpoint C es transparente."""
    initial_msg = Message(role=Role.USER, content="hacé X")
    history = _FakeHistoryStore(initial=[initial_msg])

    llm = AsyncMock()
    llm.complete = AsyncMock(return_value=LLMResponse.of_text("Listo"))
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
    )

    assert result == "Listo"
    assert llm.complete.await_count == 1


async def test_checkpoint_c_draft_not_emitted_or_persisted():
    """El borrador descartado no llega al canal ni a history: el usuario nunca lo vio.

    Misma regla que ``__SKIP__``: no entregado ⇒ no persistido.
    """
    initial_msg = Message(role=Role.USER, content="hacé X")
    history = _FakeHistoryStore(initial=[initial_msg])
    persisted: list[Message] = []

    async def _persist(msg: Message) -> None:
        persisted.append(msg)

    call_count = 0

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            history.messages.append(Message(role=Role.USER, content="esperá"))
            return LLMResponse.of_text("BORRADOR-DESCARTADO")
        return LLMResponse.of_text("final")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    sink = AsyncMock()
    trace: list[Message] = []

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        intermediate_sink=sink,
        history_store=history,
        scope=_SCOPE,
        tool_trace=trace,
        persist_message=_persist,
    )

    assert result == "final"
    emitted_items = [c.args[0] for c in sink.emit.await_args_list]
    assert "BORRADOR-DESCARTADO" not in emitted_items, "el borrador no se emite al canal"
    assert all("BORRADOR-DESCARTADO" not in m.content for m in persisted)
    assert all("BORRADOR-DESCARTADO" not in m.content for m in trace)


async def test_checkpoint_c_terminates_even_if_user_types_nonstop():
    """Guard anti-loop-infinito: pasado el tope de resets, el contador avanza.

    Sin esto, un usuario que escribe en cada respuesta mantiene el turno vivo
    para siempre — el checkpoint C reentraría al loop en cada vuelta.
    """
    initial_msg = Message(role=Role.USER, content="hacé X")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        history.messages.append(Message(role=Role.USER, content=f"y ahora {call_count}"))
        return LLMResponse.of_text(f"respuesta {call_count}")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    with pytest.raises(ToolLoopMaxIterationsError):
        await run_tool_loop(
            llm=llm,
            tools=_make_tools(),
            messages=[initial_msg],
            system_prompt="x",
            tool_schemas=[],
            max_iterations=2,
            circuit_breaker_threshold=3,
            agent_id="agent1",
            history_store=history,
            scope=_SCOPE,
        )

    # 3 resets + max_iterations=2 acota el turno. El número exacto importa menos
    # que la cota: sin el guard esto no terminaría nunca.
    assert call_count <= 8, f"el turno no está acotado: {call_count} llamadas al LLM"


# ---------------------------------------------------------------------------
# Re-routing de tools sobre lo drenado
# ---------------------------------------------------------------------------


async def test_reroute_unions_new_schemas_without_removing_old():
    """Un in-flight que cambia de tema trae sus tools; las del tema viejo quedan.

    Nunca se reemplaza el set: el turno tiene trabajo en vuelo con las viejas.
    """
    initial_msg = Message(role=Role.USER, content="hacé X")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0
    tools_seen: list[str] = []

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            history.messages.append(Message(role=Role.USER, content="che, agendame una tarea"))
            return _tool_call_response()
        tools_seen.extend(s["function"]["name"] for s in (tools or []))
        return LLMResponse.of_text("hecho")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    async def _reroute(text: str) -> list[dict]:
        assert "agendame" in text
        return [_schema("scheduler")]

    await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[_schema("search")],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
        reroute_tools=_reroute,
        reroute_max_extra_tools=5,
    )

    assert "scheduler" in tools_seen, "la tool del tema nuevo debía hacerse visible"
    assert "search" in tools_seen, "las tools del tema viejo NO se sacan"


async def test_reroute_respects_extra_tools_ceiling():
    """El set visible no puede crecer sin límite: degrada la selección del LLM."""
    initial_msg = Message(role=Role.USER, content="hacé X")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0
    tools_seen: list[str] = []

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            history.messages.append(Message(role=Role.USER, content="cambio total de tema"))
            return _tool_call_response()
        tools_seen.extend(s["function"]["name"] for s in (tools or []))
        return LLMResponse.of_text("hecho")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    async def _reroute(text: str) -> list[dict]:  # noqa: ARG001
        return [_schema("t1"), _schema("t2"), _schema("t3")]

    await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[_schema("search")],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
        reroute_tools=_reroute,
        reroute_max_extra_tools=2,
    )

    assert "t1" in tools_seen and "t2" in tools_seen
    assert "t3" not in tools_seen, "el tercer schema excede el techo"


async def test_failing_reroute_does_not_kill_turn():
    """Perder el turno entero sería peor que perder las tools nuevas."""
    initial_msg = Message(role=Role.USER, content="hacé X")
    history = _FakeHistoryStore(initial=[initial_msg])

    call_count = 0

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            history.messages.append(Message(role=Role.USER, content="cambio de tema largo acá"))
            return _tool_call_response()
        return LLMResponse.of_text("hecho igual")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    async def _reroute(text: str) -> list[dict]:  # noqa: ARG001
        raise RuntimeError("embedder caído")

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[_schema("search")],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=history,
        scope=_SCOPE,
        reroute_tools=_reroute,
        reroute_max_extra_tools=5,
    )

    assert result == "hecho igual"


# ---------------------------------------------------------------------------
# IInflightSource — fuente de drain inyectable (turno efímero, sin history.db)
# ---------------------------------------------------------------------------


async def test_in_memory_inflight_drains_without_history_store():
    """Un turno que no toca history.db (efímero) drena mensajes en vuelo desde
    una cola en memoria, en los mismos checkpoints que la fuente persistida."""
    from inaki.kernel.domain.inflight import InflightQueue

    initial_msg = Message(role=Role.USER, content="buscá casas")
    tail = InflightQueue()
    call_count = 0
    seen_in_iter_2 = False

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count, seen_in_iter_2
        call_count += 1
        if call_count == 1:
            tail.enqueue(Message(role=Role.USER, content="y que admita perros"))
            return _tool_call_response()
        seen_in_iter_2 = any(m.content == "y que admita perros" for m in messages)
        return LLMResponse.of_text("listo")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[initial_msg],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        inflight=tail,
    )

    assert result == "listo"
    assert seen_in_iter_2
    assert await tail.pending() == []  # drenar vacía la cola


async def test_in_memory_inflight_respects_checkpoint_c():
    """Un mensaje que llega mientras el LLM genera la respuesta final no se
    pierde: el checkpoint C lo drena y la respuesta deja de ser final."""
    from inaki.kernel.domain.inflight import InflightQueue

    tail = InflightQueue()
    call_count = 0

    async def llm_complete(messages, system_prompt, tools=None):  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            tail.enqueue(Message(role=Role.USER, content="esperá, una cosa más"))
            return LLMResponse.of_text("borrador")
        return LLMResponse.of_text("final con la cosa más")

    llm = AsyncMock()
    llm.complete = AsyncMock(side_effect=llm_complete)
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[Message(role=Role.USER, content="hola")],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        inflight=tail,
    )

    assert result == "final con la cosa más"
    assert call_count == 2


async def test_inflight_and_history_store_together_is_error():
    """Dos fuentes de drain a la vez es ambiguo: el loop lo rechaza."""
    from inaki.kernel.domain.inflight import InflightQueue

    llm = AsyncMock()
    llm.complete = AsyncMock(return_value=LLMResponse.of_text("x"))
    llm.thinking_active = False

    with pytest.raises(ValueError, match="inflight"):
        await run_tool_loop(
            llm=llm,
            tools=_make_tools(),
            messages=[Message(role=Role.USER, content="hola")],
            system_prompt="x",
            tool_schemas=[],
            max_iterations=5,
            circuit_breaker_threshold=3,
            agent_id="agent1",
            history_store=_FakeHistoryStore(),
            scope=_SCOPE,
            inflight=InflightQueue(),
        )


async def test_history_store_without_scope_does_not_touch_store():
    """Sin scope no hay drain: el loop no consulta el store ni bootstrapea."""
    store = MagicMock(spec=IHistoryStore)
    llm = AsyncMock()
    llm.complete = AsyncMock(return_value=LLMResponse.of_text("ok"))
    llm.thinking_active = False

    result = await run_tool_loop(
        llm=llm,
        tools=_make_tools(),
        messages=[Message(role=Role.USER, content="hola")],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="agent1",
        history_store=store,
        scope=None,
    )

    assert result == "ok"
    assert store.mock_calls == []
