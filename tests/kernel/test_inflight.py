"""Fuentes de mensajes en vuelo (`inaki/kernel/domain/inflight.py`)."""

from __future__ import annotations

from inaki.kernel.domain.inflight import ColaInflight, InflightDesdeHistorial
from inaki.shared.message import Message, Role


class _StoreQueRegistra:
    """Registra cada llamada; ``load_user_messages_since`` avanza el cursor en 1."""

    def __init__(self, ultimo_id: int = 3) -> None:
        self.llamadas: list[object] = []
        self._ultimo_id = ultimo_id

    async def last_row_id(self, agent_id: str, channel: str = "", chat_id: str = "") -> int:
        self.llamadas.append(("last_row_id", agent_id, channel, chat_id))
        return self._ultimo_id

    async def load_user_messages_since(
        self, agent_id: str, after_id: int, channel: str = "", chat_id: str = ""
    ) -> tuple[int, list[Message]]:
        self.llamadas.append(("since", after_id, channel, chat_id))
        return after_id + 1, [Message(role=Role.USER, content=f"m{after_id + 1}")]


_SCOPE = ("agent1", "android", "s1")


async def test_sin_cursor_bootstrapea_una_sola_vez_con_last_row_id():
    store = _StoreQueRegistra(ultimo_id=3)
    fuente = await InflightDesdeHistorial.crear(store, _SCOPE, None)  # type: ignore[arg-type]
    assert store.llamadas == [("last_row_id", "agent1", "android", "s1")]
    await fuente.pendientes()
    assert store.llamadas[1] == ("since", 3, "android", "s1")


async def test_con_cursor_explicito_no_consulta_last_row_id():
    store = _StoreQueRegistra()
    fuente = await InflightDesdeHistorial.crear(store, _SCOPE, 7)  # type: ignore[arg-type]
    await fuente.pendientes()
    assert store.llamadas == [("since", 7, "android", "s1")]


async def test_el_cursor_avanza_con_lo_que_devuelve_el_store():
    store = _StoreQueRegistra()
    fuente = await InflightDesdeHistorial.crear(store, _SCOPE, 7)  # type: ignore[arg-type]
    primeros = await fuente.pendientes()
    await fuente.pendientes()
    assert [m.content for m in primeros] == ["m8"]
    assert [c[1] for c in store.llamadas] == [7, 8]


async def test_cola_drena_en_orden_y_queda_vacia():
    cola = ColaInflight()
    cola.encolar(Message(role=Role.USER, content="a"))
    cola.encolar(Message(role=Role.USER, content="b"))
    assert [m.content for m in await cola.pendientes()] == ["a", "b"]
    assert await cola.pendientes() == []
