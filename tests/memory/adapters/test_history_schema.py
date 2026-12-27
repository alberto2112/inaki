"""
Test de integración: esquema SQLite de SQLiteHistoryStore con columnas channel + chat_id.

Cubre:
- Creación de tabla y verificación de índices en sqlite_master.
- INSERT + load con filtro por channel y chat_id.
- load sin filtros retorna todos los mensajes del agent.
- load con solo channel retorna todos los mensajes de ese canal (distintos chat_id).
- Separación entre agents distintos.
"""

from __future__ import annotations

import pytest

from inaki.memory.adapters.sqlite_history_store import (
    HistoryStoreSettings,
    SQLiteHistoryStore,
)
from inaki.shared.message import Message, Role

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def store(tmp_path):
    """SQLiteHistoryStore en disco temporal (no :memory: para poder inspeccionar sqlite_master)."""
    cfg = HistoryStoreSettings(db_filename=str(tmp_path / "history_schema_test.db"))
    s = SQLiteHistoryStore(cfg)
    # Disparar creación de esquema
    await s.load("dummy_agent")
    return s


def _user_msg(content: str) -> Message:
    return Message(role=Role.USER, content=content)


def _asst_msg(content: str) -> Message:
    return Message(role=Role.ASSISTANT, content=content)


# ---------------------------------------------------------------------------
# Verificación de esquema (índices)
# ---------------------------------------------------------------------------


async def test_indexes_exist(tmp_path):
    """Los tres índices requeridos deben aparecer en sqlite_master."""
    import aiosqlite

    cfg = HistoryStoreSettings(db_filename=str(tmp_path / "idx_check.db"))
    s = SQLiteHistoryStore(cfg)
    await s.load("dummy")  # crea el esquema

    async with aiosqlite.connect(str(tmp_path / "idx_check.db")) as conn:
        rows = await conn.execute_fetchall(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'history'"
        )

    index_names = {row[0] for row in rows}
    assert "idx_history_agent_channel" in index_names
    assert "idx_history_uninfused" in index_names
    assert "idx_history_channel_chat" in index_names


async def test_channel_and_chat_id_columns_exist(tmp_path):
    """Las columnas channel y chat_id deben estar presentes en PRAGMA table_info."""
    import aiosqlite

    cfg = HistoryStoreSettings(db_filename=str(tmp_path / "cols_check.db"))
    s = SQLiteHistoryStore(cfg)
    await s.load("dummy")

    async with aiosqlite.connect(str(tmp_path / "cols_check.db")) as conn:
        rows = await conn.execute_fetchall("PRAGMA table_info(history)")

    col_names = {row[1] for row in rows}  # columna 1 = name
    assert "channel" in col_names
    assert "chat_id" in col_names


# ---------------------------------------------------------------------------
# Insert + load filtrado por channel + chat_id
# ---------------------------------------------------------------------------


async def test_load_filtered_channel_and_chat_id(store):
    """load(channel=X, chat_id=Y) retorna solo mensajes con esos valores exactos."""
    await store.append("agente", _user_msg("msg telegram 123"), channel="telegram", chat_id="123")
    await store.append("agente", _user_msg("msg telegram 456"), channel="telegram", chat_id="456")
    await store.append("agente", _user_msg("msg cli"), channel="cli", chat_id="")

    msgs = await store.load("agente", channel="telegram", chat_id="123")
    assert len(msgs) == 1
    assert msgs[0].content == "msg telegram 123"


async def test_load_filtered_only_channel(store):
    """load(channel=X) sin chat_id retorna todos los mensajes de ese canal."""
    await store.append("agente", _user_msg("tg chat A"), channel="telegram", chat_id="A")
    await store.append("agente", _user_msg("tg chat B"), channel="telegram", chat_id="B")
    await store.append("agente", _user_msg("cli msg"), channel="cli", chat_id="")

    msgs = await store.load("agente", channel="telegram")
    assert len(msgs) == 2
    contents = {m.content for m in msgs}
    assert "tg chat A" in contents
    assert "tg chat B" in contents


async def test_load_without_filters_returns_all(store):
    """load() sin filtros retorna todos los mensajes del agente."""
    await store.append("agente", _user_msg("msg 1"), channel="telegram", chat_id="123")
    await store.append("agente", _user_msg("msg 2"), channel="cli", chat_id="")
    await store.append("agente", _asst_msg("resp 3"), channel="telegram", chat_id="456")

    msgs = await store.load("agente")
    assert len(msgs) == 3


async def test_load_channel_chat_id_no_messages_returns_empty_list(store):
    """load() con filtros que no coinciden con ningún mensaje retorna []."""
    await store.append("agente", _user_msg("en otro canal"), channel="telegram", chat_id="111")

    msgs = await store.load("agente", channel="telegram", chat_id="999")
    assert msgs == []


# ---------------------------------------------------------------------------
# Separación entre agents
# ---------------------------------------------------------------------------


async def test_separation_between_agents(store):
    """Mensajes de distintos agents no se mezclan."""
    await store.append("agente_1", _user_msg("de agente 1"), channel="telegram", chat_id="c")
    await store.append("agente_2", _user_msg("de agente 2"), channel="telegram", chat_id="c")

    msgs_1 = await store.load("agente_1")
    msgs_2 = await store.load("agente_2")

    assert len(msgs_1) == 1
    assert msgs_1[0].content == "de agente 1"
    assert len(msgs_2) == 1
    assert msgs_2[0].content == "de agente 2"


# ---------------------------------------------------------------------------
# load_uninfused_por_identidad con filtro de channels
# ---------------------------------------------------------------------------


async def _contents(store, channels=None) -> list[str]:
    batches = await store.load_uninfused_by_identity("agente", channels=channels)
    return [m.content for batch in batches for m in batch.messages]


async def test_load_uninfused_with_channels(store):
    """Con channels=['telegram'] retorna solo mensajes de ese canal."""
    await store.append("agente", _user_msg("tg msg"), channel="telegram", chat_id="1")
    await store.append("agente", _user_msg("cli msg"), channel="cli", chat_id="")

    assert await _contents(store, channels=["telegram"]) == ["tg msg"]


async def test_load_uninfused_without_channels_returns_all(store):
    """Sin channels retorna todos los mensajes no infused del agente."""
    await store.append("agente", _user_msg("tg msg"), channel="telegram", chat_id="1")
    await store.append("agente", _user_msg("cli msg"), channel="cli", chat_id="")

    assert len(await _contents(store)) == 2


async def test_load_uninfused_excludes_infused(store):
    """No retorna mensajes ya marcados como infused."""
    old_id = await store.append(
        "agente", _user_msg("para infusar"), channel="telegram", chat_id="1"
    )
    await store.mark_infused_ids("agente", [old_id])
    await store.append("agente", _user_msg("nuevo"), channel="telegram", chat_id="1")

    assert await _contents(store) == ["nuevo"]


# ---------------------------------------------------------------------------
# tool_ok
# ---------------------------------------------------------------------------


async def test_tool_ok_round_trips(store):
    for ok in (True, False, None):
        await store.append(
            "a", Message(role=Role.TOOL, content="x", tool_call_id="c", tool_ok=ok), "gateway", "s"
        )

    page = await store.load_page("a", "gateway", "s", None, 10)

    assert [m.tool_ok for _, m in reversed(page)] == [True, False, None]


async def test_database_without_the_added_columns_keeps_its_rows(tmp_path):
    """Una ``history.db`` de una versión anterior gana las columnas y conserva sus filas."""
    import aiosqlite

    path = str(tmp_path / "old.db")
    old = SQLiteHistoryStore(HistoryStoreSettings(db_filename=path))
    await old.append(
        "a", Message(role=Role.TOOL, content="viejo", tool_call_id="c"), "gateway", "s"
    )
    async with aiosqlite.connect(path) as conn:
        await conn.execute("ALTER TABLE history DROP COLUMN tool_ok")
        await conn.commit()

    store = SQLiteHistoryStore(HistoryStoreSettings(db_filename=path))
    await store.append(
        "a",
        Message(role=Role.TOOL, content="nuevo", tool_call_id="d", tool_ok=False),
        "gateway",
        "s",
    )

    page = await store.load_page("a", "gateway", "s", None, 10)
    assert [(m.content, m.tool_ok) for _, m in page] == [("nuevo", False), ("viejo", None)]
