"""Instrucciones propias de una sesión: ``/v1/sessions/{id}/instructions`` y su paso a ``history.db``."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.instructions import SessionInstructions
from inaki.channels.gateway.service import SessionNotFoundError
from inaki.channels.gateway.sessions import PERSISTENT_TYPE, SqliteSessions
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.identity import IdentityScope
from tests.channels.gateway.conftest import link
from tests.conftest import FakeIdentityGate

NOW = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def luis() -> ResolvedUser:
    return ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))


@pytest.fixture
def h_marta(store, fake_identity_gate: FakeIdentityGate, marta) -> dict[str, str]:
    return link(store, fake_identity_gate, marta, "dev-m", "tok-marta")


@pytest.fixture
def h_luis(store, fake_identity_gate: FakeIdentityGate, luis) -> dict[str, str]:
    return link(store, fake_identity_gate, luis, "dev-l", "tok-luis")


def _create(client: TestClient, headers: dict[str, str]) -> str:
    r = client.post("/v1/sessions", json={"agent_id": "dev"}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["sesion"]["session_id"]


def _url(sid: str) -> str:
    return f"/v1/sessions/{sid}/instructions"


def test_new_session_has_no_instructions(client: TestClient, h_marta: dict[str, str]) -> None:
    sid = _create(client, h_marta)

    r = client.get(_url(sid), headers=h_marta)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "instrucciones": ""}


def test_setting_instructions_saves_them_trimmed(
    client: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _create(client, h_marta)

    r = client.put(_url(sid), json={"instrucciones": "  Respondé en inglés.\n"}, headers=h_marta)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "instrucciones": "Respondé en inglés."}
    assert client.get(_url(sid), headers=h_marta).json()["instrucciones"] == ("Respondé en inglés.")


def test_setting_empty_text_deletes_them(client: TestClient, h_marta: dict[str, str]) -> None:
    sid = _create(client, h_marta)
    client.put(_url(sid), json={"instrucciones": "Sé breve."}, headers=h_marta)

    r = client.put(_url(sid), json={"instrucciones": "   "}, headers=h_marta)

    assert r.json() == {"session_id": sid, "instrucciones": ""}
    assert client.get(_url(sid), headers=h_marta).json()["instrucciones"] == ""


def test_inbox_also_accepts_instructions(client: TestClient, h_marta: dict[str, str]) -> None:
    items = client.get("/v1/sessions", headers=h_marta).json()["sesiones"]
    inbox = next(s for s in items if s["tipo"] == "bandeja")["session_id"]

    r = client.put(_url(inbox), json={"instrucciones": "Resúmelo todo."}, headers=h_marta)

    assert r.status_code == 200
    assert r.json()["instrucciones"] == "Resúmelo todo."


def test_foreign_or_nonexistent_session_is_404_and_invalid_body_422(
    client: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    sid = _create(client, h_marta)
    client.put(_url(sid), json={"instrucciones": "Secreto de Marta."}, headers=h_marta)

    foreign_get = client.get(_url(sid), headers=h_luis)
    foreign_put = client.put(_url(sid), json={"instrucciones": "x"}, headers=h_luis)
    missing = client.get(_url("nope"), headers=h_marta)
    without_field = client.put(_url(sid), json={}, headers=h_marta)
    long_text = client.put(_url(sid), json={"instrucciones": "x" * 4001}, headers=h_marta)

    assert foreign_get.status_code == 404 and foreign_put.status_code == 404
    assert foreign_get.json()["error"] == "sesion_no_encontrada"
    assert missing.status_code == 404
    assert without_field.status_code == 422 and long_text.status_code == 422
    assert client.get(_url(sid), headers=h_marta).json()["instrucciones"] == ("Secreto de Marta.")


def test_routes_require_bearer(client: TestClient) -> None:
    assert client.get(_url("s1")).status_code == 401
    assert client.put(_url("s1"), json={"instrucciones": "x"}).status_code == 401


async def _legacy_row(sessions: SqliteSessions, sid: str, text: str) -> None:
    """Una fila como las que dejaba la versión que guardaba las instrucciones en ``gateway.db``."""
    await sessions.ensure_schema()
    async with sessions._connect() as db:
        await db.execute("INSERT INTO instrucciones_sesion VALUES (?, 'marta', ?)", (sid, text))
        await db.commit()


async def _legacy_ids(sessions: SqliteSessions) -> list[str]:
    async with sessions._connect() as db:
        return [
            r[0] for r in await db.execute_fetchall("SELECT session_id FROM instrucciones_sesion")
        ]


@pytest.fixture
def sessions(tmp_path: Path) -> SqliteSessions:
    return SqliteSessions(tmp_path / "gateway.db")


def test_api_writes_where_the_turn_reads(
    client: TestClient, h_marta: dict[str, str], history: SQLiteHistoryStore
) -> None:
    sid = _create(client, h_marta)
    client.put(_url(sid), json={"instrucciones": "Sé breve."}, headers=h_marta)

    scope = IdentityScope("gateway", sid)
    assert asyncio.run(history.load_instructions("dev", scope)) == "Sé breve."


async def test_deleting_forgets_them(sessions: SqliteSessions, history: SQLiteHistoryStore) -> None:
    s = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)
    instructions = SessionInstructions(sessions, {"dev": history})
    await instructions.save(s, "Sé breve.")

    await instructions.delete(s)

    assert await instructions.load(s) == ""


async def test_saving_on_a_session_deleted_meanwhile_leaves_nothing(
    sessions: SqliteSessions, history: SQLiteHistoryStore
) -> None:
    s = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)
    await sessions.delete("marta", s.session_id)

    with pytest.raises(SessionNotFoundError):
        await SessionInstructions(sessions, {"dev": history}).save(s, "Sé breve.")

    assert await history.load_instructions("dev", IdentityScope("gateway", s.session_id)) == ""


async def test_migration_moves_rows_once_and_never_overwrites(
    sessions: SqliteSessions, history: SQLiteHistoryStore
) -> None:
    old = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)
    edited = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)
    orphan = await sessions.create("marta", "retirado", PERSISTENT_TYPE, None, NOW)
    for s in (old, edited, orphan):
        await _legacy_row(sessions, s.session_id, "Vieja.")
    await history.save_instructions("dev", IdentityScope("gateway", edited.session_id), "Nueva.")
    instructions = SessionInstructions(sessions, {"dev": history})

    await instructions.migrate()

    assert await instructions.load(old) == "Vieja."
    assert await instructions.load(edited) == "Nueva."
    # La de un agente que no está se conserva: se reintenta cuando vuelva.
    assert await _legacy_ids(sessions) == [orphan.session_id]

    await instructions.save(old, "")
    await instructions.migrate()
    assert await instructions.load(old) == ""


async def test_a_pending_legacy_row_is_adopted_and_does_not_come_back(
    sessions: SqliteSessions, history: SQLiteHistoryStore
) -> None:
    """Sin migración previa (CLI con el daemon parado) se ve la vieja, y borrarla es definitivo."""
    s = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)
    await _legacy_row(sessions, s.session_id, "Vieja.")
    instructions = SessionInstructions(sessions, {"dev": history})

    assert await instructions.load(s) == "Vieja."
    await _legacy_row(sessions, s.session_id, "Vieja.")
    await instructions.save(s, "")
    await instructions.migrate()

    assert await instructions.load(s) == ""


async def test_a_failing_history_does_not_stop_the_migration(
    sessions: SqliteSessions, history: SQLiteHistoryStore, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken:
        async def save_instructions(self, *_: object, **__: object) -> None:
            raise sqlite3.OperationalError("Secreto de Marta.")

    bad = await sessions.create("marta", "roto", PERSISTENT_TYPE, None, NOW)
    good = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)
    for s in (bad, good):
        await _legacy_row(sessions, s.session_id, "Vieja.")
    instructions = SessionInstructions(sessions, {"roto": Broken(), "dev": history})  # type: ignore[dict-item]

    await instructions.migrate()

    assert await instructions.load(good) == "Vieja."
    assert await _legacy_ids(sessions) == [bad.session_id]
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert "roto" in record.getMessage() and "Secreto" not in caplog.text
