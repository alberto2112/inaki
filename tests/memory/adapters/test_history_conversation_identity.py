"""Identidad por CONVERSACIÓN en history.db (tabla ``conversation_identity``).

SQLite real. Cubre ISM-2 / ISM-6: la identidad de una conversación se guarda una
vez (no por fila), se pisa con upsert y sobrevive a ``clear``.
"""

from __future__ import annotations

import sqlite3

import pytest

from inaki.memory.adapters.sqlite_history_store import (
    HistoryStoreSettings,
    SQLiteHistoryStore,
)
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role

CONV = IdentityScope("telegram", "123")


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "history_identity.db")


@pytest.fixture
def store(db_path):
    return SQLiteHistoryStore(HistoryStoreSettings(db_filename=db_path))


async def test_save_y_load(store):
    await store.save_identity("ag", CONV, IdentityScope("user", "alberto"))

    assert await store.load_identity("ag", "telegram", "123") == IdentityScope("user", "alberto")


async def test_load_without_saved_identity_returns_none(store):
    assert await store.load_identity("ag", "telegram", "123") is None


async def test_isolation_per_agent_and_conversation(store):
    await store.save_identity("ag", CONV, IdentityScope("user", "alberto"))

    assert await store.load_identity("otro", "telegram", "123") is None
    assert await store.load_identity("ag", "telegram", "999") is None


async def test_upsert_overwrites(store, db_path):
    await store.save_identity("ag", CONV, IdentityScope("user", "alberto"))
    await store.save_identity("ag", CONV, IdentityScope("telegram", "123"))

    assert await store.load_identity("ag", "telegram", "123") == IdentityScope("telegram", "123")
    with sqlite3.connect(db_path) as c:
        (n,) = c.execute("SELECT COUNT(*) FROM conversation_identity").fetchone()
    assert n == 1


async def test_clear_does_not_delete_identity(store):
    await store.append("ag", Message(role=Role.USER, content="hola"), "telegram", "123")
    await store.save_identity("ag", CONV, IdentityScope("user", "alberto"))

    await store.clear("ag")
    await store.clear("ag", "telegram", "123")

    assert await store.load_identity("ag", "telegram", "123") == IdentityScope("user", "alberto")


async def test_schema_idempotent_on_old_db(db_path):
    # DB preexistente: solo `history`, sin conversation_identity.
    with sqlite3.connect(db_path) as c:
        c.execute(
            "CREATE TABLE history (id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL,"
            " role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL,"
            " infused INTEGER NOT NULL DEFAULT 0, channel TEXT NOT NULL DEFAULT '',"
            " chat_id TEXT NOT NULL DEFAULT '')"
        )
        c.execute(
            "INSERT INTO history (agent_id, role, content, created_at) "
            "VALUES ('ag', 'user', 'viejo', '2026-01-01T00:00:00+00:00')"
        )

    store = SQLiteHistoryStore(HistoryStoreSettings(db_filename=db_path))
    assert await store.load_identity("ag", "telegram", "123") is None
    await store.save_identity("ag", CONV, IdentityScope("user", "alberto"))
    # Reabrir (segundo _ensure_schema) no rompe ni pierde nada.
    store2 = SQLiteHistoryStore(HistoryStoreSettings(db_filename=db_path))
    assert await store2.load_identity("ag", "telegram", "123") == IdentityScope("user", "alberto")
    assert [m.content for m in await store2.load("ag")] == ["viejo"]
