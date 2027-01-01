"""``/v1/folders`` y ``PUT /v1/sessions/{id}/folder``: las carpetas de la lista de sesiones,
iguales en todos los dispositivos del usuario."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.sessions import SqliteSessions
from inaki.kernel.domain.identity import ResolvedUser, UserRole
from tests.channels.gateway.conftest import link
from tests.conftest import FakeIdentityGate

Headers = dict[str, str]


@pytest.fixture
def h_marta(store, fake_identity_gate: FakeIdentityGate, marta) -> Headers:
    return link(store, fake_identity_gate, marta, "dev-m", "tok-marta")


@pytest.fixture
def h_luis(store, fake_identity_gate: FakeIdentityGate) -> Headers:
    luis = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
    return link(store, fake_identity_gate, luis, "dev-l", "tok-luis")


def _session(client: TestClient, headers: Headers, agent_id: str = "dev") -> str:
    r = client.post("/v1/sessions", json={"agent_id": agent_id}, headers=headers)
    assert r.status_code == 201, r.text
    return str(r.json()["sesion"]["session_id"])


def _create(client: TestClient, headers: Headers, folder_id: str, name: str, position: int = 0):
    return client.post(
        "/v1/folders",
        json={"carpeta_id": folder_id, "nombre": name, "posicion": position},
        headers=headers,
    )


def _file(client: TestClient, headers: Headers, session_id: str, folder_id: str | None):
    return client.put(
        f"/v1/sessions/{session_id}/folder", json={"carpeta_id": folder_id}, headers=headers
    )


def _folders(client: TestClient, headers: Headers) -> list[dict]:
    r = client.get("/v1/folders", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["carpetas"]


def _notices(client: TestClient, user: str) -> int:
    """Cuántos ``folders.changed`` quedaron guardados para reenviar."""
    sessions = client.app.state.sessions  # type: ignore[attr-defined]
    events = asyncio.run(sessions.events_since(user, 0))
    assert all(e.payload == {} for e in events if e.kind == "folders.changed")
    return sum(e.kind == "folders.changed" for e in events)


def test_server_says_it_keeps_folders(client: TestClient, h_marta: Headers) -> None:
    assert "folders" in client.get("/v1/me", headers=h_marta).json()["capacidades"]


def test_routes_require_bearer(client: TestClient) -> None:
    assert client.get("/v1/folders").status_code == 401
    assert client.post("/v1/folders", json={}).status_code == 401
    assert client.patch("/v1/folders/a", json={}).status_code == 401
    assert client.delete("/v1/folders/a").status_code == 401
    assert client.put("/v1/sessions/a/folder", json={}).status_code == 401


def test_folders_come_in_order_with_their_sessions(client: TestClient, h_marta: Headers) -> None:
    sid = _session(client, h_marta)
    r = _create(client, h_marta, "f1", "  Casa  ", 0)
    assert r.status_code == 200, r.text
    assert r.json() == {
        "carpeta": {"carpeta_id": "f1", "nombre": "Casa", "posicion": 0, "sesiones": []}
    }
    _create(client, h_marta, "f2", "Obra", -1024)

    filed = _file(client, h_marta, sid, "f1")

    assert filed.status_code == 200
    assert filed.json() == {"session_id": sid, "carpeta_id": "f1"}
    assert _folders(client, h_marta) == [
        {"carpeta_id": "f2", "nombre": "Obra", "posicion": -1024, "sesiones": []},
        {"carpeta_id": "f1", "nombre": "Casa", "posicion": 0, "sesiones": [sid]},
    ]
    assert _notices(client, "marta") == 3


def test_repeating_a_request_changes_nothing_and_does_not_notify(
    client: TestClient, h_marta: Headers
) -> None:
    sid = _session(client, h_marta)
    for _ in range(2):
        assert _create(client, h_marta, "f1", "Casa").status_code == 200
        assert _file(client, h_marta, sid, "f1").status_code == 200
        r = client.patch("/v1/folders/f1", json={"posicion": 5}, headers=h_marta)
        assert r.status_code == 200
    assert _notices(client, "marta") == 3

    for _ in range(2):
        assert _file(client, h_marta, sid, None).json() == {"session_id": sid, "carpeta_id": None}
        assert client.delete("/v1/folders/f1", headers=h_marta).status_code == 204
    assert _notices(client, "marta") == 5


def test_creating_a_name_that_exists_answers_with_the_folder_there(
    client: TestClient, h_marta: Headers
) -> None:
    sid = _session(client, h_marta)
    _create(client, h_marta, "f1", "Casa")
    _file(client, h_marta, sid, "f1")

    r = _create(client, h_marta, "f2", "Casa", 99)

    assert r.status_code == 200
    assert r.json()["carpeta"] == {
        "carpeta_id": "f1",
        "nombre": "Casa",
        "posicion": 0,
        "sesiones": [sid],
    }
    assert [f["carpeta_id"] for f in _folders(client, h_marta)] == ["f1"]


def test_a_repeated_creation_does_not_undo_a_later_rename(
    client: TestClient, h_marta: Headers
) -> None:
    _create(client, h_marta, "f1", "Casa")
    client.patch("/v1/folders/f1", json={"nombre": "Obra"}, headers=h_marta)

    assert _create(client, h_marta, "f1", "Casa").json()["carpeta"]["nombre"] == "Obra"
    assert [f["nombre"] for f in _folders(client, h_marta)] == ["Obra"]


def test_change_name_or_position_alone(client: TestClient, h_marta: Headers) -> None:
    _create(client, h_marta, "f1", "Casa", 7)

    renamed = client.patch("/v1/folders/f1", json={"nombre": " Obra "}, headers=h_marta)
    moved = client.patch("/v1/folders/f1", json={"posicion": -3}, headers=h_marta)

    assert (renamed.json()["carpeta"]["nombre"], renamed.json()["carpeta"]["posicion"]) == (
        "Obra",
        7,
    )
    assert (moved.json()["carpeta"]["nombre"], moved.json()["carpeta"]["posicion"]) == ("Obra", -3)


def test_two_folders_cannot_share_a_name(client: TestClient, h_marta: Headers) -> None:
    _create(client, h_marta, "f1", "Casa")
    _create(client, h_marta, "f2", "Obra")

    r = client.patch("/v1/folders/f2", json={"nombre": "Casa"}, headers=h_marta)

    assert (r.status_code, r.json()["error"]) == (409, "carpeta_existente")
    assert {f["nombre"] for f in _folders(client, h_marta)} == {"Casa", "Obra"}


def test_a_deleted_folder_does_not_come_back(client: TestClient, h_marta: Headers) -> None:
    sid = _session(client, h_marta)
    _create(client, h_marta, "f1", "Casa")
    _file(client, h_marta, sid, "f1")

    assert client.delete("/v1/folders/f1", headers=h_marta).status_code == 204

    assert _folders(client, h_marta) == []
    listed = client.get("/v1/sessions", headers=h_marta).json()["sesiones"]
    assert sid in {s["session_id"] for s in listed}  # la sesión se queda
    late = [
        client.patch("/v1/folders/f1", json={"nombre": "Otra"}, headers=h_marta),
        _file(client, h_marta, sid, "f1"),
    ]
    assert [(r.status_code, r.json()["error"]) for r in late] == [
        (404, "carpeta_no_encontrada")
    ] * 2
    # Otra carpeta con el mismo nombre empieza vacía.
    _create(client, h_marta, "f3", "Casa")
    assert _folders(client, h_marta)[0]["sesiones"] == []


def test_a_session_is_in_one_folder_at_most(client: TestClient, h_marta: Headers) -> None:
    sid = _session(client, h_marta)
    _create(client, h_marta, "f1", "Casa", 0)
    _create(client, h_marta, "f2", "Obra", 1)

    _file(client, h_marta, sid, "f1")
    _file(client, h_marta, sid, "f2")

    assert [f["sesiones"] for f in _folders(client, h_marta)] == [[], [sid]]


def test_deleting_a_session_takes_it_out(client: TestClient, h_marta: Headers, store) -> None:
    # Sin agente real no corre el servicio de borrado: se prueba la transacción que lo hace.
    sid = _session(client, h_marta)
    _create(client, h_marta, "f1", "Casa")
    _file(client, h_marta, sid, "f1")

    assert asyncio.run(client.app.state.sessions.delete("marta", sid))  # type: ignore[attr-defined]

    assert _folders(client, h_marta)[0]["sesiones"] == []
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM carpeta_sesiones").fetchone() == (0,)


def test_the_inbox_goes_in_no_folder(client: TestClient, h_marta: Headers) -> None:
    inbox = client.get("/v1/sessions", headers=h_marta).json()["sesiones"][0]["session_id"]
    _create(client, h_marta, "f1", "Casa")

    r = _file(client, h_marta, inbox, "f1")

    assert (r.status_code, r.json()["error"]) == (409, "bandeja_sin_carpeta")


def test_folders_of_another_user_do_not_exist(
    client: TestClient, h_marta: Headers, h_luis: Headers
) -> None:
    hers, his = _session(client, h_marta), _session(client, h_luis)
    _create(client, h_marta, "f1", "Casa")
    _file(client, h_marta, hers, "f1")

    assert _folders(client, h_luis) == []
    answers = [
        client.patch("/v1/folders/f1", json={"nombre": "x"}, headers=h_luis),
        _file(client, h_luis, his, "f1"),
        _file(client, h_luis, hers, None),
    ]
    assert [(r.status_code, r.json()["error"]) for r in answers] == [
        (404, "carpeta_no_encontrada"),
        (404, "carpeta_no_encontrada"),
        (404, "sesion_no_encontrada"),
    ]
    assert client.delete("/v1/folders/f1", headers=h_luis).status_code == 204
    # Mismo id y mismo nombre: cada usuario tiene los suyos.
    assert _create(client, h_luis, "f1", "Casa").json()["carpeta"]["sesiones"] == []
    assert _folders(client, h_marta)[0]["sesiones"] == [hers]
    assert _notices(client, "luis") == 1


def test_sessions_of_agents_no_longer_allowed_are_not_named(
    client: TestClient, h_marta: Headers, fake_identity_gate: FakeIdentityGate
) -> None:
    sid, hidden = _session(client, h_marta, "dev"), _session(client, h_marta, "ana")
    _create(client, h_marta, "f1", "Casa")
    _file(client, h_marta, sid, "f1")
    _file(client, h_marta, hidden, "f1")
    only_dev = ResolvedUser(user_id="marta", name="Marta", role=UserRole.GUEST, agents=("dev",))
    fake_identity_gate.register("gateway", "dev-m", only_dev)

    assert _folders(client, h_marta)[0]["sesiones"] == [sid]


@pytest.mark.parametrize(
    "body",
    [
        {"carpeta_id": "f1", "nombre": "   ", "posicion": 0},
        {"carpeta_id": "f1", "nombre": "x" * 201, "posicion": 0},
        {"carpeta_id": "no vale/", "nombre": "Casa", "posicion": 0},
        {"carpeta_id": "f1", "nombre": "Casa", "posicion": 2**31},
        {"carpeta_id": "f1", "nombre": "Casa"},
        {"carpeta_id": "f1", "nombre": "Casa", "posicion": 0, "plegada": True},
    ],
)
def test_invalid_folder_is_422(client: TestClient, h_marta: Headers, body: dict) -> None:
    r = client.post("/v1/folders", json=body, headers=h_marta)
    assert (r.status_code, r.json()["error"]) == (422, "solicitud_invalida")
    assert _folders(client, h_marta) == []


@pytest.mark.parametrize("body", [{}, {"nombre": None}, {"nombre": " "}, {"posicion": "a"}])
def test_invalid_change_is_422(client: TestClient, h_marta: Headers, body: dict) -> None:
    _create(client, h_marta, "f1", "Casa")
    assert client.patch("/v1/folders/f1", json=body, headers=h_marta).status_code == 422


def test_filing_must_say_where(client: TestClient, h_marta: Headers) -> None:
    """Un cuerpo vacío no puede sacar la sesión de su carpeta por descuido."""
    sid = _session(client, h_marta)
    assert client.put(f"/v1/sessions/{sid}/folder", json={}, headers=h_marta).status_code == 422


def test_an_earlier_database_gains_the_folders(tmp_path: Path) -> None:
    path = tmp_path / "gateway.db"
    asyncio.run(SqliteSessions(path).ensure_schema())
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE carpetas")
        db.execute("DROP TABLE carpeta_sesiones")
        db.execute("INSERT INTO sesiones VALUES ('s1','marta','dev','persistente','T','t','t')")

    asyncio.run(SqliteSessions(path).ensure_schema())

    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM carpetas").fetchone() == (0,)
        assert db.execute("SELECT titulo FROM sesiones").fetchall() == [("T",)]
