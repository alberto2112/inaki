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

from inaki.channels.gateway.store import SqliteDispositivos
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from tests.conftest import FakeIdentityGate


def _emparejar(cliente: TestClient, token: str = "tok-reg") -> dict:
    r = cliente.post("/v1/pair", json={"token_registro": token, "nombre_dispositivo": "Pixel"})
    assert r.status_code == 200, r.text
    return r.json()


def test_pair_ok_devuelve_token_una_vez_y_guarda_solo_el_hash(
    cliente: TestClient,
    fake_identity_gate: FakeIdentityGate,
    marta: UsuarioResuelto,
    tmp_path: Path,
) -> None:
    fake_identity_gate.registrar_token("tok-reg", marta)

    cuerpo = _emparejar(cliente)

    token = cuerpo["token_dispositivo"]
    assert len(token) >= 40
    assert cuerpo["usuario"] == {"id": "marta", "nombre": "Marta", "rol": "operador"}
    assert [a["id"] for a in cuerpo["agentes"]] == ["ana", "dev"]
    assert cuerpo["agentes"][0] == {"id": "ana", "nombre": "Ana", "descripcion": "Agente ana"}
    # La compuerta recibió el dispositivo como puerta ("gateway", device_id).
    (_, canal, id_externo, etiqueta, agent_id) = fake_identity_gate.canjes[0]
    assert (canal, etiqueta) == ("gateway", "Pixel")
    assert id_externo == cuerpo["device_id"]
    # El agente del aviso es el primero (ordenado) que declara el canal.
    assert agent_id == "ana"
    # El token NUNCA queda en claro en la DB.
    filas = (
        sqlite3.connect(tmp_path / "gateway.db").execute("SELECT * FROM dispositivos").fetchall()
    )
    assert len(filas) == 1
    assert token not in repr(filas)
    assert hashlib.sha256(token.encode()).hexdigest() in filas[0]


def test_pair_filtra_agentes_por_permite(
    cliente: TestClient, fake_identity_gate: FakeIdentityGate
) -> None:
    solo_dev = UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))
    fake_identity_gate.registrar_token("t", solo_dev)

    cuerpo = _emparejar(cliente, "t")

    assert [a["id"] for a in cuerpo["agentes"]] == ["dev"]
    assert cuerpo["usuario"]["rol"] == "invitado"


def test_pair_token_invalido_es_401_y_no_deja_dispositivo(
    cliente: TestClient, store: SqliteDispositivos, tmp_path: Path
) -> None:
    r = cliente.post("/v1/pair", json={"token_registro": "no", "nombre_dispositivo": "Pixel"})

    assert r.status_code == 401
    assert r.json()["error"] == "token_invalido"
    assert isinstance(r.json()["detalle"], str)
    filas = sqlite3.connect(tmp_path / "gateway.db").execute("SELECT * FROM dispositivos")
    assert filas.fetchall() == []


def test_pair_canjes_agotados_es_429(
    cliente: TestClient, fake_identity_gate: FakeIdentityGate
) -> None:
    # La compuerta falsa bloquea por puerta; el device_id es aleatorio, así que
    # la simulamos agotada para cualquier puerta.
    async def agotada(*_: object, **__: object) -> None:
        from inaki.shared.errors import CanjesAgotadosError

        raise CanjesAgotadosError("Demasiados intentos fallidos")

    fake_identity_gate.canjear = agotada  # type: ignore[method-assign,assignment]

    r = cliente.post("/v1/pair", json={"token_registro": "x", "nombre_dispositivo": "P"})

    assert r.status_code == 429
    assert r.json()["error"] == "canjes_agotados"


def test_pair_cuerpo_invalido_es_422_con_error_estable(cliente: TestClient) -> None:
    r = cliente.post("/v1/pair", json={"token_registro": "x"})

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert "detalle" in r.json()


def test_me_con_token_valido(
    cliente: TestClient, fake_identity_gate: FakeIdentityGate, marta: UsuarioResuelto
) -> None:
    fake_identity_gate.registrar_token("t", marta)
    token = _emparejar(cliente, "t")["token_dispositivo"]

    r = cliente.get("/v1/me", headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 200
    assert r.json()["usuario"] == {"id": "marta", "nombre": "Marta", "rol": "operador"}
    assert [a["id"] for a in r.json()["agentes"]] == ["ana", "dev"]


def test_me_actualiza_ultimo_uso(
    cliente: TestClient,
    fake_identity_gate: FakeIdentityGate,
    marta: UsuarioResuelto,
    tmp_path: Path,
) -> None:
    fake_identity_gate.registrar_token("t", marta)
    token = _emparejar(cliente, "t")["token_dispositivo"]
    db = sqlite3.connect(tmp_path / "gateway.db")
    antes = db.execute("SELECT ultimo_uso FROM dispositivos").fetchone()[0]
    assert antes is None

    cliente.get("/v1/me", headers={"Authorization": f"Bearer {token}"})

    despues = (
        sqlite3.connect(tmp_path / "gateway.db")
        .execute("SELECT ultimo_uso FROM dispositivos")
        .fetchone()[0]
    )
    assert despues is not None


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer nope"},
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer"},
    ],
)
def test_me_sin_token_o_desconocido_es_401(cliente: TestClient, headers: dict[str, str]) -> None:
    r = cliente.get("/v1/me", headers=headers)

    assert r.status_code == 401
    assert r.json()["error"] == "no_autenticado"
    assert isinstance(r.json()["detalle"], str)


def test_dispositivo_desvinculado_es_401(
    cliente: TestClient, fake_identity_gate: FakeIdentityGate, marta: UsuarioResuelto
) -> None:
    fake_identity_gate.registrar_token("t", marta)
    cuerpo = _emparejar(cliente, "t")
    token = cuerpo["token_dispositivo"]
    headers = {"Authorization": f"Bearer {token}"}
    assert cliente.get("/v1/me", headers=headers).status_code == 200

    # `inaki users unlink gateway <id>` / `revoke`: la compuerta ya no resuelve la puerta.
    fake_identity_gate._puertas.clear()  # noqa: SLF001

    assert cliente.get("/v1/me", headers=headers).status_code == 401


def test_dispositivo_desvinculado_se_purga_y_su_token_no_revive(
    cliente: TestClient,
    fake_identity_gate: FakeIdentityGate,
    marta: UsuarioResuelto,
    store: SqliteDispositivos,
) -> None:
    fake_identity_gate.registrar_token("t", marta)
    cuerpo = _emparejar(cliente, "t")
    headers = {"Authorization": f"Bearer {cuerpo['token_dispositivo']}"}
    device_id = cuerpo["device_id"]
    puertas = dict(fake_identity_gate._puertas)  # noqa: SLF001

    # Desvincular o revocar no tiene vuelta atrás: el primer 401 borra la fila.
    fake_identity_gate._puertas.clear()  # noqa: SLF001
    assert cliente.get("/v1/me", headers=headers).status_code == 401
    assert device_id not in asyncio.run(store.listar_ids())

    # Re-vincular a mano el mismo device_id no revive el token viejo.
    fake_identity_gate._puertas.update(puertas)  # noqa: SLF001
    assert cliente.get("/v1/me", headers=headers).status_code == 401


def test_nunca_loguea_el_token(
    cliente: TestClient,
    fake_identity_gate: FakeIdentityGate,
    marta: UsuarioResuelto,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake_identity_gate.registrar_token("tok-secreto-reg", marta)
    token = _emparejar(cliente, "tok-secreto-reg")["token_dispositivo"]
    cliente.get("/v1/me", headers={"Authorization": f"Bearer {token}"})
    cliente.get("/v1/me", headers={"Authorization": "Bearer otro-secreto"})

    todo = caplog.text
    assert "tok-secreto-reg" not in todo
    assert token not in todo
    assert "otro-secreto" not in todo


def test_admin_no_existe(cliente: TestClient) -> None:
    for ruta in ("/admin", "/admin/tool/invoke", "/admin/config/ui"):
        r = cliente.get(ruta)
        assert r.status_code == 404
        assert r.json()["error"] == "no_encontrado"


def test_error_inesperado_no_filtra_str_exc(
    hacer_cliente: Callable[..., TestClient],
    fake_identity_gate: FakeIdentityGate,
    marta: UsuarioResuelto,
) -> None:
    async def roto(*_: object, **__: object) -> None:
        raise RuntimeError("secreto-interno-xyz")

    fake_identity_gate.resolver = roto  # type: ignore[method-assign,assignment]
    cliente = hacer_cliente()
    # Un dispositivo existente para llegar al resolver.
    import asyncio

    async def _sembrar() -> None:
        from inaki.channels.gateway.auth import hash_token

        await cliente.app.state.store.crear("d1", "P", hash_token("tk"))  # type: ignore[attr-defined]

    asyncio.run(_sembrar())
    cliente_sin_raise = TestClient(cliente.app, raise_server_exceptions=False)

    r = cliente_sin_raise.get("/v1/me", headers={"Authorization": "Bearer tk"})

    assert r.status_code == 500
    assert r.json()["error"] == "error_interno"
    assert "secreto-interno-xyz" not in r.text


# ---------------------------------------------------------------------------
# B1 del verificador de T10: canjes fallidos acotados en el canal
# ---------------------------------------------------------------------------
# La identidad acota los canjes fallidos POR PUERTA, pero /v1/pair genera un
# device_id nuevo por intento: para la identidad cada intento es una puerta nueva
# y su contador nunca sube. El canal acota los fallos por IP y en total.


def test_canjes_fallidos_por_ip_se_bloquean(
    hacer_cliente: Callable[..., TestClient], fake_identity_gate: FakeIdentityGate
) -> None:
    cliente = hacer_cliente(pair_fallidos_por_ip=3, pair_fallidos_global=100)
    cabecera = {"CF-Connecting-IP": "203.0.113.7"}
    cuerpo = {"token_registro": "no-existe", "nombre_dispositivo": "Pixel"}

    codigos = [
        cliente.post("/v1/pair", json=cuerpo, headers=cabecera).status_code for _ in range(4)
    ]

    assert codigos == [401, 401, 401, 429]
    assert len(fake_identity_gate.canjes) == 3  # el 4º ni llega a la identidad
    otra_ip = cliente.post("/v1/pair", json=cuerpo, headers={"CF-Connecting-IP": "203.0.113.8"})
    assert otra_ip.status_code == 401


def test_canjes_fallidos_en_total_frenan_a_quien_rota_de_ip(
    hacer_cliente: Callable[..., TestClient], fake_identity_gate: FakeIdentityGate
) -> None:
    cliente = hacer_cliente(pair_fallidos_por_ip=100, pair_fallidos_global=2)
    cuerpo = {"token_registro": "no-existe", "nombre_dispositivo": "Pixel"}

    codigos = [
        cliente.post(
            "/v1/pair", json=cuerpo, headers={"CF-Connecting-IP": f"198.51.100.{i}"}
        ).status_code
        for i in range(3)
    ]

    assert codigos == [401, 401, 429]
    assert cliente.post("/v1/pair", json=cuerpo).json()["error"] == "canjes_agotados"


def test_un_canje_exitoso_no_cuenta_como_fallo(
    hacer_cliente: Callable[..., TestClient],
    fake_identity_gate: FakeIdentityGate,
    marta: UsuarioResuelto,
) -> None:
    cliente = hacer_cliente(pair_fallidos_por_ip=1, pair_fallidos_global=1)
    fake_identity_gate.registrar_token("t1", marta)
    fake_identity_gate.registrar_token("t2", marta)

    for token in ("t1", "t2"):
        r = cliente.post("/v1/pair", json={"token_registro": token, "nombre_dispositivo": "P"})
        assert r.status_code == 200


def test_un_fallo_del_almacen_responde_500_sin_dejar_dispositivo(store, tmp_path) -> None:
    import sqlite3

    from inaki.channels.gateway.app import create_app
    from tests.channels.gateway.conftest import agente_falso

    class _GateQueRevienta(FakeIdentityGate):
        async def canjear(self, *args, **kwargs):
            raise RuntimeError("detalle-interno-que-no-sale")

    app = create_app(
        store=store,
        identity_gate=_GateQueRevienta(),
        agentes={"dev": agente_falso("dev")},
        rate_limit_per_minute=1000,
    )
    cliente = TestClient(app, raise_server_exceptions=False)
    r = cliente.post("/v1/pair", json={"token_registro": "t", "nombre_dispositivo": "P"})

    assert r.status_code == 500
    assert "detalle-interno" not in r.text
    with sqlite3.connect(tmp_path / "gateway.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM dispositivos").fetchone()[0] == 0
