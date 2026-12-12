"""Instrucciones propias de una sesión: ``/v1/sessions/{id}/instructions`` y su fuente."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.service import SessionInstructions
from inaki.channels.gateway.sessions import PERSISTENT_TYPE, SqliteSessions
from inaki.kernel.domain.identity import UserRole, ResolvedUser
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


async def test_source_provides_session_instructions(tmp_path: Path) -> None:
    sessions = SqliteSessions(tmp_path / "gateway.db")
    s = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)
    await sessions.set_instructions("marta", s.session_id, "Sé breve.")
    source = SessionInstructions(sessions)

    assert await source.instructions(s.session_id) == "Sé breve."
    assert await source.instructions("efimera-o-inexistente") == ""


async def test_deleting_session_deletes_its_instructions(tmp_path: Path) -> None:
    sessions = SqliteSessions(tmp_path / "gateway.db")
    s = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)
    await sessions.set_instructions("marta", s.session_id, "Sé breve.")

    assert await sessions.delete("marta", s.session_id) is True
    # Re-crear con el mismo id no hereda nada de la sesión borrada.
    await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW, session_id=s.session_id)

    assert await SessionInstructions(sessions).instructions(s.session_id) == ""


async def test_instructions_of_nonexistent_session_are_not_saved(tmp_path: Path) -> None:
    sessions = SqliteSessions(tmp_path / "gateway.db")
    s = await sessions.create("marta", "dev", PERSISTENT_TYPE, None, NOW)

    await sessions.set_instructions("marta", "borrada", "Sé breve.")
    await sessions.set_instructions("luis", s.session_id, "Ajena.")

    assert await sessions.instructions("borrada") == ""
    assert await sessions.instructions(s.session_id) == ""
