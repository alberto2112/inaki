"""Emparejar (``/v1/pair``), autenticar (``Authorization: Bearer``) y ``/v1/me``."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from tests.conftest import FakeIdentityGate


def _pair(client: TestClient, token: str = "tok-reg") -> dict:
    r = client.post("/v1/pair", json={"token_registro": token, "nombre_dispositivo": "Pixel"})
    assert r.status_code == 200, r.text
    return r.json()


def test_pair_ok_returns_token_once_and_saves_only_the_hash(
    client: TestClient,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
    tmp_path: Path,
) -> None:
    fake_identity_gate.register_token("tok-reg", marta)

    body = _pair(client)

    token = body["token_dispositivo"]
    assert len(token) >= 40
    assert body["usuario"] == {"id": "marta", "nombre": "Marta", "rol": "operator"}
    assert [a["id"] for a in body["agentes"]] == ["ana", "dev"]
    assert body["agentes"][0] == {
        "id": "ana",
        "nombre": "Ana",
        "descripcion": "Agente ana",
        "avatar": None,
    }
    # La compuerta recibió el dispositivo como puerta ("gateway", device_id).
    (_, channel, external_id, label, agent_id) = fake_identity_gate.redemptions[0]
    assert (channel, label) == ("gateway", "Pixel")
    assert external_id == body["device_id"]
    # El agente del aviso es el primero (ordenado) que declara el canal.
    assert agent_id == "ana"
    # El token NUNCA queda en claro en la DB.
    rows = sqlite3.connect(tmp_path / "gateway.db").execute("SELECT * FROM dispositivos").fetchall()
    assert len(rows) == 1
    assert token not in repr(rows)
    assert hashlib.sha256(token.encode()).hexdigest() in rows[0]


def test_pair_filters_agents_by_allows(
    client: TestClient, fake_identity_gate: FakeIdentityGate
) -> None:
    dev_only = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
    fake_identity_gate.register_token("t", dev_only)

    body = _pair(client, "t")

    assert [a["id"] for a in body["agentes"]] == ["dev"]
    assert body["usuario"]["rol"] == "guest"


def test_pair_invalid_token_is_401_and_leaves_no_device(
    client: TestClient, store: SqliteDevices, tmp_path: Path
) -> None:
    r = client.post("/v1/pair", json={"token_registro": "no", "nombre_dispositivo": "Pixel"})

    assert r.status_code == 401
    assert r.json()["error"] == "token_invalido"
    assert isinstance(r.json()["detalle"], str)
    rows = sqlite3.connect(tmp_path / "gateway.db").execute("SELECT * FROM dispositivos")
    assert rows.fetchall() == []


def test_pair_exhausted_redemptions_is_429(
    client: TestClient, fake_identity_gate: FakeIdentityGate
) -> None:
    # La compuerta falsa bloquea por puerta; el device_id es aleatorio, así que
    # la simulamos agotada para cualquier puerta.
    async def exhausted(*_: object, **__: object) -> None:
        from inaki.shared.errors import RedemptionsExhaustedError

        raise RedemptionsExhaustedError("Demasiados intentos fallidos")

    fake_identity_gate.redeem = exhausted  # type: ignore[method-assign,assignment]

    r = client.post("/v1/pair", json={"token_registro": "x", "nombre_dispositivo": "P"})

    assert r.status_code == 429
    assert r.json()["error"] == "canjes_agotados"


def test_pair_invalid_body_is_422_with_stable_error(client: TestClient) -> None:
    r = client.post("/v1/pair", json={"token_registro": "x"})

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert "detalle" in r.json()


def test_me_with_valid_token(
    client: TestClient, fake_identity_gate: FakeIdentityGate, marta: ResolvedUser
) -> None:
    fake_identity_gate.register_token("t", marta)
    token = _pair(client, "t")["token_dispositivo"]

    r = client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 200
    assert r.json()["usuario"] == {"id": "marta", "nombre": "Marta", "rol": "operator"}
    assert [a["id"] for a in r.json()["agentes"]] == ["ana", "dev"]


def test_me_updates_last_use(
    client: TestClient,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
    tmp_path: Path,
) -> None:
    fake_identity_gate.register_token("t", marta)
    token = _pair(client, "t")["token_dispositivo"]
    db = sqlite3.connect(tmp_path / "gateway.db")
    before = db.execute("SELECT ultimo_uso FROM dispositivos").fetchone()[0]
    assert before is None

    client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})

    after = (
        sqlite3.connect(tmp_path / "gateway.db")
        .execute("SELECT ultimo_uso FROM dispositivos")
        .fetchone()[0]
    )
    assert after is not None


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer nope"},
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer"},
    ],
)
def test_me_without_token_or_unknown_is_401(client: TestClient, headers: dict[str, str]) -> None:
    r = client.get("/v1/me", headers=headers)

    assert r.status_code == 401
    assert r.json()["error"] == "no_autenticado"
    assert isinstance(r.json()["detalle"], str)


def test_unlinked_device_is_401(
    client: TestClient, fake_identity_gate: FakeIdentityGate, marta: ResolvedUser
) -> None:
    fake_identity_gate.register_token("t", marta)
    body = _pair(client, "t")
    token = body["token_dispositivo"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/v1/me", headers=headers).status_code == 200

    # `inaki users unlink gateway <id>` / `revoke`: la compuerta ya no resuelve la puerta.
    fake_identity_gate._gates.clear()  # noqa: SLF001

    assert client.get("/v1/me", headers=headers).status_code == 401


def test_unlinked_device_is_purged_and_its_token_does_not_revive(
    client: TestClient,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
    store: SqliteDevices,
) -> None:
    fake_identity_gate.register_token("t", marta)
    body = _pair(client, "t")
    headers = {"Authorization": f"Bearer {body['token_dispositivo']}"}
    device_id = body["device_id"]
    gates = dict(fake_identity_gate._gates)  # noqa: SLF001

    # Desvincular o revocar no tiene vuelta atrás: el primer 401 borra la fila.
    fake_identity_gate._gates.clear()  # noqa: SLF001
    assert client.get("/v1/me", headers=headers).status_code == 401
    assert device_id not in asyncio.run(store.list_ids())

    # Re-vincular a mano el mismo device_id no revive el token viejo.
    fake_identity_gate._gates.update(gates)  # noqa: SLF001
    assert client.get("/v1/me", headers=headers).status_code == 401


def test_never_logs_the_token(
    client: TestClient,
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_identity_gate.register_token("tok-secreto-reg", marta)
    token = _pair(client, "tok-secreto-reg")["token_dispositivo"]
    client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})
    client.get("/v1/me", headers={"Authorization": "Bearer otro-secreto"})

    everything = caplog.text
    assert "tok-secreto-reg" not in everything
    assert token not in everything
    assert "otro-secreto" not in everything


def test_admin_does_not_exist(client: TestClient) -> None:
    for path in ("/admin", "/admin/tool/invoke", "/admin/config/ui"):
        r = client.get(path)
        assert r.status_code == 404
        assert r.json()["error"] == "no_encontrado"


def test_unexpected_error_does_not_leak_str_exc(
    make_client: Callable[..., TestClient],
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
) -> None:
    async def broken(*_: object, **__: object) -> None:
        raise RuntimeError("secreto-interno-xyz")

    fake_identity_gate.resolver = broken  # type: ignore[method-assign,assignment]
    client = make_client()
    # Un dispositivo existente para llegar al resolver.
    import asyncio

    async def _seed() -> None:
        from inaki.channels.gateway.auth import hash_token

        await client.app.state.store.create("d1", "P", hash_token("tk"))  # type: ignore[attr-defined]

    asyncio.run(_seed())
    client_without_raise = TestClient(client.app, raise_server_exceptions=False)

    r = client_without_raise.get("/v1/me", headers={"Authorization": "Bearer tk"})

    assert r.status_code == 500
    assert r.json()["error"] == "error_interno"
    assert "secreto-interno-xyz" not in r.text


# ---------------------------------------------------------------------------
# B1 del verificador de T10: canjes fallidos acotados en el canal
# ---------------------------------------------------------------------------
# La identidad acota los canjes fallidos POR PUERTA, pero /v1/pair genera un
# device_id nuevo por intento: para la identidad cada intento es una puerta nueva
# y su contador nunca sube. El canal acota los fallos por IP y en total.


def test_failed_redemptions_per_ip_are_blocked(
    make_client: Callable[..., TestClient], fake_identity_gate: FakeIdentityGate
) -> None:
    client = make_client(pair_failures_per_ip=3, pair_failures_global=100)
    header = {"CF-Connecting-IP": "203.0.113.7"}
    body = {"token_registro": "no-existe", "nombre_dispositivo": "Pixel"}

    codes = [client.post("/v1/pair", json=body, headers=header).status_code for _ in range(4)]

    assert codes == [401, 401, 401, 429]
    assert len(fake_identity_gate.redemptions) == 3  # el 4º ni llega a la identidad
    other_ip = client.post("/v1/pair", json=body, headers={"CF-Connecting-IP": "203.0.113.8"})
    assert other_ip.status_code == 401


def test_total_failed_redemptions_stop_whoever_rotates_ip(
    make_client: Callable[..., TestClient], fake_identity_gate: FakeIdentityGate
) -> None:
    client = make_client(pair_failures_per_ip=100, pair_failures_global=2)
    body = {"token_registro": "no-existe", "nombre_dispositivo": "Pixel"}

    codes = [
        client.post(
            "/v1/pair", json=body, headers={"CF-Connecting-IP": f"198.51.100.{i}"}
        ).status_code
        for i in range(3)
    ]

    assert codes == [401, 401, 429]
    assert client.post("/v1/pair", json=body).json()["error"] == "canjes_agotados"


def test_successful_redemption_does_not_count_as_failure(
    make_client: Callable[..., TestClient],
    fake_identity_gate: FakeIdentityGate,
    marta: ResolvedUser,
) -> None:
    client = make_client(pair_failures_per_ip=1, pair_failures_global=1)
    fake_identity_gate.register_token("t1", marta)
    fake_identity_gate.register_token("t2", marta)

    for token in ("t1", "t2"):
        r = client.post("/v1/pair", json={"token_registro": token, "nombre_dispositivo": "P"})
        assert r.status_code == 200


def test_store_failure_responds_500_without_leaving_device(store, tmp_path) -> None:
    import sqlite3

    from inaki.channels.gateway.app import create_app
    from tests.channels.gateway.conftest import fake_agent

    class _ExplodingGate(FakeIdentityGate):
        async def redeem(self, *args, **kwargs):
            raise RuntimeError("detalle-interno-que-no-sale")

    app = create_app(
        store=store,
        identity_gate=_ExplodingGate(),
        agents={"dev": fake_agent("dev")},
        rate_limit_per_minute=1000,
    )
    client = TestClient(app, raise_server_exceptions=False)
    r = client.post("/v1/pair", json={"token_registro": "t", "nombre_dispositivo": "P"})

    assert r.status_code == 500
    assert "detalle-interno" not in r.text
    with sqlite3.connect(tmp_path / "gateway.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM dispositivos").fetchone()[0] == 0
