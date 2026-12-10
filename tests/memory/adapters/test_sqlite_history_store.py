"""Tests unitarios para SQLiteHistoryStore."""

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


async def test_trim_no_cuenta_el_rastro_de_tools_en_el_presupuesto(history_store):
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

    contenidos = [m.content for m in await history_store.load("agent1")]
    assert contenidos == ["a1", "u2", "", "resultado", "a2"]
    # Contando FILAS crudas, keep_last=3 habría preservado solo las 3 últimas
    # (assistant+tool_calls, tool result, a2): se perdían DOS turnos de
    # conversación reales por culpa del rastro de UNA sola tool.
    assert "u2" in contenidos and "a1" in contenidos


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


async def _pendientes(store, agent_id: str) -> list[Message]:
    return [m for lote in await store.load_uninfused_por_identidad(agent_id) for m in lote.mensajes]


async def _ids(store, agent_id: str) -> list[int]:
    return [i for lote in await store.load_uninfused_por_identidad(agent_id) for i in lote.ids]


async def test_new_messages_are_uninfused_by_default(history_store):
    for i in range(3):
        await history_store.append("agent1", Message(role=Role.USER, content=f"msg {i}"))

    assert len(await _pendientes(history_store, "agent1")) == 3


async def test_mark_infused_ids_moves_messages_out_of_uninfused(history_store):
    for i in range(3):
        await history_store.append("agent1", Message(role=Role.USER, content=f"msg {i}"))

    affected = await history_store.mark_infused_ids("agent1", await _ids(history_store, "agent1"))
    assert affected == 3

    assert await _pendientes(history_store, "agent1") == []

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

    uninfused = await _pendientes(history_store, "agent1")
    assert [m.content for m in uninfused] == ["new 1", "new 2"]


async def test_mark_infused_ids_isolated_per_agent(history_store):
    await history_store.append("agent_a", Message(role=Role.USER, content="a1"))
    await history_store.append("agent_b", Message(role=Role.USER, content="b1"))

    await history_store.mark_infused_ids("agent_a", await _ids(history_store, "agent_a"))

    assert await _pendientes(history_store, "agent_a") == []
    assert len(await _pendientes(history_store, "agent_b")) == 1  # agent_b intacto


async def test_mark_infused_ids_only_marks_given_ids_across_scopes(history_store):
    """Marcar por ids NO toca filas de otros scopes del mismo agente."""
    id_a = await history_store.append(
        "agent1", Message(role=Role.USER, content="scope A"), channel="telegram", chat_id="1"
    )
    await history_store.append(
        "agent1", Message(role=Role.USER, content="scope B"), channel="telegram", chat_id="2"
    )

    assert await history_store.mark_infused_ids("agent1", [id_a]) == 1

    uninfused = await _pendientes(history_store, "agent1")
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

    async with aiosqlite.connect(history_store._db_path) as conn:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS agent_state (agent_id TEXT PRIMARY KEY, state_json TEXT NOT NULL)"
        )
        payload = json.dumps(
            {
                "sticky_skills": {"valid": 2, "zero": 0, "negative": -1, "bad": "x"},
                "sticky_tools": {},
            }
        )
        await conn.execute(
            "INSERT OR REPLACE INTO agent_state VALUES (?, ?)",
            ("agent1", payload),
        )
        await conn.commit()

    state = await history_store.load_state("agent1")
    assert state.sticky_skills == {"valid": 2}


async def test_load_state_with_corrupt_json_returns_empty(history_store):
    """JSON inválido no debe crashear el load — retorna estado vacío y loguea."""
    import aiosqlite

    async with aiosqlite.connect(history_store._db_path) as conn:
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS agent_state (agent_id TEXT PRIMARY KEY, state_json TEXT NOT NULL)"
        )
        await conn.execute(
            "INSERT OR REPLACE INTO agent_state VALUES (?, ?)",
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


async def test_search_filtra_por_texto(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", query="dólar")
    contenidos = [m.content for m in res]
    assert "Cuánto cuesta el dólar hoy" in contenidos
    assert "El dólar está a 1000 pesos" in contenidos
    assert "Y el euro a cuánto está" not in contenidos


async def test_search_nunca_cruza_agentes(history_store):
    """Defensa de aislamiento: buscar en agent1 jamás devuelve filas de agent2."""
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", query="dólar")
    assert all(m.content != "dólar secreto de otro agente" for m in res)
    # Y agent2 solo ve lo suyo.
    res2 = await history_store.search("agent2", query="dólar")
    assert [m.content for m in res2] == ["dólar secreto de otro agente"]


async def test_search_filtra_por_chat_id(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", chat_id="200")
    assert [m.content for m in res] == ["Y el euro a cuánto está"]


async def test_search_filtra_por_rol(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", role="assistant")
    assert all(m.role == Role.ASSISTANT for m in res)
    assert [m.content for m in res] == ["El dólar está a 1000 pesos"]


async def test_search_sin_query_devuelve_recientes_primero(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", chat_id="100")
    # DESC: el último insertado del chat 100 va primero.
    assert res[0].content == "El dólar está a 1000 pesos"
    assert res[-1].content == "Cuánto cuesta el dólar hoy"


async def test_search_respeta_limit(history_store):
    await _seed_search_corpus(history_store)
    res = await history_store.search("agent1", limit=1)
    assert len(res) == 1


async def test_search_escapa_comodines_like(history_store):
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


async def test_tool_group_persiste_y_reconstruye(history_store):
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


async def test_load_descarta_tool_huerfano_al_recortar_ventana(tmp_path):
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


async def test_load_ventana_no_cuenta_el_rastro_de_tools(tmp_path):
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
    contenidos = [m.content for m in await store.load("agent1")]
    assert contenidos == ["a1", "guardá esto", "ok, escribo", '{"path": "/x/research.md"}', "a2"]
    # Contando FILAS, la ventana de 3 habría sido [assistant+tc, tool, a2]:
    # sin el pedido del usuario que originó la acción.


async def test_load_ventana_con_menos_conversacion_que_el_limite_trae_todo(tmp_path):
    cfg = HistoryStoreSettings(db_filename=str(tmp_path / "h.db"), max_messages=10)
    store = SQLiteHistoryStore(cfg)
    await _seed_tool_group(store)
    await store.append("agent1", Message(role=Role.ASSISTANT, content="final"))

    msgs = await store.load("agent1")
    assert [m.role for m in msgs] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]


async def test_load_ventana_cuenta_por_scope(tmp_path):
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


async def test_search_oculta_tool_por_default_pero_lo_incluye_con_rol(history_store):
    await _seed_tool_group(history_store)
    # Sin rol explícito: el plumbing de tools no aparece.
    default = await history_store.search("agent1")
    assert all(m.role != Role.TOOL for m in default)
    # Pidiendo role='tool' explícito: sí aparece.
    solo_tools = await history_store.search("agent1", role="tool")
    assert solo_tools and all(m.role == Role.TOOL for m in solo_tools)


async def test_migracion_agrega_columnas_a_db_legacy(tmp_path):
    """Una DB con el schema viejo (sin tool_calls/tool_call_id) se migra en caliente
    al abrirla, sin perder las filas existentes."""
    import aiosqlite

    db_path = str(tmp_path / "legacy.db")
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute(
            "CREATE TABLE history (id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL, "
            "role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL, "
            "infused INTEGER NOT NULL DEFAULT 0, channel TEXT NOT NULL DEFAULT '', "
            "chat_id TEXT NOT NULL DEFAULT '')"
        )
        await conn.execute(
            "INSERT INTO history (agent_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            ("agent1", "user", "mensaje viejo", "2026-01-01T00:00:00+00:00"),
        )
        await conn.commit()

    store = SQLiteHistoryStore(HistoryStoreSettings(db_filename=db_path))
    # La fila vieja sigue accesible (tool_calls/tool_call_id = None).
    msgs = await store.load("agent1")
    assert [m.content for m in msgs] == ["mensaje viejo"]
    assert msgs[0].tool_calls is None
    # Y ahora se puede persistir un grupo de tools sobre la DB migrada.
    await _seed_tool_group(store)
    msgs2 = await store.load("agent1")
    assert any(m.role == Role.TOOL for m in msgs2)


# ---------------------------------------------------------------------------
# Cursor de drainage in-flight — last_row_id + load_user_messages_since
# ---------------------------------------------------------------------------


async def test_last_row_id_vacio_es_cero(history_store):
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


async def test_load_user_messages_since_devuelve_solo_users_posteriores(history_store):
    await history_store.append("agent1", Message(role=Role.USER, content="viejo"))
    cursor = await history_store.last_row_id("agent1")
    await history_store.append("agent1", Message(role=Role.ASSISTANT, content="resp"))
    await history_store.append("agent1", Message(role=Role.USER, content="para"))

    nuevo_cursor, msgs = await history_store.load_user_messages_since("agent1", cursor)

    assert [m.content for m in msgs] == ["para"]  # el assistant NO se drena
    assert nuevo_cursor > cursor
    # Idempotencia: con el cursor avanzado, no hay nada nuevo.
    cursor_2, msgs_2 = await history_store.load_user_messages_since("agent1", nuevo_cursor)
    assert msgs_2 == [] and cursor_2 == nuevo_cursor


async def test_load_user_messages_since_inmune_a_ventana_llena(history_store_limited):
    """Regresión del bug "para" (2026-07-12): con max_messages=3 y la ventana
    LLENA de mensajes user, un user nuevo expulsa otro user del borde y el
    conteo de users sobre load() NO crece — el drain por conteo quedaba ciego.
    El cursor por rowid ve el mensaje nuevo siempre."""
    for texto in ["u1", "u2", "u3"]:
        await history_store_limited.append("agent1", Message(role=Role.USER, content=texto))

    ventana_antes = await history_store_limited.load("agent1")
    users_antes = sum(1 for m in ventana_antes if m.role == Role.USER)
    cursor = await history_store_limited.last_row_id("agent1")

    # Llega "para": la ventana expulsa u1 → el conteo de users NO cambia.
    await history_store_limited.append("agent1", Message(role=Role.USER, content="para"))
    ventana_despues = await history_store_limited.load("agent1")
    users_despues = sum(1 for m in ventana_despues if m.role == Role.USER)
    assert users_despues == users_antes  # ← la ceguera del diseño por conteo

    # El cursor lo ve igual.
    _, msgs = await history_store_limited.load_user_messages_since("agent1", cursor)
    assert [m.content for m in msgs] == ["para"]


# ---------------------------------------------------------------------------
# Una sola conversación pendiente (borrar una sesión del gateway: "aprender y borrar")
# ---------------------------------------------------------------------------


async def _sembrar_dos_conversaciones(store) -> None:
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


async def test_uninfused_de_una_sola_conversacion(history_store):
    """Las dos sesiones son de la misma persona (un lote sin filtro), pero con
    ``conversacion`` sale solo la pedida, con la identidad de la persona."""
    from inaki.shared.identity import IdentityScope

    await _sembrar_dos_conversaciones(history_store)

    todos = await history_store.load_uninfused_por_identidad("agent1")
    assert len(todos) == 1 and len(todos[0].ids) == 8

    lotes = await history_store.load_uninfused_por_identidad(
        "agent1", conversacion=IdentityScope("gateway", "s1")
    )
    assert len(lotes) == 1
    assert lotes[0].identidad == IdentityScope("user", "alberto")
    assert [m.content for m in lotes[0].mensajes if m.role != Role.TOOL and m.content] == [
        "u-s1",
        "a-s1",
    ]
    assert len(lotes[0].ids) == 4


async def test_count_uninfused_cuenta_solo_conversacion_pendiente(history_store):
    from inaki.shared.identity import IdentityScope

    await _sembrar_dos_conversaciones(history_store)
    s1 = IdentityScope("gateway", "s1")

    # user + assistant final; el rastro (assistant con tool_calls y tool) no cuenta.
    assert await history_store.count_uninfused("agent1", s1) == 2

    lotes = await history_store.load_uninfused_por_identidad("agent1", conversacion=s1)
    await history_store.mark_infused_ids("agent1", lotes[0].ids)
    assert await history_store.count_uninfused("agent1", s1) == 0
    assert await history_store.count_uninfused("agent1", IdentityScope("gateway", "s2")) == 2
    assert await history_store.count_uninfused("otro", s1) == 0


# --- load_page: historial paginado por rowid (canal gateway) -----------------------


async def _poblar(store, agent_id: str, chat_id: str, n: int, canal: str = "gateway") -> None:
    for i in range(n):
        await store.append(agent_id, Message(role=Role.USER, content=f"m{i}"), canal, chat_id)


async def test_load_page_devuelve_ids_y_mensajes_mas_nuevos_primero(history_store):
    await _poblar(history_store, "a", "s1", 5)

    pagina = await history_store.load_page("a", "gateway", "s1", None, 3)

    assert [m.content for _, m in pagina] == ["m4", "m3", "m2"]
    ids = [i for i, _ in pagina]
    assert ids == sorted(ids, reverse=True)
    assert all(isinstance(i, int) for i in ids)


async def test_load_page_before_es_exclusivo_y_encadena_paginas(history_store):
    await _poblar(history_store, "a", "s1", 5)
    primera = await history_store.load_page("a", "gateway", "s1", None, 2)

    segunda = await history_store.load_page("a", "gateway", "s1", primera[-1][0], 2)
    tercera = await history_store.load_page("a", "gateway", "s1", segunda[-1][0], 2)

    assert [m.content for _, m in segunda] == ["m2", "m1"]
    assert [m.content for _, m in tercera] == ["m0"]


async def test_load_page_aisla_por_agente_canal_y_chat(history_store):
    await _poblar(history_store, "a", "s1", 2)
    await _poblar(history_store, "a", "s2", 2)
    await _poblar(history_store, "b", "s1", 2)
    await _poblar(history_store, "a", "s1", 2, canal="telegram")

    pagina = await history_store.load_page("a", "gateway", "s1", None, 50)

    assert len(pagina) == 2


async def test_load_page_incluye_el_rastro_protocolar_y_el_timestamp(history_store):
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

    pagina = await history_store.load_page("a", "gateway", "s1", None, 10)

    tool, asistente = pagina[0][1], pagina[1][1]
    assert tool.role == Role.TOOL and tool.tool_call_id == "c1"
    assert asistente.tool_calls and asistente.tool_calls[0]["id"] == "c1"
    assert tool.timestamp is not None


async def test_load_page_ignora_la_ventana_max_messages(history_store_limited):
    await _poblar(history_store_limited, "a", "s1", 8)

    pagina = await history_store_limited.load_page("a", "gateway", "s1", None, 50)

    assert len(pagina) == 8
