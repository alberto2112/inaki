"""Lotes pendientes de consolidación por identidad (SQLite real).

Cubre ISM-4 / ISM-6 / CI-9: la consolidación agrupa por identidad efectiva
(``COALESCE(conversation_identity, conversación)``) y marca por ids de fila.
"""

from __future__ import annotations

import pytest

from inaki.kernel.ports.history_port import PendingBatch
from inaki.memory.adapters.sqlite_history_store import (
    HistoryStoreSettings,
    SQLiteHistoryStore,
)
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role

USER = IdentityScope("user", "alberto")


@pytest.fixture
def store(tmp_path):
    return SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "lotes.db")))


def _u(text: str) -> Message:
    return Message(role=Role.USER, content=text)


async def test_two_conversations_same_identity_one_batch(store):
    await store.save_identity("ag", IdentityScope("telegram", "1"), USER)
    await store.save_identity("ag", IdentityScope("cli", "app"), USER)
    id_a = await store.append("ag", _u("desde telegram"), channel="telegram", chat_id="1")
    id_b = await store.append("ag", _u("desde la app"), channel="cli", chat_id="app")

    batches = await store.load_uninfused_by_identity("ag")

    assert len(batches) == 1
    assert isinstance(batches[0], PendingBatch)
    assert batches[0].identity == USER
    assert batches[0].ids == (id_a, id_b)
    assert [m.content for m in batches[0].messages] == ["desde telegram", "desde la app"]


async def test_conversation_without_identity_has_own_batch(store):
    await store.append("ag", _u("a"), channel="telegram", chat_id="1")
    await store.append("ag", _u("b"), channel="telegram", chat_id="2")

    batches = await store.load_uninfused_by_identity("ag")

    assert [batch.identity for batch in batches] == [
        IdentityScope("telegram", "1"),
        IdentityScope("telegram", "2"),
    ]


async def test_ids_include_tool_rows(store):
    id_u = await store.append("ag", _u("hola"), channel="telegram", chat_id="1")
    id_t = await store.append(
        "ag",
        Message(role=Role.TOOL, content="resultado", tool_call_id="c1"),
        channel="telegram",
        chat_id="1",
    )

    (batch,) = await store.load_uninfused_by_identity("ag")

    assert batch.ids == (id_u, id_t)


async def test_mark_infused_ids_only_those(store):
    id_1 = await store.append("ag", _u("uno"), channel="telegram", chat_id="1")
    await store.append("ag", _u("dos"), channel="telegram", chat_id="1")

    marked = await store.mark_infused_ids("ag", (id_1,))

    assert marked == 1
    (batch,) = await store.load_uninfused_by_identity("ag")
    assert [m.content for m in batch.messages] == ["dos"]


async def test_mark_infused_ids_does_not_touch_other_agent(store):
    id_a = await store.append("a", _u("de a"), channel="telegram", chat_id="1")
    await store.append("b", _u("de b"), channel="telegram", chat_id="1")

    assert await store.mark_infused_ids("b", (id_a,)) == 0
    assert len(await store.load_uninfused_by_identity("a")) == 1


async def test_mark_infused_ids_empty_is_zero(store):
    assert await store.mark_infused_ids("ag", ()) == 0


async def test_message_arrived_during_remains_pending(store):
    """El mensaje que entra entre la lectura del lote y el marcado NO se pierde."""
    await store.append("ag", _u("viejo"), channel="telegram", chat_id="1")
    (batch,) = await store.load_uninfused_by_identity("ag")

    await store.append("ag", _u("llegó durante"), channel="telegram", chat_id="1")
    await store.mark_infused_ids("ag", batch.ids)

    (pending,) = await store.load_uninfused_by_identity("ag")
    assert [m.content for m in pending.messages] == ["llegó durante"]


async def test_channels_filter_by_conversation_channel(store):
    await store.append("ag", _u("tg"), channel="telegram", chat_id="1")
    await store.append("ag", _u("cli"), channel="cli", chat_id="")

    batches = await store.load_uninfused_by_identity("ag", channels=["telegram"])

    assert [m.content for batch in batches for m in batch.messages] == ["tg"]


async def test_excludes_infused_and_other_agent(store):
    id_1 = await store.append("ag", _u("ya"), channel="telegram", chat_id="1")
    await store.append("otro", _u("ajeno"), channel="telegram", chat_id="1")
    await store.mark_infused_ids("ag", (id_1,))

    assert await store.load_uninfused_by_identity("ag") == []
