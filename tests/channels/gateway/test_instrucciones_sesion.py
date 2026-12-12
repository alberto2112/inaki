"""Instrucciones propias de una sesión: ``/v1/sessions/{id}/instructions`` y su fuente."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.servicio import InstruccionesDeSesion
from inaki.channels.gateway.sesiones import TIPO_PERSISTENTE, SqliteSesiones
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from tests.channels.gateway.conftest import vincular
from tests.conftest import FakeIdentityGate

AHORA = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def luis() -> UsuarioResuelto:
    return UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))


@pytest.fixture
def h_marta(store, fake_identity_gate: FakeIdentityGate, marta) -> dict[str, str]:
    return vincular(store, fake_identity_gate, marta, "dev-m", "tok-marta")


@pytest.fixture
def h_luis(store, fake_identity_gate: FakeIdentityGate, luis) -> dict[str, str]:
    return vincular(store, fake_identity_gate, luis, "dev-l", "tok-luis")


def _crear(cliente: TestClient, headers: dict[str, str]) -> str:
    r = cliente.post("/v1/sessions", json={"agent_id": "dev"}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["sesion"]["session_id"]


def _url(sid: str) -> str:
    return f"/v1/sessions/{sid}/instructions"


def test_una_sesion_nueva_no_tiene_instrucciones(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)

    r = cliente.get(_url(sid), headers=h_marta)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "instrucciones": ""}


def test_fijar_las_instrucciones_las_guarda_recortadas(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)

    r = cliente.put(_url(sid), json={"instrucciones": "  Respondé en inglés.\n"}, headers=h_marta)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "instrucciones": "Respondé en inglés."}
    assert cliente.get(_url(sid), headers=h_marta).json()["instrucciones"] == (
        "Respondé en inglés."
    )


def test_fijar_un_texto_vacio_las_borra(cliente: TestClient, h_marta: dict[str, str]) -> None:
    sid = _crear(cliente, h_marta)
    cliente.put(_url(sid), json={"instrucciones": "Sé breve."}, headers=h_marta)

    r = cliente.put(_url(sid), json={"instrucciones": "   "}, headers=h_marta)

    assert r.json() == {"session_id": sid, "instrucciones": ""}
    assert cliente.get(_url(sid), headers=h_marta).json()["instrucciones"] == ""


def test_la_bandeja_tambien_admite_instrucciones(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    lista = cliente.get("/v1/sessions", headers=h_marta).json()["sesiones"]
    bandeja = next(s for s in lista if s["tipo"] == "bandeja")["session_id"]

    r = cliente.put(_url(bandeja), json={"instrucciones": "Resúmelo todo."}, headers=h_marta)

    assert r.status_code == 200
    assert r.json()["instrucciones"] == "Resúmelo todo."


def test_sesion_ajena_o_inexistente_es_404_y_un_cuerpo_invalido_422(
    cliente: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)
    cliente.put(_url(sid), json={"instrucciones": "Secreto de Marta."}, headers=h_marta)

    ajena_get = cliente.get(_url(sid), headers=h_luis)
    ajena_put = cliente.put(_url(sid), json={"instrucciones": "x"}, headers=h_luis)
    falta = cliente.get(_url("nope"), headers=h_marta)
    sin_campo = cliente.put(_url(sid), json={}, headers=h_marta)
    largo = cliente.put(_url(sid), json={"instrucciones": "x" * 4001}, headers=h_marta)

    assert ajena_get.status_code == 404 and ajena_put.status_code == 404
    assert ajena_get.json()["error"] == "sesion_no_encontrada"
    assert falta.status_code == 404
    assert sin_campo.status_code == 422 and largo.status_code == 422
    assert cliente.get(_url(sid), headers=h_marta).json()["instrucciones"] == ("Secreto de Marta.")


def test_las_rutas_exigen_bearer(cliente: TestClient) -> None:
    assert cliente.get(_url("s1")).status_code == 401
    assert cliente.put(_url("s1"), json={"instrucciones": "x"}).status_code == 401


async def test_la_fuente_entrega_las_instrucciones_de_la_sesion(tmp_path: Path) -> None:
    sesiones = SqliteSesiones(tmp_path / "gateway.db")
    s = await sesiones.crear("marta", "dev", TIPO_PERSISTENTE, None, AHORA)
    await sesiones.fijar_instrucciones("marta", s.session_id, "Sé breve.")
    fuente = InstruccionesDeSesion(sesiones)

    assert await fuente.instrucciones(s.session_id) == "Sé breve."
    assert await fuente.instrucciones("efimera-o-inexistente") == ""


async def test_borrar_la_sesion_borra_sus_instrucciones(tmp_path: Path) -> None:
    sesiones = SqliteSesiones(tmp_path / "gateway.db")
    s = await sesiones.crear("marta", "dev", TIPO_PERSISTENTE, None, AHORA)
    await sesiones.fijar_instrucciones("marta", s.session_id, "Sé breve.")

    assert await sesiones.borrar("marta", s.session_id) is True
    # Re-crear con el mismo id no hereda nada de la sesión borrada.
    await sesiones.crear("marta", "dev", TIPO_PERSISTENTE, None, AHORA, session_id=s.session_id)

    assert await InstruccionesDeSesion(sesiones).instrucciones(s.session_id) == ""


async def test_no_se_guardan_instrucciones_de_una_sesion_que_no_existe(tmp_path: Path) -> None:
    sesiones = SqliteSesiones(tmp_path / "gateway.db")
    s = await sesiones.crear("marta", "dev", TIPO_PERSISTENTE, None, AHORA)

    await sesiones.fijar_instrucciones("marta", "borrada", "Sé breve.")
    await sesiones.fijar_instrucciones("luis", s.session_id, "Ajena.")

    assert await sesiones.instrucciones("borrada") == ""
    assert await sesiones.instrucciones(s.session_id) == ""
