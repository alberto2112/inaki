"""Fuentes de mensajes en vuelo (`inaki/kernel/domain/inflight.py`)."""

from __future__ import annotations

from inaki.kernel.domain.inflight import InflightQueue, InflightFromHistory
from inaki.shared.message import Message, Role


class _RecordingStore:
    """Registra cada llamada; ``load_user_messages_since`` avanza el cursor en 1."""

    def __init__(self, last_id: int = 3) -> None:
        self.calls: list[object] = []
        self._last_id = last_id

    async def last_row_id(self, agent_id: str, channel: str = "", chat_id: str = "") -> int:
        self.calls.append(("last_row_id", agent_id, channel, chat_id))
        return self._last_id

    async def load_user_messages_since(
        self, agent_id: str, after_id: int, channel: str = "", chat_id: str = ""
    ) -> tuple[int, list[Message]]:
        self.calls.append(("since", after_id, channel, chat_id))
        return after_id + 1, [Message(role=Role.USER, content=f"m{after_id + 1}")]


_SCOPE = ("agent1", "gateway", "s1")


async def test_without_cursor_bootstraps_once_with_last_row_id():
    store = _RecordingStore(last_id=3)
    source = await InflightFromHistory.create(store, _SCOPE, None)  # type: ignore[arg-type]
    assert store.calls == [("last_row_id", "agent1", "gateway", "s1")]
    await source.pending()
    assert store.calls[1] == ("since", 3, "gateway", "s1")


async def test_with_explicit_cursor_does_not_query_last_row_id():
    store = _RecordingStore()
    source = await InflightFromHistory.create(store, _SCOPE, 7)  # type: ignore[arg-type]
    await source.pending()
    assert store.calls == [("since", 7, "gateway", "s1")]


async def test_cursor_advances_with_what_store_returns():
    store = _RecordingStore()
    source = await InflightFromHistory.create(store, _SCOPE, 7)  # type: ignore[arg-type]
    first_items = await source.pending()
    await source.pending()
    assert [m.content for m in first_items] == ["m8"]
    assert [c[1] for c in store.calls] == [7, 8]


async def test_queue_drains_in_order_and_ends_empty():
    tail = InflightQueue()
    tail.enqueue(Message(role=Role.USER, content="a"))
    tail.enqueue(Message(role=Role.USER, content="b"))
    assert [m.content for m in await tail.pending()] == ["a", "b"]
    assert await tail.pending() == []
