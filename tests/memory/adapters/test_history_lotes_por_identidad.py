"""Lotes pendientes de consolidación por identidad (SQLite real).

Cubre ISM-4 / ISM-6 / CI-9: la consolidación agrupa por identidad efectiva
(``COALESCE(conversation_identity, conversación)``) y marca por ids de fila.
"""

from __future__ import annotations

import pytest

from inaki.kernel.ports.history_port import LotePendiente
from inaki.memory.adapters.sqlite_history_store import (
    HistoryStoreSettings,
    SQLiteHistoryStore,
)
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role

USUARIO = IdentityScope("user", "alberto")


@pytest.fixture
def store(tmp_path):
    return SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "lotes.db")))


def _u(texto: str) -> Message:
    return Message(role=Role.USER, content=texto)


async def test_dos_conversaciones_misma_identidad_un_lote(store):
    await store.save_identity("ag", IdentityScope("telegram", "1"), USUARIO)
    await store.save_identity("ag", IdentityScope("cli", "app"), USUARIO)
    id_a = await store.append("ag", _u("desde telegram"), channel="telegram", chat_id="1")
    id_b = await store.append("ag", _u("desde la app"), channel="cli", chat_id="app")

    lotes = await store.load_uninfused_por_identidad("ag")

    assert len(lotes) == 1
    assert isinstance(lotes[0], LotePendiente)
    assert lotes[0].identidad == USUARIO
    assert lotes[0].ids == (id_a, id_b)
    assert [m.content for m in lotes[0].mensajes] == ["desde telegram", "desde la app"]


async def test_conversacion_sin_identidad_lote_propio(store):
    await store.append("ag", _u("a"), channel="telegram", chat_id="1")
    await store.append("ag", _u("b"), channel="telegram", chat_id="2")

    lotes = await store.load_uninfused_por_identidad("ag")

    assert [lote.identidad for lote in lotes] == [
        IdentityScope("telegram", "1"),
        IdentityScope("telegram", "2"),
    ]


async def test_ids_incluyen_filas_tool(store):
    id_u = await store.append("ag", _u("hola"), channel="telegram", chat_id="1")
    id_t = await store.append(
        "ag",
        Message(role=Role.TOOL, content="resultado", tool_call_id="c1"),
        channel="telegram",
        chat_id="1",
    )

    (lote,) = await store.load_uninfused_por_identidad("ag")

    assert lote.ids == (id_u, id_t)


async def test_mark_infused_ids_solo_esas(store):
    id_1 = await store.append("ag", _u("uno"), channel="telegram", chat_id="1")
    await store.append("ag", _u("dos"), channel="telegram", chat_id="1")

    marcadas = await store.mark_infused_ids("ag", (id_1,))

    assert marcadas == 1
    (lote,) = await store.load_uninfused_por_identidad("ag")
    assert [m.content for m in lote.mensajes] == ["dos"]


async def test_mark_infused_ids_no_toca_otro_agente(store):
    id_a = await store.append("a", _u("de a"), channel="telegram", chat_id="1")
    await store.append("b", _u("de b"), channel="telegram", chat_id="1")

    assert await store.mark_infused_ids("b", (id_a,)) == 0
    assert len(await store.load_uninfused_por_identidad("a")) == 1


async def test_mark_infused_ids_vacio_es_cero(store):
    assert await store.mark_infused_ids("ag", ()) == 0


async def test_mensaje_llegado_durante_queda_pendiente(store):
    """El mensaje que entra entre la lectura del lote y el marcado NO se pierde."""
    await store.append("ag", _u("viejo"), channel="telegram", chat_id="1")
    (lote,) = await store.load_uninfused_por_identidad("ag")

    await store.append("ag", _u("llegó durante"), channel="telegram", chat_id="1")
    await store.mark_infused_ids("ag", lote.ids)

    (pendiente,) = await store.load_uninfused_por_identidad("ag")
    assert [m.content for m in pendiente.mensajes] == ["llegó durante"]


async def test_filtro_channels_por_canal_de_la_conversacion(store):
    await store.append("ag", _u("tg"), channel="telegram", chat_id="1")
    await store.append("ag", _u("cli"), channel="cli", chat_id="")

    lotes = await store.load_uninfused_por_identidad("ag", channels=["telegram"])

    assert [m.content for lote in lotes for m in lote.mensajes] == ["tg"]


async def test_excluye_infused_y_otro_agente(store):
    id_1 = await store.append("ag", _u("ya"), channel="telegram", chat_id="1")
    await store.append("otro", _u("ajeno"), channel="telegram", chat_id="1")
    await store.mark_infused_ids("ag", (id_1,))

    assert await store.load_uninfused_por_identidad("ag") == []
