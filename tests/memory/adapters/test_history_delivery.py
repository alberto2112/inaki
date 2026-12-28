"""Delivery state of a user message: queued, deposited, or read by the agent.

``encolado`` rows wait for the live turn to drain them. Draining and withdrawing compete for
the same row, and exactly one of them wins it.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, MessageDelivery, Role

SCOPE = ("dev", "gateway", "s1")
QUEUED = MessageDelivery.QUEUED
DEPOSITED = MessageDelivery.DEPOSITED


@pytest.fixture
def store(tmp_path: Path) -> SQLiteHistoryStore:
    return SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "h.db")))


async def _add(
    store: SQLiteHistoryStore,
    text: str,
    delivery: MessageDelivery | None = None,
    *,
    cmid: str | None = None,
    role: Role = Role.USER,
    chat: str = "s1",
) -> int:
    row_id = await store.append(
        "dev",
        Message(role=role, content=text, client_message_id=cmid, delivery=delivery),
        channel="gateway",
        chat_id=chat,
    )
    assert row_id is not None
    return row_id


async def _drain(store: SQLiteHistoryStore, cursor: int) -> tuple[int, list[Message]]:
    return await store.load_user_messages_since("dev", cursor, channel="gateway", chat_id="s1")


async def _state(store: SQLiteHistoryStore) -> dict[str, MessageDelivery | None]:
    return {m.content: m.delivery for _, m in await store.load_page(*SCOPE, None, 50)}


async def test_the_delivery_state_is_kept_and_a_plain_message_has_none(store) -> None:
    await _add(store, "plain")
    await _add(store, "queued", QUEUED)
    await _add(store, "file", DEPOSITED)
    assert await _state(store) == {"plain": None, "queued": QUEUED, "file": DEPOSITED}


async def test_the_context_of_a_turn_leaves_out_what_is_still_queued(store) -> None:
    await _add(store, "plain")
    await _add(store, "queued", QUEUED)
    await _add(store, "file", DEPOSITED)
    seen = await store.load("dev", channel="gateway", chat_id="s1")
    assert [m.content for m in seen] == ["plain", "file"]


async def test_the_drain_reads_queued_rows_once_and_says_which_were_waiting(store) -> None:
    first = await _add(store, "turn")
    row = await _add(store, "queued", QUEUED, cmid="c1")
    cursor, drained = await _drain(store, first)
    assert [(m.content, m.delivery, m.row_id) for m in drained] == [("queued", QUEUED, row)]
    assert cursor == row
    assert await _state(store) == {"turn": None, "queued": None}
    assert await _drain(store, cursor) == (cursor, [])


async def test_the_drain_reaches_a_queued_row_behind_the_cursor_without_moving_back(store) -> None:
    await _add(store, "left over", QUEUED)
    last = await _add(store, "answer", role=Role.ASSISTANT)
    cursor, drained = await _drain(store, last)
    assert [m.content for m in drained] == ["left over"]
    assert cursor == last


async def test_the_drain_does_not_touch_other_conversations(store) -> None:
    await _add(store, "other", QUEUED, chat="s2")
    assert await _drain(store, 0) == (0, [])
    assert await store.last_queued_id("dev", "gateway", "s2") > 0


async def test_a_deposited_row_is_marked_read_once_up_to_the_turn(store) -> None:
    row = await _add(store, "file", DEPOSITED, cmid="c1")
    turn = await _add(store, "turn")
    await _add(store, "later", DEPOSITED)
    await _add(store, "queued", QUEUED)
    taken = await store.take_waiting("dev", turn, channel="gateway", chat_id="s1")
    assert [(m.row_id, m.client_message_id, m.delivery) for m in taken] == [(row, "c1", DEPOSITED)]
    assert await store.take_waiting("dev", turn, channel="gateway", chat_id="s1") == []
    assert (await _state(store))["later"] is DEPOSITED


async def test_withdraw_removes_the_queued_rows_and_ignores_the_missing_ones(store) -> None:
    a = await _add(store, "a", QUEUED, cmid="a")
    b = await _add(store, "b", QUEUED, cmid="b")
    await _add(store, "c", QUEUED, cmid="c")
    assert await store.withdraw_queued(*SCOPE, ["a", "b", "gone"]) == [(a, "a"), (b, "b")]
    assert await _state(store) == {"c": QUEUED}
    assert await store.withdraw_queued(*SCOPE, ["a", "b"]) == []


@pytest.mark.parametrize("state", [None, DEPOSITED])
async def test_withdraw_removes_nothing_when_the_first_is_not_queued(store, state) -> None:
    await _add(store, "a", state, cmid="a")
    await _add(store, "b", QUEUED, cmid="b")
    assert await store.withdraw_queued(*SCOPE, ["a", "b"]) is None
    assert await _state(store) == {"a": state, "b": QUEUED}


async def test_withdraw_skips_a_follower_the_agent_already_read(store) -> None:
    a = await _add(store, "a", QUEUED, cmid="a")
    await _add(store, "b", cmid="b")
    assert await store.withdraw_queued(*SCOPE, ["a", "b"]) == [(a, "a")]
    assert await _state(store) == {"b": None}


async def test_only_a_queued_row_can_be_enriched(store) -> None:
    queued = await _add(store, "photo", QUEUED)
    read = await _add(store, "read")
    assert await store.enrich_queued("dev", queued, "photo + analysis")
    assert not await store.enrich_queued("dev", read, "changed")
    assert not await store.enrich_queued("dev", 999, "nobody")
    assert await _state(store) == {"photo + analysis": QUEUED, "read": None}


async def test_the_last_queued_id_is_zero_when_nothing_waits(store) -> None:
    assert await store.last_queued_id(*SCOPE) == 0
    row = await _add(store, "a", QUEUED)
    await _add(store, "answer", role=Role.ASSISTANT)
    assert await store.last_queued_id(*SCOPE) == row


async def test_memory_does_not_learn_from_what_the_agent_has_not_read(store) -> None:
    await _add(store, "read")
    await _add(store, "queued", QUEUED)
    (batch,) = await store.load_uninfused_by_identity("dev")
    assert [m.content for m in batch.messages] == ["read"]
    assert await store.count_uninfused("dev", IdentityScope("gateway", "s1")) == 1


async def test_a_database_without_the_column_reads_its_messages_as_read(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE history (id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL,"
            " role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL,"
            " infused INTEGER NOT NULL DEFAULT 0, channel TEXT NOT NULL DEFAULT '',"
            " chat_id TEXT NOT NULL DEFAULT '', tool_calls TEXT, tool_call_id TEXT,"
            " full_ref TEXT, full_content TEXT, origin TEXT)"
        )
        db.execute(
            "INSERT INTO history (agent_id, role, content, created_at, channel, chat_id)"
            " VALUES ('dev', 'user', 'old', '2026-01-01T00:00:00+00:00', 'gateway', 's1')"
        )
    store = SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(path)))
    assert await _state(store) == {"old": None}
    assert [m.content for m in await store.load("dev", "gateway", "s1")] == ["old"]


async def test_a_message_is_either_read_or_withdrawn_never_both_nor_neither(store) -> None:
    for i in range(200):
        cursor = await store.last_row_id(*SCOPE)
        await _add(store, f"m{i}", QUEUED, cmid=f"c{i}")
        # Alternate who starts so that both sides win some rounds.
        jobs = [_drain(store, cursor), store.withdraw_queued(*SCOPE, [f"c{i}"])]
        if i % 2:
            withdrawn, (_, drained) = await asyncio.gather(*reversed(jobs))
        else:
            (_, drained), withdrawn = await asyncio.gather(*jobs)
        read = [m.content for m in drained] == [f"m{i}"]
        assert read != bool(withdrawn), i
        assert (withdrawn is None) == read, i
