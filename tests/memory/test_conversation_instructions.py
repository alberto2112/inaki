"""``conversation_instructions`` en ``history.db``: una fila por ``(agente, canal, chat)``."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.conversation_instructions import MAX_INSTRUCTIONS_CHARS
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role

CHAT = IdentityScope("telegram", "-100")


@pytest.fixture
def store(tmp_path: Path) -> SQLiteHistoryStore:
    return SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "history.db")))


async def test_saved_text_is_trimmed_and_replaced(store: SQLiteHistoryStore) -> None:
    assert await store.load_instructions("dev", CHAT) == ""

    await store.save_instructions("dev", CHAT, "  Sé breve.\n")
    assert await store.load_instructions("dev", CHAT) == "Sé breve."

    await store.save_instructions("dev", CHAT, "En inglés.")
    assert await store.load_instructions("dev", CHAT) == "En inglés."


async def test_isolated_by_agent_channel_and_chat(store: SQLiteHistoryStore) -> None:
    await store.save_instructions("dev", CHAT, "Sé breve.")

    assert await store.load_instructions("ana", CHAT) == ""
    assert await store.load_instructions("dev", IdentityScope("gateway", "-100")) == ""
    assert await store.load_instructions("dev", IdentityScope("telegram", "-200")) == ""


async def test_empty_text_removes_the_row(store: SQLiteHistoryStore, tmp_path: Path) -> None:
    await store.save_instructions("dev", CHAT, "Sé breve.")
    await store.save_instructions("dev", CHAT, "   ")

    with sqlite3.connect(tmp_path / "history.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM conversation_instructions").fetchone() == (0,)


async def test_only_if_absent_never_overwrites(store: SQLiteHistoryStore) -> None:
    await store.save_instructions("dev", CHAT, "Nueva.")
    await store.save_instructions("dev", CHAT, "Vieja.", only_if_absent=True)

    assert await store.load_instructions("dev", CHAT) == "Nueva."


@pytest.mark.parametrize("scoped", [True, False])
async def test_clearing_history_keeps_them(store: SQLiteHistoryStore, scoped: bool) -> None:
    await store.append("dev", Message(role=Role.USER, content="hola"), *CHAT)
    await store.save_instructions("dev", CHAT, "Sé breve.")

    await (store.clear("dev", *CHAT) if scoped else store.clear("dev"))

    assert await store.load("dev", *CHAT) == []
    assert await store.load_instructions("dev", CHAT) == "Sé breve."


async def test_rejects_long_text_and_unnamed_conversations(store: SQLiteHistoryStore) -> None:
    await store.save_instructions("dev", CHAT, "x" * MAX_INSTRUCTIONS_CHARS)
    with pytest.raises(ValueError, match="4000"):
        await store.save_instructions("dev", CHAT, "x" * (MAX_INSTRUCTIONS_CHARS + 1))
    with pytest.raises(ValueError, match="conversación"):
        await store.save_instructions("dev", IdentityScope("", ""), "Sé breve.")
