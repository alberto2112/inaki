"""Tests unitarios para SQLiteHistoryStore."""

import asyncio
import sqlite3
from datetime import datetime, timezone

import pytest

from inaki.kernel.domain.conversation_state import ConversationState
from inaki.memory.adapters.sqlite_history_store import (
    HistoryStoreSettings,
    SQLiteHistoryStore,
)
from inaki.shared.message import Message, Role


@pytest.fixture
def history_store(tmp_path):
    cfg = HistoryStoreSettings(db_filename=str(tmp_path / "test_history.db"))
    return SQLiteHistoryStore(cfg)


@pytest.fixture
def history_store_limited(tmp_path):
    cfg = HistoryStoreSettings(
        db_filename=str(tmp_path / "test_history_limited.db"),
        max_messages=3,
    )
    return SQLiteHistoryStore(cfg)


# SC-01
async def test_append_user_with_timestamp(history_store):
    ts = datetime(2026, 4, 9, 15, 30, 0, tzinfo=timezone.utc)
    msg = Message(role=Role.USER, content="Hola", timestamp=ts)
    await history_store.append("agent1", msg)

    messages = await history_store.load("agent1")
    assert len(messages) == 1
    assert messages[0].role == Role.USER
    assert messages[0].content == "Hola"
    assert messages[0].timestamp is not None
    assert messages[0].timestamp.year == 2026
    assert messages[0].timestamp.month == 4


# SC-02
async def test_append_without_timestamp_assigns_utc_now(history_store):
    msg = Message(role=Role.ASSISTANT, content="Buenos días", timestamp=None)
    before = datetime.now(timezone.utc)
    await history_store.append("agent1", msg)
    after = datetime.now(timezone.utc)

    assert msg.timestamp is not None
    assert before <= msg.timestamp <= after

    messages = await history_store.load("agent1")
    assert len(messages) == 1
    assert messages[0].timestamp is not None


# SC-03
async def test_append_ignores_system_and_tool_result_roles(history_store):
    # SYSTEM y TOOL_RESULT NUNCA se persisten. TOOL sí (persist-tool-calls), pero
    # se cubre en tests dedicados más abajo. Un id None confirma que no se insertó.
    assert await history_store.append("agent1", Message(role=Role.SYSTEM, content="sys")) is None
    assert await history_store.append("agent1", Message(role=Role.TOOL_RESULT, content="r")) is None

    messages = await history_store.load("agent1")
    assert messages == []


# SC-04
async def test_load_windowed_returns_last_n_asc(history_store_limited):
    for i in range(1, 6):
        await history_store_limited.append("agent1", Message(role=Role.USER, content=f"m{i}"))

    messages = await history_store_limited.load("agent1")

    assert len(messages) == 3
    assert messages[0].content == "m3"
    assert messages[1].content == "m4"
    assert messages[2].content == "m5"


# SC-05
async def test_load_no_limit_returns_all(history_store):
    for i in range(1, 6):
        await history_store.append("agent1", Message(role=Role.USER, content=f"m{i}"))

    messages = await history_store.load("agent1")

    assert len(messages) == 5
    assert [m.content for m in messages] == ["m1", "m2", "m3", "m4", "m5"]


# SC-06
async def test_load_unknown_agent_returns_empty(history_store):
    messages = await history_store.load("unknown_agent")
    assert messages == []


# SC-07 (ex-archived, ahora trim)
async def test_trim_keeps_last_n_messages(history_store):
    for i in range(1, 6):
        await history_store.append("agent1", Message(role=Role.USER, content=f"msg {i}"))

    await history_store.trim("agent1", keep_last=2)

    messages = await history_store.load("agent1")
    assert len(messages) == 2
    assert messages[0].content == "msg 4"
    assert messages[1].content == "msg 5"


async def test_trim_noop_when_keep_last_greater_than_count(history_store):
    for i in range(1, 4):
        await history_store.append("agent1", Message(role=Role.USER, content=f"msg {i}"))

    await history_store.trim("agent1", keep_last=10)

    messages = await history_store.load("agent1")
    assert len(messages) == 3


async def test_trim_zero_is_noop(history_store):
    """keep_last <= 0 es no-op defensivo, NUNCA borra todo."""
    for i in range(1, 4):
        await history_store.append("agent1", Message(role=Role.USER, content=f"msg {i}"))

    await history_store.trim("agent1", keep_last=0)

    messages = await history_store.load("agent1")
    assert len(messages) == 3


async def test_trim_does_not_count_tool_trail_in_budget(history_store):
    """`keep_last` cuenta CONVERSACIÓN, no filas.

    Regresión de `trim-cuenta-conversacion`: contando filas crudas, un turno con
    herramientas costaba como varios turnos de conversación. Medido en
    producción, el chat más usado retenía 19 filas de tool y solo 10 mensajes del
    usuario → 7 horas de memoria, contra 40-60 días en los chats sin tools.
    """
    tc = [{"id": "call_1", "type": "function", "function": {"name": "x", "arguments": "{}"}}]
    # 3 turnos conversacionales, pero el del medio arrastra un grupo protocolar
    # de 2 filas extra que NO deben consumir presupuesto.
    await history_store.append("agent1", Message(role=Role.USER, content="u1"))
    await history_store.append("agent1", Message(role=Role.ASSISTANT, content="a1"))
    await history_store.append("agent1", Message(role=Role.USER, content="u2"))
    await history_store.append("agent1", Message(role=Role.ASSISTANT, content="", tool_calls=tc))
    await history_store.append(
        "agent1", Message(role=Role.TOOL, content="resultado", tool_call_id="call_1")
    )
    await history_store.append("agent1", Message(role=Role.ASSISTANT, content="a2"))

    # 4 conversacionales (u1, a1, u2, a2): con keep_last=3 cae solo u1, y el
    # grupo protocolar viaja gratis con el corte.
    await history_store.trim("agent1", keep_last=3)

    contents = [m.content for m in await history_store.load("agent1")]
    assert contents == ["a1", "u2", "", "resultado", "a2"]
    # Contando FILAS crudas, keep_last=3 habría preservado solo las 3 últimas
    # (assistant+tool_calls, tool result, a2): se perdían DOS turnos de
    # conversación reales por culpa del rastro de UNA sola tool.
    assert "u2" in contents and "a1" in contents


async def test_trim_isolated_per_agent(history_store):
    for i in range(1, 6):
        await history_store.append("agent_a", Message(role=Role.USER, content=f"a{i}"))
    for i in range(1, 4):
        await history_store.append("agent_b", Message(role=Role.USER, content=f"b{i}"))

    await history_store.trim("agent_a", keep_last=2)

    msgs_a = await history_store.load("agent_a")
    msgs_b = await history_store.load("agent_b")
    assert len(msgs_a) == 2
    assert len(msgs_b) == 3  # agent_b intacto


async def test_trim_isolated_per_scope(history_store):
    """trim mantiene los últimos N mensajes POR (channel, chat_id), no globalmente."""
    # scope A: 5 mensajes en telegram/grupo1
    for i in range(1, 6):
        await history_store.append(
            "agent1",
            Message(role=Role.USER, content=f"g1-msg{i}"),
            channel="telegram",
            chat_id="grupo1",
        )
    # scope B: 3 mensajes en telegram/grupo2 (chat menos activo)
    for i in range(1, 4):
        await history_store.append(
            "agent1",
            Message(role=Role.USER, content=f"g2-msg{i}"),
            channel="telegram",
            chat_id="grupo2",
        )

    # keep_last=3 → cada scope conserva sus últimos 3, no se mezclan
    await history_store.trim("agent1", keep_last=3)

    msgs_g1 = await history_store.load("agent1", channel="telegram", chat_id="grupo1")
    msgs_g2 = await history_store.load("agent1", channel="telegram", chat_id="grupo2")

    assert len(msgs_g1) == 3, f"grupo1 debería tener 3, tiene {len(msgs_g1)}"
    assert msgs_g1[0].content == "g1-msg3"
    assert msgs_g1[-1].content == "g1-msg5"

    # grupo2 tenía solo 3 → todos sobreviven (no queda vacío)
    assert len(msgs_g2) == 3, f"grupo2 debería tener 3, tiene {len(msgs_g2)}"
    assert msgs_g2[0].content == "g2-msg1"


# ---------------------------------------------------------------------------
# infused flag — load_uninfused_por_identidad + mark_infused_ids
# ---------------------------------------------------------------------------


async def _pending(store, agent_id: str) -> list[Message]:
    return [m for batch in await store.load_uninfused_by_identity(agent_id) for m in batch.messages]


async def _ids(store, agent_id: str) -> list[int]:
    return [i for batch in await store.load_uninfused_by_identity(agent_id) for i in batch.ids]


async def test_new_messages_are_uninfused_by_default(history_store):
    for i in range(3):
        await history_store.append("agent1", Message(role=Role.USER, content=f"msg {i}"))

    assert len(await _pending(history_store, "agent1")) == 3


async def test_mark_infused_ids_moves_messages_out_of_uninfused(history_store):
    for i in range(3):
        await history_store.append("agent1", Message(role=Role.USER, content=f"msg {i}"))

    affected = await history_store.mark_infused_ids("agent1", await _ids(history_store, "agent1"))
    assert affected == 3

    assert await _pending(history_store, "agent1") == []

    # load() sigue devolviendo todo — el prompt builder necesita el contexto
    all_msgs = await history_store.load("agent1")
    assert len(all_msgs) == 3


async def test_mark_infused_ids_returns_zero_when_nothing_pending(history_store):
    for i in range(2):
        await history_store.append("agent1", Message(role=Role.USER, content=f"msg {i}"))
    ids = await _ids(history_store, "agent1")
    await history_store.mark_infused_ids("agent1", ids)

    # Segundo mark sobre mensajes ya infused → 0 filas afectadas
    assert await history_store.mark_infused_ids("agent1", ids) == 0


async def test_mark_infused_ids_only_touches_current_uninfused(history_store):
    """
    Mensajes añadidos DESPUÉS de un mark_infused_ids anterior deben seguir como
    uninfused hasta el próximo mark.
    """
    await history_store.append("agent1", Message(role=Role.USER, content="old 1"))
    await history_store.append("agent1", Message(role=Role.USER, content="old 2"))
    await history_store.mark_infused_ids("agent1", await _ids(history_store, "agent1"))

    await history_store.append("agent1", Message(role=Role.USER, content="new 1"))
    await history_store.append("agent1", Message(role=Role.USER, content="new 2"))

    uninfused = await _pending(history_store, "agent1")
    assert [m.content for m in uninfused] == ["new 1", "new 2"]


async def test_mark_infused_ids_isolated_per_agent(history_store):
    await history_store.append("agent_a", Message(role=Role.USER, content="a1"))
    await history_store.append("agent_b", Message(role=Role.USER, content="b1"))

    await history_store.mark_infused_ids("agent_a", await _ids(history_store, "agent_a"))

    assert await _pending(history_store, "agent_a") == []
    assert len(await _pending(history_store, "agent_b")) == 1  # agent_b intacto


async def test_mark_infused_ids_only_marks_given_ids_across_scopes(history_store):
    """Marcar por ids NO toca filas de otros scopes del mismo agente."""
    id_a = await history_store.append(
        "agent1", Message(role=Role.USER, content="scope A"), channel="telegram", chat_id="1"
    )
    await history_store.append(
        "agent1", Message(role=Role.USER, content="scope B"), channel="telegram", chat_id="2"
    )

    assert await history_store.mark_infused_ids("agent1", [id_a]) == 1

    uninfused = await _pending(history_store, "agent1")
    assert [m.content for m in uninfused] == ["scope B"]


# SC-08
async def test_load_full_ignores_max_n(history_store_limited):
    for i in range(1, 11):
        await history_store_limited.append("agent1", Message(role=Role.USER, content=f"m{i}"))

    messages = await history_store_limited.load_full("agent1")

    assert len(messages) == 10
    assert messages[0].content == "m1"
    assert messages[-1].content == "m10"


# SC-12
async def test_clear_removes_all_rows(history_store):
    for i in range(5):
        await history_store.append("agent1", Message(role=Role.USER, content=f"msg {i}"))

    await history_store.clear("agent1")

    assert await history_store.load("agent1") == []
    assert await history_store.load_full("agent1") == []


# SC-13
async def test_clear_unknown_agent_no_raise(history_store):
    await history_store.clear("unknown_agent")  # should not raise


# SC-14
async def test_multi_agent_isolation(history_store):
    await history_store.append("agent_a", Message(role=Role.USER, content="soy A"))
    await history_store.append("agent_b", Message(role=Role.USER, content="soy B"))

    msgs_a = await history_store.load("agent_a")
    msgs_b = await history_store.load("agent_b")

    assert len(msgs_a) == 1
    assert msgs_a[0].content == "soy A"
    assert len(msgs_b) == 1
    assert msgs_b[0].content == "soy B"

    await history_store.clear("agent_b")

    msgs_a_after = await history_store.load("agent_a")
    assert len(msgs_a_after) == 1  # agent_a unaffected


# ---------------------------------------------------------------------------
# ConversationState — load_state / save_state
# ---------------------------------------------------------------------------


async def test_load_state_without_prior_returns_empty(history_store):
    state = await history_store.load_state("agent1")
    assert isinstance(state, ConversationState)
    assert state.sticky_skills == {}
    assert state.sticky_tools == {}


async def test_save_and_load_state_roundtrip(history_store):
    original = ConversationState(
        sticky_skills={"agenda": 3, "clima": 1},
        sticky_tools={"list_events": 2},
    )
    await history_store.save_state("agent1", original)

    loaded = await history_store.load_state("agent1")
    assert loaded.sticky_skills == {"agenda": 3, "clima": 1}
    assert loaded.sticky_tools == {"list_events": 2}


async def test_save_state_upserts(history_store):
    """Guardar dos veces reemplaza, no duplica."""
    await history_store.save_state("agent1", ConversationState(sticky_skills={"a": 5}))
    await history_store.save_state("agent1", ConversationState(sticky_skills={"b": 2}))

    loaded = await history_store.load_state("agent1")
    assert loaded.sticky_skills == {"b": 2}
    assert loaded.sticky_tools == {}


async def test_state_isolated_per_agent(history_store):
    await history_store.save_state("agent_a", ConversationState(sticky_skills={"x": 3}))
    await history_store.save_state("agent_b", ConversationState(sticky_tools={"y": 1}))

    state_a = await history_store.load_state("agent_a")
    state_b = await history_store.load_state("agent_b")

    assert state_a.sticky_skills == {"x": 3}
    assert state_a.sticky_tools == {}
    assert state_b.sticky_skills == {}
    assert state_b.sticky_tools == {"y": 1}


async def test_save_empty_state_is_persisted(history_store):
    """Guardar estado vacío debe persistir explícitamente (no es un no-op)."""
    await history_store.save_state("agent1", ConversationState(sticky_skills={"a": 2}))
    await history_store.save_state("agent1", ConversationState())

    loaded = await history_store.load_state("agent1")
    assert loaded.sticky_skills == {}
    assert loaded.sticky_tools == {}


async def test_clear_also_wipes_state(history_store):
    """/clear debe borrar tanto mensajes como estado conversacional."""
    await history_store.append("agent1", Message(role=Role.USER, content="hola"))
    await history_store.save_state("agent1", ConversationState(sticky_skills={"a": 3}))

    await history_store.clear("agent1")

    assert await history_store.load("agent1") == []
    loaded_state = await history_store.load_state("agent1")
    assert loaded_state.sticky_skills == {}
    assert loaded_state.sticky_tools == {}


async def test_clear_one_agent_preserves_other_state(history_store):
    await history_store.save_state("agent_a", ConversationState(sticky_skills={"x": 2}))
    await history_store.save_state("agent_b", ConversationState(sticky_skills={"y": 2}))

    await history_store.clear("agent_a")

    state_a = await history_store.load_state("agent_a")
    state_b = await history_store.load_state("agent_b")
    assert state_a.sticky_skills == {}
    assert state_b.sticky_skills == {"y": 2}


async def test_state_isolated_per_scope(history_store):
    """El estado sticky de un scope no se filtra al scope de otro chat."""
    await history_store.save_state(
        "agent1",
        ConversationState(sticky_skills={"agenda": 3}),
        channel="telegram",
        chat_id="grupo1",
    )
    await history_store.save_state(
        "agent1",
        ConversationState(sticky_tools={"search": 2}),
        channel="telegram",
        chat_id="grupo2",
    )

    state_g1 = await history_store.load_state("agent1", channel="telegram", chat_id="grupo1")
    state_g2 = await history_store.load_state("agent1", channel="telegram", chat_id="grupo2")
    state_default = await history_store.load_state("agent1")

    assert state_g1.sticky_skills == {"agenda": 3}
    assert state_g1.sticky_tools == {}
    assert state_g2.sticky_skills == {}
    assert state_g2.sticky_tools == {"search": 2}
    assert state_default.sticky_skills == {}  # scope (agent1, '', '') no tiene nada


async def test_save_state_sets_updated_at(history_store):
    """save_state escribe updated_at como ISO8601 UTC."""
    import aiosqlite

    await history_store.save_state(
        "agent1",
        ConversationState(sticky_skills={"a": 1}),
        channel="telegram",
        chat_id="g1",
    )

    async with aiosqlite.connect(history_store._db_path) as conn:
        conn.row_factory = aiosqlite.Row
        async with conn.execute(
            "SELECT updated_at FROM agent_state WHERE agent_id = ? AND channel = ? AND chat_id = ?",
            ("agent1", "telegram", "g1"),
        ) as cursor:
            row = await cursor.fetchone()

    assert row is not None
    from datetime import datetime

    parsed = datetime.fromisoformat(row["updated_at"])
    assert parsed.year >= 2025


async def test_clear_scoped_wipes_state_of_that_scope(history_store):
    """clear(channel, chat_id) borra el agent_state del scope limpiado y preserva los demás."""
    await history_store.save_state(
        "agent1", ConversationState(sticky_skills={"a": 2}), channel="telegram", chat_id="g1"
    )
    await history_store.save_state(
        "agent1", ConversationState(sticky_skills={"b": 2}), channel="telegram", chat_id="g2"
    )

    await history_store.clear("agent1", channel="telegram", chat_id="g1")

    state_g1 = await history_store.load_state("agent1", channel="telegram", chat_id="g1")
    state_g2 = await history_store.load_state("agent1", channel="telegram", chat_id="g2")
    assert state_g1.sticky_skills == {}  # borrado
    assert state_g2.sticky_skills == {"b": 2}  # intacto


async def test_load_state_filters_non_positive_ttls(history_store):
    """
    Defensivo: si un TTL corrupto (<=0 o no-int) llega al JSON, el loader lo descarta
    en vez de propagarlo. Los valores válidos se conservan.
    """
    import json

    import aiosqlite

    await history_store.load_state("agent1")  # crea el schema
    async with aiosqlite.connect(history_store._db_path) as conn:
        payload = json.dumps(
            {
                "sticky_skills": {"valid": 2, "zero": 0, "negative": -1, "bad": "x"},
                "sticky_tools": {},
            }
        )
        await conn.execute(
            "INSERT OR REPLACE INTO agent_state (agent_id, state_json, updated_at) "
            "VALUES (?, ?, '2026-01-01T00:00:00+00:00')",
            ("agent1", payload),
        )
        await conn.commit()

    state = await history_store.load_state("agent1")
    assert state.sticky_skills == {"valid": 2}


async def test_load_state_with_corrupt_json_returns_empty(history_store):
    """JSON inválido no debe crashear el load — retorna estado vacío y loguea."""
    import aiosqlite

    await history_store.load_state("agent1")  # crea el schema
    async with aiosqlite.connect(history_store._db_path) as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO agent_state (agent_id, state_json, updated_at) "
            "VALUES (?, ?, '2026-01-01T00:00:00+00:00')",
            ("agent1", "{not valid json"),
        )
        await conn.commit()

    state = await history_store.load_state("agent1")
    assert state.sticky_skills == {}
    assert state.sticky_tools == {}


# ---------------------------------------------------------------------------
# search() — búsqueda en el historial crudo
# ---------------------------------------------------------------------------


async def _seed_search_corpus(store: SQLiteHistoryStore) -> None:
    """Siembra mensajes de dos agentes y dos chats para los tests de search."""
    await store.append(
        "agent1",
        Message(role=Role.USER, content="Cuánto cuesta el dólar hoy"),
        channel="telegram",
        chat_id="100",
    )
    await store.append(
        "agent1",
        Message(role=Role.ASSISTANT, content="El dólar está a 1000 pesos"),
        channel="telegram",
        chat_id="100",
    )
    await store.append(
        "agent1",
        Message(role=Role.USER, content="Y el euro a cuánto está"),
        channel="telegram",
        chat_id="200",
    )
    # Otro agente, mismo chat_id 100 — NO debe filtrarse al buscar agent1.
    await store.append(
        "agent2",
        Message(role=Role.USER, content="dólar secreto de otro agente"),
        channel="telegram",
        chat_id="100",
    )


async def test_search_filters_by_text(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", query="dólar")
    contents = [m.content for m in res]
    assert "Cuánto cuesta el dólar hoy" in contents
    assert "El dólar está a 1000 pesos" in contents
    assert "Y el euro a cuánto está" not in contents


async def test_search_never_crosses_agents(history_store):
    """Defensa de aislamiento: buscar en agent1 jamás devuelve filas de agent2."""
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", query="dólar")
    assert all(m.content != "dólar secreto de otro agente" for m in res)
    # Y agent2 solo ve lo suyo.
    res2 = await history_store.search("agent2", query="dólar")
    assert [m.content for m in res2] == ["dólar secreto de otro agente"]


async def test_search_filters_by_chat_id(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", chat_id="200")
    assert [m.content for m in res] == ["Y el euro a cuánto está"]


async def test_search_filters_by_role(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", role="assistant")
    assert all(m.role == Role.ASSISTANT for m in res)
    assert [m.content for m in res] == ["El dólar está a 1000 pesos"]


async def test_search_without_query_returns_recent_first(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", chat_id="100")
    # DESC: el último insertado del chat 100 va primero.
    assert res[0].content == "El dólar está a 1000 pesos"
    assert res[-1].content == "Cuánto cuesta el dólar hoy"


async def test_search_respects_limit(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", limit=1)
    assert len(res) == 1


async def test_search_escapes_wildcards_like(history_store):
    """Un '%' en la query es literal, no un comodín que matchea todo."""
    await history_store.append("agent1", Message(role=Role.USER, content="subió 50% ayer"))
    await history_store.append("agent1", Message(role=Role.USER, content="texto sin signos"))
    res = await history_store.search("agent1", query="50%")
    assert [m.content for m in res] == ["subió 50% ayer"]


# ── persist-tool-calls ────────────────────────────────────────────────────────

_TC = [{"id": "call_1", "type": "function", "function": {"name": "write_file", "arguments": "{}"}}]


async def _seed_tool_group(store, agent="agent1", **scope):
    """Persiste un grupo completo: user → assistant+tool_calls → tool result."""
    await store.append(agent, Message(role=Role.USER, content="guardá esto"), **scope)
    await store.append(
        agent,
        Message(role=Role.ASSISTANT, content="ok, escribo", tool_calls=_TC),
        **scope,
    )
    await store.append(
        agent,
        Message(role=Role.TOOL, content='{"path": "/x/research.md"}', tool_call_id="call_1"),
        **scope,
    )


async def test_tool_group_persists_and_rebuilds(history_store):
    """El par assistant+tool_calls ↔ tool result se persiste y se reconstruye igual."""
    await _seed_tool_group(history_store)
    await history_store.append("agent1", Message(role=Role.ASSISTANT, content="listo, quedó en /x"))

    msgs = await history_store.load("agent1")
    assert [m.role for m in msgs] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]
    assistant_tc = msgs[1]
    assert assistant_tc.tool_calls == _TC
    tool_msg = msgs[2]
    assert tool_msg.role == Role.TOOL
    assert tool_msg.tool_call_id == "call_1"
    assert "/x/research.md" in tool_msg.content


async def test_load_discards_orphan_tool_when_trimming_window(tmp_path):
    """Si el corte de la ventana cae DENTRO de un grupo protocolar (sobre un
    mensaje intercalado), el tool result cuyo assistant quedó fuera se descarta
    (previene el 400 por pairing roto)."""
    cfg = HistoryStoreSettings(db_filename=str(tmp_path / "h.db"), max_messages=2)
    store = SQLiteHistoryStore(cfg)
    await store.append("agent1", Message(role=Role.USER, content="guardá esto"))  # (1)
    await store.append(
        "agent1", Message(role=Role.ASSISTANT, content="ok, escribo", tool_calls=_TC)
    )  # (2)
    # In-flight: el usuario escribió mientras la tool corría.
    await store.append("agent1", Message(role=Role.USER, content="y avisame"))  # (3)
    await store.append(
        "agent1", Message(role=Role.TOOL, content="ok", tool_call_id="call_1")
    )  # (4)
    await store.append("agent1", Message(role=Role.ASSISTANT, content="final"))  # (5)

    # Conversacionales: 1, 3, 5 → el 2º más reciente es (3): ventana = [3, 4, 5],
    # y el tool(4) quedó sin su assistant(2).
    msgs = await store.load("agent1")
    assert [m.content for m in msgs] == ["y avisame", "final"]


async def test_load_window_does_not_count_tool_trail(tmp_path):
    """`max_messages` cuenta CONVERSACIÓN, no filas.

    Regresión de `ventana-cuenta-conversacion`: contando filas crudas, el rastro
    de una sola tool expulsaba de la ventana turnos de conversación reales —
    mismo bug que `trim-cuenta-conversacion` arregló del lado del borrado.
    """
    cfg = HistoryStoreSettings(db_filename=str(tmp_path / "h.db"), max_messages=3)
    store = SQLiteHistoryStore(cfg)
    await store.append("agent1", Message(role=Role.USER, content="u1"))
    await store.append("agent1", Message(role=Role.ASSISTANT, content="a1"))
    await _seed_tool_group(store)  # u2 ("guardá esto") + assistant+tc + tool
    await store.append("agent1", Message(role=Role.ASSISTANT, content="a2"))

    # Conversacionales: u1, a1, u2, a2 → con 3 cae solo u1; el grupo viaja gratis.
    contents = [m.content for m in await store.load("agent1")]
    assert contents == ["a1", "guardá esto", "ok, escribo", '{"path": "/x/research.md"}', "a2"]
    # Contando FILAS, la ventana de 3 habría sido [assistant+tc, tool, a2]:
    # sin el pedido del usuario que originó la acción.


async def test_load_window_with_less_conversation_than_limit_returns_all(tmp_path):
    cfg = HistoryStoreSettings(db_filename=str(tmp_path / "h.db"), max_messages=10)
    store = SQLiteHistoryStore(cfg)
    await _seed_tool_group(store)
    await store.append("agent1", Message(role=Role.ASSISTANT, content="final"))

    msgs = await store.load("agent1")
    assert [m.role for m in msgs] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]


async def test_load_window_counts_per_scope(tmp_path):
    """La ventana se calcula sobre el scope pedido: la conversación de otro chat
    no corre el corte."""
    cfg = HistoryStoreSettings(db_filename=str(tmp_path / "h.db"), max_messages=2)
    store = SQLiteHistoryStore(cfg)
    a = {"channel": "telegram", "chat_id": "A"}
    b = {"channel": "telegram", "chat_id": "B"}
    await store.append("agent1", Message(role=Role.USER, content="a1"), **a)
    await store.append("agent1", Message(role=Role.USER, content="a2"), **a)
    for i in range(5):
        await store.append("agent1", Message(role=Role.USER, content=f"b{i}"), **b)

    msgs = await store.load("agent1", channel="telegram", chat_id="A")
    assert [m.content for m in msgs] == ["a1", "a2"]


async def test_search_hides_tool_by_default_but_includes_it_with_role(history_store):
    await _seed_tool_group(history_store)
    # Sin rol explícito: el plumbing de tools no aparece.
    default = await history_store.search("agent1")
    assert all(m.role != Role.TOOL for m in default)
    # Pidiendo role='tool' explícito: sí aparece.
    only_tools = await history_store.search("agent1", role="tool")
    assert only_tools and all(m.role == Role.TOOL for m in only_tools)


# ---------------------------------------------------------------------------
# Cursor de drainage in-flight — last_row_id + load_user_messages_since
# ---------------------------------------------------------------------------


async def test_last_row_id_empty_is_zero(history_store):
    assert await history_store.last_row_id("agent1") == 0


async def test_last_row_id_scoped(history_store):
    await history_store.append(
        "agent1", Message(role=Role.USER, content="a"), channel="telegram", chat_id="1"
    )
    await history_store.append(
        "agent1", Message(role=Role.USER, content="b"), channel="telegram", chat_id="2"
    )

    id_scope_1 = await history_store.last_row_id("agent1", channel="telegram", chat_id="1")
    id_scope_2 = await history_store.last_row_id("agent1", channel="telegram", chat_id="2")

    assert 0 < id_scope_1 < id_scope_2


async def test_load_user_messages_since_returns_only_later_users(history_store):
    await history_store.append("agent1", Message(role=Role.USER, content="viejo"))
    cursor = await history_store.last_row_id("agent1")
    await history_store.append("agent1", Message(role=Role.ASSISTANT, content="resp"))
    await history_store.append("agent1", Message(role=Role.USER, content="para"))

    new_cursor, msgs = await history_store.load_user_messages_since("agent1", cursor)

    assert [m.content for m in msgs] == ["para"]  # el assistant NO se drena
    assert new_cursor > cursor
    # Idempotencia: con el cursor avanzado, no hay nada nuevo.
    cursor_2, msgs_2 = await history_store.load_user_messages_since("agent1", new_cursor)
    assert msgs_2 == [] and cursor_2 == new_cursor


async def test_load_user_messages_since_immune_to_full_window(history_store_limited):
    """Regresión del bug "para" (2026-07-12): con max_messages=3 y la ventana
    LLENA de mensajes user, un user nuevo expulsa otro user del borde y el
    conteo de users sobre load() NO crece — el drain por conteo quedaba ciego.
    El cursor por rowid ve el mensaje nuevo siempre."""
    for text in ["u1", "u2", "u3"]:
        await history_store_limited.append("agent1", Message(role=Role.USER, content=text))

    window_before = await history_store_limited.load("agent1")
    users_before = sum(1 for m in window_before if m.role == Role.USER)
    cursor = await history_store_limited.last_row_id("agent1")

    # Llega "para": la ventana expulsa u1 → el conteo de users NO cambia.
    await history_store_limited.append("agent1", Message(role=Role.USER, content="para"))
    window_after = await history_store_limited.load("agent1")
    users_after = sum(1 for m in window_after if m.role == Role.USER)
    assert users_after == users_before  # ← la ceguera del diseño por conteo

    # El cursor lo ve igual.
    _, msgs = await history_store_limited.load_user_messages_since("agent1", cursor)
    assert [m.content for m in msgs] == ["para"]


# ---------------------------------------------------------------------------
# Una sola conversación pendiente (borrar una sesión del gateway: "aprender y borrar")
# ---------------------------------------------------------------------------


async def _seed_two_conversations(store) -> None:
    from inaki.shared.identity import IdentityScope

    tc = [{"id": "call_1", "type": "function", "function": {"name": "x", "arguments": "{}"}}]
    for chat in ("s1", "s2"):
        await store.save_identity(
            "agent1", IdentityScope("gateway", chat), IdentityScope("user", "alberto")
        )
        await store.append(
            "agent1", Message(role=Role.USER, content=f"u-{chat}"), channel="gateway", chat_id=chat
        )
        await store.append(
            "agent1",
            Message(role=Role.ASSISTANT, content="", tool_calls=tc),
            channel="gateway",
            chat_id=chat,
        )
        await store.append(
            "agent1",
            Message(role=Role.TOOL, content="r", tool_call_id="call_1"),
            channel="gateway",
            chat_id=chat,
        )
        await store.append(
            "agent1",
            Message(role=Role.ASSISTANT, content=f"a-{chat}"),
            channel="gateway",
            chat_id=chat,
        )


async def test_uninfused_of_single_conversation(history_store):
    """Las dos sesiones son de la misma persona (un lote sin filtro), pero con
    ``conversacion`` sale solo la pedida, con la identidad de la persona."""
    from inaki.shared.identity import IdentityScope

    await _seed_two_conversations(history_store)

    all_items = await history_store.load_uninfused_by_identity("agent1")
    assert len(all_items) == 1 and len(all_items[0].ids) == 8

    batches = await history_store.load_uninfused_by_identity(
        "agent1", conversation=IdentityScope("gateway", "s1")
    )
    assert len(batches) == 1
    assert batches[0].identity == IdentityScope("user", "alberto")
    assert [m.content for m in batches[0].messages if m.role != Role.TOOL and m.content] == [
        "u-s1",
        "a-s1",
    ]
    assert len(batches[0].ids) == 4


async def test_count_uninfused_counts_only_pending_conversation(history_store):
    from inaki.shared.identity import IdentityScope

    await _seed_two_conversations(history_store)
    s1 = IdentityScope("gateway", "s1")

    # user + assistant final; el rastro (assistant con tool_calls y tool) no cuenta.
    assert await history_store.count_uninfused("agent1", s1) == 2

    batches = await history_store.load_uninfused_by_identity("agent1", conversation=s1)
    await history_store.mark_infused_ids("agent1", batches[0].ids)
    assert await history_store.count_uninfused("agent1", s1) == 0
    assert await history_store.count_uninfused("agent1", IdentityScope("gateway", "s2")) == 2
    assert await history_store.count_uninfused("otro", s1) == 0


# --- load_page: historial paginado por rowid (canal gateway) -----------------------


async def _populate(store, agent_id: str, chat_id: str, n: int, channel: str = "gateway") -> None:
    for i in range(n):
        await store.append(agent_id, Message(role=Role.USER, content=f"m{i}"), channel, chat_id)


async def test_load_page_returns_ids_and_messages_newest_first(history_store):
    await _populate(history_store, "a", "s1", 5)

    page = await history_store.load_page("a", "gateway", "s1", None, 3)

    assert [m.content for _, m in page] == ["m4", "m3", "m2"]
    ids = [i for i, _ in page]
    assert ids == sorted(ids, reverse=True)
    assert all(isinstance(i, int) for i in ids)


async def test_load_page_before_is_exclusive_and_chains_pages(history_store):
    await _populate(history_store, "a", "s1", 5)
    first = await history_store.load_page("a", "gateway", "s1", None, 2)

    second = await history_store.load_page("a", "gateway", "s1", first[-1][0], 2)
    third = await history_store.load_page("a", "gateway", "s1", second[-1][0], 2)

    assert [m.content for _, m in second] == ["m2", "m1"]
    assert [m.content for _, m in third] == ["m0"]


async def test_load_page_isolates_per_agent_channel_and_chat(history_store):
    await _populate(history_store, "a", "s1", 2)
    await _populate(history_store, "a", "s2", 2)
    await _populate(history_store, "b", "s1", 2)
    await _populate(history_store, "a", "s1", 2, channel="telegram")

    page = await history_store.load_page("a", "gateway", "s1", None, 50)

    assert len(page) == 2


async def test_load_page_includes_protocol_trail_and_timestamp(history_store):
    ts = datetime(2026, 4, 9, 15, 30, 0, tzinfo=timezone.utc)
    await history_store.append(
        "a",
        Message(
            role=Role.ASSISTANT,
            content="",
            tool_calls=[{"id": "c1", "function": {"name": "x", "arguments": "{}"}}],
        ),
        "gateway",
        "s1",
    )
    await history_store.append(
        "a",
        Message(role=Role.TOOL, content="ok", tool_call_id="c1", timestamp=ts),
        "gateway",
        "s1",
    )

    page = await history_store.load_page("a", "gateway", "s1", None, 10)

    tool, assistant = page[0][1], page[1][1]
    assert tool.role == Role.TOOL and tool.tool_call_id == "c1"
    assert assistant.tool_calls and assistant.tool_calls[0]["id"] == "c1"
    assert tool.timestamp is not None


async def test_load_page_ignores_max_messages_window(history_store_limited):
    await _populate(history_store_limited, "a", "s1", 8)

    page = await history_store_limited.load_page("a", "gateway", "s1", None, 50)

    assert len(page) == 8


# --- rewind: is_user_message / delete_from ---------------------------------------------


async def _scoped(store, role, text, chat_id, channel="gateway"):
    row_id = await store.append(
        "agent1", Message(role=role, content=text), channel=channel, chat_id=chat_id
    )
    assert row_id is not None
    return row_id


async def test_is_user_message_true_only_for_a_user_row_of_the_scope(history_store):
    user = await _scoped(history_store, Role.USER, "u", "s1")
    assistant = await _scoped(history_store, Role.ASSISTANT, "a", "s1")
    other = await _scoped(history_store, Role.USER, "u", "s2")

    assert await history_store.is_user_message("agent1", "gateway", "s1", user) is True
    assert await history_store.is_user_message("agent1", "gateway", "s1", assistant) is False
    assert await history_store.is_user_message("agent1", "gateway", "s1", other) is False
    assert await history_store.is_user_message("agent2", "gateway", "s1", user) is False
    assert await history_store.is_user_message("agent1", "gateway", "s1", 9999) is False


async def test_delete_from_erases_the_scope_from_the_id_on_and_returns_the_count(history_store):
    u1 = await _scoped(history_store, Role.USER, "u1", "s1")
    await _scoped(history_store, Role.ASSISTANT, "a1", "s1")
    other = await _scoped(history_store, Role.USER, "other", "s2")
    u2 = await _scoped(history_store, Role.USER, "u2", "s1")
    await _scoped(history_store, Role.ASSISTANT, "a2", "s1")
    await history_store.save_state(
        "agent1",
        ConversationState(sticky_skills={"x": 1}, sticky_tools={}),
        channel="gateway",
        chat_id="s1",
    )

    erased = await history_store.delete_from("agent1", "gateway", "s1", u2)

    assert erased == 2
    left = await history_store.load_page("agent1", "gateway", "s1", None, 10)
    assert [m.content for _, m in left] == ["a1", "u1"]
    assert (await history_store.load_page("agent1", "gateway", "s2", None, 10))[0][0] == other
    assert u1 < u2
    state = await history_store.load_state("agent1", "gateway", "s1")
    assert state.sticky_skills == {"x": 1}


# --- origin: user messages the person did not write -----------------------------------


async def test_origin_round_trips_and_defaults_to_none(history_store):
    from inaki.shared.message import MessageOrigin

    await history_store.append("agent1", Message(role=Role.USER, content="mine"))
    await history_store.append(
        "agent1",
        Message(role=Role.USER, content="task prompt", origin=MessageOrigin.SCHEDULER),
    )

    msgs = await history_store.load("agent1")
    assert [(m.content, m.origin) for m in msgs] == [
        ("mine", None),
        ("task prompt", MessageOrigin.SCHEDULER),
    ]


async def test_is_user_message_false_for_a_row_the_person_did_not_write(history_store):
    from inaki.shared.message import MessageOrigin

    row_id = await history_store.append(
        "agent1",
        Message(role=Role.USER, content="[bg-1] done", origin=MessageOrigin.BACKGROUND),
        channel="gateway",
        chat_id="s1",
    )

    assert await history_store.is_user_message("agent1", "gateway", "s1", row_id) is False


# --- load_page_after: la página SIGUIENTE (más nueva) a una fila ---------------------


async def test_load_page_after_returns_the_rows_right_after_newest_first(history_store):
    await _populate(history_store, "a", "s1", 6)
    ids = [i for i, _ in await history_store.load_page("a", "gateway", "s1", None, 10)][::-1]

    page = await history_store.load_page_after("a", "gateway", "s1", ids[1], 3)

    # the NEAREST three after m1 (m2, m3, m4), listed newest first
    assert [m.content for _, m in page] == ["m4", "m3", "m2"]
    assert [i for i, _ in page] == [ids[4], ids[3], ids[2]]


async def test_load_page_after_is_exclusive_chains_and_ends_empty(history_store):
    await _populate(history_store, "a", "s1", 5)
    ids = [i for i, _ in await history_store.load_page("a", "gateway", "s1", None, 10)][::-1]

    first = await history_store.load_page_after("a", "gateway", "s1", ids[0], 2)
    second = await history_store.load_page_after("a", "gateway", "s1", first[0][0], 2)
    third = await history_store.load_page_after("a", "gateway", "s1", second[0][0], 2)

    assert [m.content for _, m in first] == ["m2", "m1"]
    assert [m.content for _, m in second] == ["m4", "m3"]
    assert third == []
    assert await history_store.load_page_after("a", "gateway", "s1", ids[-1], 5) == []


async def test_load_page_after_isolates_per_agent_channel_and_chat(history_store):
    await _populate(history_store, "a", "s1", 2)
    await _populate(history_store, "a", "s2", 2)
    await _populate(history_store, "b", "s1", 2)
    await _populate(history_store, "a", "s1", 2, channel="telegram")

    page = await history_store.load_page_after("a", "gateway", "s1", 0, 50)

    assert [m.content for _, m in page] == ["m1", "m0"]


async def test_load_page_after_with_a_zero_limit_is_empty(history_store):
    await _populate(history_store, "a", "s1", 2)

    assert await history_store.load_page_after("a", "gateway", "s1", 0, 0) == []


# --- message_roles: quién escribió cada fila ----------------------------------------


async def test_message_roles_returns_role_and_origin_of_the_scope_rows_only(history_store):
    from inaki.shared.message import MessageOrigin

    scope = ("gateway", "s1")
    user = await history_store.append("a", Message(role=Role.USER, content="u"), *scope)
    assistant = await history_store.append("a", Message(role=Role.ASSISTANT, content="r"), *scope)
    scheduled = await history_store.append(
        "a", Message(role=Role.USER, content="t", origin=MessageOrigin.SCHEDULER), *scope
    )
    other_chat = await history_store.append(
        "a", Message(role=Role.USER, content="x"), "gateway", "s2"
    )
    other_agent = await history_store.append("b", Message(role=Role.USER, content="y"), *scope)

    roles = await history_store.message_roles(
        "a", "gateway", "s1", [user, assistant, scheduled, other_chat, other_agent, 9999]
    )

    assert roles == {
        user: (Role.USER, None),
        assistant: (Role.ASSISTANT, None),
        scheduled: (Role.USER, "scheduler"),
    }
    assert await history_store.message_roles("a", "gateway", "s1", []) == {}


async def test_message_roles_handles_more_ids_than_one_sqlite_chunk(history_store):
    await _populate(history_store, "a", "s1", 1200)
    ids = [i for i, _ in await history_store.load_page("a", "gateway", "s1", None, 2000)]

    roles = await history_store.message_roles("a", "gateway", "s1", ids)

    assert set(roles) == set(ids) and len(ids) == 1200


# --- client_message_id ---------------------------------------------------------------


async def test_client_message_id_is_kept_and_found_in_its_scope(history_store):
    mine = Message(role=Role.USER, content="hola", client_message_id="c1")
    row_id = await history_store.append("a", mine, channel="gateway", chat_id="s1")

    assert await history_store.find_client_message("a", "gateway", "s1", "c1") == row_id
    for scope in (("b", "gateway", "s1"), ("a", "telegram", "s1"), ("a", "gateway", "s2")):
        assert await history_store.find_client_message(*scope, "c1") is None
    ((_, loaded),) = await history_store.load_page("a", "gateway", "s1", None, 10)
    assert loaded.client_message_id == "c1"


async def test_client_message_id_cannot_repeat_in_a_scope(history_store):
    async def append(chat_id: str, client_message_id: str | None) -> None:
        message = Message(role=Role.USER, content="x", client_message_id=client_message_id)
        await history_store.append("a", message, channel="gateway", chat_id=chat_id)

    await append("s1", "c1")
    await append("s2", "c1")
    await append("s1", None)
    await append("s1", None)
    with pytest.raises(sqlite3.IntegrityError):
        await append("s1", "c1")
    assert len(await history_store.load_page("a", "gateway", "s1", None, 10)) == 3


async def test_a_history_from_before_client_message_id_gains_the_column(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE history (id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL, "
            "role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL, "
            "infused INTEGER NOT NULL DEFAULT 0, channel TEXT NOT NULL DEFAULT '', "
            "chat_id TEXT NOT NULL DEFAULT '', tool_calls TEXT, tool_call_id TEXT, "
            "full_ref TEXT, full_content TEXT, origin TEXT)"
        )
        db.execute(
            "INSERT INTO history (agent_id, role, content, created_at, channel, chat_id) "
            "VALUES ('a', 'user', 'viejo', '2026-01-01T00:00:00+00:00', 'gateway', 's1')"
        )
    cfg = HistoryStoreSettings(db_filename=str(path))
    # Dos instancias abren la base vieja a la vez: solo una puede agregar la columna.
    stores = [SQLiteHistoryStore(cfg) for _ in range(4)]
    pages = await asyncio.gather(*(s.load_page("a", "gateway", "s1", None, 10) for s in stores))

    for ((row_id, message),) in pages:
        assert (row_id, message.content, message.client_message_id) == (1, "viejo", None)
    new = Message(role=Role.USER, content="nuevo", client_message_id="c1")
    assert await stores[0].append("a", new, channel="gateway", chat_id="s1") == 2


async def test_load_before_id_counts_the_window_from_there(history_store_limited):
    ids = [
        await history_store_limited.append(
            "a", Message(role=Role.USER, content=str(n)), channel="gateway", chat_id="s1"
        )
        for n in range(6)
    ]

    loaded = await history_store_limited.load(
        "a", channel="gateway", chat_id="s1", before_id=ids[4]
    )

    assert [m.content for m in loaded] == ["1", "2", "3"]
