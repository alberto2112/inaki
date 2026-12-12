"""``/v1/sessions*``: aislamiento por usuario, Bandeja, renombrar, historial paginado y leídos."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.hub import HubEventos
from inaki.channels.gateway.servicio import ServicioSesiones
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.message import Message, Role
from tests.channels.gateway.conftest import vincular
from tests.conftest import FakeIdentityGate


@pytest.fixture
def luis() -> UsuarioResuelto:
    return UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))


@pytest.fixture
def h_marta(store, fake_identity_gate: FakeIdentityGate, marta) -> dict[str, str]:
    return vincular(store, fake_identity_gate, marta, "dev-m", "tok-marta")


@pytest.fixture
def h_luis(store, fake_identity_gate: FakeIdentityGate, luis) -> dict[str, str]:
    return vincular(store, fake_identity_gate, luis, "dev-l", "tok-luis")


def _crear(cliente: TestClient, headers: dict[str, str], agent_id: str = "dev") -> dict:
    r = cliente.post("/v1/sessions", json={"agent_id": agent_id}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["sesion"]


def _eventos(cliente: TestClient, usuario: str, desde: int = 0) -> list:
    sesiones = cliente.app.state.sesiones  # type: ignore[attr-defined]
    return asyncio.run(sesiones.eventos_desde(usuario, desde))


def test_las_rutas_exigen_bearer(cliente: TestClient) -> None:
    assert cliente.get("/v1/sessions").status_code == 401
    assert cliente.post("/v1/sessions", json={"agent_id": "dev"}).status_code == 401
    assert cliente.get("/v1/events").status_code == 401


def test_crear_una_sesion_persistente_de_un_agente_permitido(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    sesion = _crear(cliente, h_marta, "ana")

    assert sesion["agent_id"] == "ana"
    assert sesion["tipo"] == "persistente"
    assert sesion["no_leidos"] == 0
    assert len(sesion["session_id"]) >= 24
    assert [e.tipo for e in _eventos(cliente, "marta")] == ["session.created"]


def test_los_ids_de_sesion_se_ordenan_por_tiempo_y_no_se_repiten(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    ids = []
    for _ in range(5):
        ids.append(_crear(cliente, h_marta)["session_id"])

    assert len(set(ids)) == 5
    assert ids == sorted(ids)


def test_crear_con_un_agente_no_permitido_o_inexistente_es_404(
    cliente: TestClient, h_luis: dict[str, str]
) -> None:
    for agente in ("ana", "no-existe"):
        r = cliente.post("/v1/sessions", json={"agent_id": agente}, headers=h_luis)
        assert r.status_code == 404
        assert r.json()["error"] == "agente_no_disponible"
    assert _eventos(cliente, "luis") == []


def test_listar_crea_la_bandeja_una_sola_vez_por_agente_permitido(
    cliente: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    primera = cliente.get("/v1/sessions", headers=h_marta).json()["sesiones"]
    segunda = cliente.get("/v1/sessions", headers=h_marta).json()["sesiones"]

    assert sorted((s["agent_id"], s["tipo"]) for s in primera) == [
        ("ana", "bandeja"),
        ("dev", "bandeja"),
    ]
    assert {s["session_id"] for s in primera} == {s["session_id"] for s in segunda}
    # Luis solo tiene permitido ``dev``.
    suyas = cliente.get("/v1/sessions", headers=h_luis).json()["sesiones"]
    assert [(s["agent_id"], s["tipo"]) for s in suyas] == [("dev", "bandeja")]
    assert all(s["trabajando"] is False for s in primera)  # sin turnos corriendo


def test_la_lista_trae_persistentes_y_bandejas_con_su_forma(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    creada = _crear(cliente, h_marta)

    lista = cliente.get("/v1/sessions", headers=h_marta).json()["sesiones"]

    por_id = {s["session_id"]: s for s in lista}
    assert set(por_id[creada["session_id"]]) >= {
        "session_id",
        "agent_id",
        "tipo",
        "titulo",
        "creada",
        "actualizada",
        "no_leidos",
    }
    assert len(lista) == 3  # la persistente + 2 Bandejas


def test_un_usuario_no_ve_ni_toca_las_sesiones_de_otro(
    cliente: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    ajena = _crear(cliente, h_marta)["session_id"]

    assert ajena not in {
        s["session_id"] for s in cliente.get("/v1/sessions", headers=h_luis).json()["sesiones"]
    }
    respuestas = [
        cliente.patch(f"/v1/sessions/{ajena}", json={"titulo": "x"}, headers=h_luis),
        cliente.get(f"/v1/sessions/{ajena}/messages", headers=h_luis),
        cliente.post(f"/v1/sessions/{ajena}/read", json={"seq": 1}, headers=h_luis),
        cliente.patch("/v1/sessions/no-existe", json={"titulo": "x"}, headers=h_luis),
    ]
    assert [r.status_code for r in respuestas] == [404, 404, 404, 404]
    assert {r.json()["error"] for r in respuestas} == {"sesion_no_encontrada"}


def test_renombrar_actualiza_y_emite_session_updated(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]

    r = cliente.patch(f"/v1/sessions/{sid}", json={"titulo": "  Vacaciones  "}, headers=h_marta)

    assert r.status_code == 200
    assert r.json()["sesion"]["titulo"] == "Vacaciones"
    ultimo = _eventos(cliente, "marta")[-1]
    assert ultimo.tipo == "session.updated"
    assert ultimo.payload["session"]["titulo"] == "Vacaciones"


def test_renombrar_con_titulo_vacio_es_422(cliente: TestClient, h_marta: dict[str, str]) -> None:
    sid = _crear(cliente, h_marta)["session_id"]

    r = cliente.patch(f"/v1/sessions/{sid}", json={"titulo": "   "}, headers=h_marta)

    assert r.status_code == 422


def test_la_bandeja_no_se_renombra(cliente: TestClient, h_marta: dict[str, str]) -> None:
    bandeja = next(
        s
        for s in cliente.get("/v1/sessions", headers=h_marta).json()["sesiones"]
        if s["tipo"] == "bandeja"
    )

    r = cliente.patch(
        f"/v1/sessions/{bandeja['session_id']}", json={"titulo": "x"}, headers=h_marta
    )

    assert r.status_code == 409
    assert r.json()["error"] == "bandeja_no_renombrable"


async def test_el_servicio_da_la_misma_bandeja_y_avisa_solo_al_crearla(
    store, historial: SQLiteHistoryStore, tmp_path
) -> None:
    from inaki.channels.gateway.sesiones import SqliteSesiones

    sesiones = SqliteSesiones(tmp_path / "gateway.db")
    hub = HubEventos(sesiones, retencion_horas=72)
    servicio = ServicioSesiones(sesiones, hub)

    a = await servicio.bandeja("marta", "dev")
    b = await servicio.bandeja("marta", "dev")

    assert a.session_id == b.session_id and a.tipo == "bandeja"
    assert [e.tipo for e in await sesiones.eventos_desde("marta", 0)] == ["session.created"]


async def _poblar(h: SQLiteHistoryStore, agent_id: str, sid: str, n: int) -> None:
    for i in range(n):
        await h.append(agent_id, Message(role=Role.USER, content=f"m{i}"), "gateway", sid)


def test_historial_paginado_de_la_sesion(
    cliente: TestClient, h_marta: dict[str, str], historial: SQLiteHistoryStore
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]
    asyncio.run(_poblar(historial, "dev", sid, 5))

    r = cliente.get(f"/v1/sessions/{sid}/messages?limit=2", headers=h_marta).json()
    assert [m["content"] for m in r["mensajes"]] == ["m4", "m3"]
    assert set(r["mensajes"][0]) >= {"id", "role", "content", "timestamp"}
    assert r["mensajes"][0]["role"] == "user"
    assert r["siguiente"] == r["mensajes"][-1]["id"]

    r2 = cliente.get(
        f"/v1/sessions/{sid}/messages?limit=2&before={r['siguiente']}", headers=h_marta
    ).json()
    assert [m["content"] for m in r2["mensajes"]] == ["m2", "m1"]
    r3 = cliente.get(
        f"/v1/sessions/{sid}/messages?limit=2&before={r2['siguiente']}", headers=h_marta
    ).json()
    assert [m["content"] for m in r3["mensajes"]] == ["m0"]
    assert r3["siguiente"] is None


def test_el_limite_se_acota_a_100_y_el_default_es_50(
    cliente: TestClient, h_marta: dict[str, str], historial: SQLiteHistoryStore
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]
    asyncio.run(_poblar(historial, "dev", sid, 120))

    por_defecto = cliente.get(f"/v1/sessions/{sid}/messages", headers=h_marta).json()
    enorme = cliente.get(f"/v1/sessions/{sid}/messages?limit=5000", headers=h_marta).json()

    assert len(por_defecto["mensajes"]) == 50
    assert len(enorme["mensajes"]) == 100
    assert cliente.get(f"/v1/sessions/{sid}/messages?limit=0", headers=h_marta).status_code == 422


def test_el_historial_incluye_el_rastro_protocolar_y_no_mezcla_sesiones(
    cliente: TestClient, h_marta: dict[str, str], historial: SQLiteHistoryStore
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]
    otra = _crear(cliente, h_marta)["session_id"]

    async def _cargar() -> None:
        await historial.append(
            "dev",
            Message(
                role=Role.ASSISTANT,
                content="",
                tool_calls=[{"id": "c1", "function": {"name": "x", "arguments": "{}"}}],
            ),
            "gateway",
            sid,
        )
        await historial.append(
            "dev", Message(role=Role.TOOL, content="ok", tool_call_id="c1"), "gateway", sid
        )
        await historial.append("dev", Message(role=Role.USER, content="otra"), "gateway", otra)

    asyncio.run(_cargar())

    mensajes = cliente.get(f"/v1/sessions/{sid}/messages", headers=h_marta).json()["mensajes"]

    assert [m["role"] for m in mensajes] == ["tool", "assistant"]
    assert mensajes[0]["tool_call_id"] == "c1"
    assert mensajes[1]["tool_calls"][0]["id"] == "c1"
    assert "tool_calls" not in mensajes[0]


def test_la_bandeja_y_la_persistente_leen_su_propio_historial(
    cliente: TestClient, h_marta: dict[str, str], historial: SQLiteHistoryStore
) -> None:
    bandeja = next(
        s
        for s in cliente.get("/v1/sessions", headers=h_marta).json()["sesiones"]
        if s["tipo"] == "bandeja" and s["agent_id"] == "ana"
    )
    asyncio.run(_poblar(historial, "ana", bandeja["session_id"], 1))

    r = cliente.get(f"/v1/sessions/{bandeja['session_id']}/messages", headers=h_marta).json()

    assert [m["content"] for m in r["mensajes"]] == ["m0"]


def _publicar_mensajes(cliente: TestClient, usuario: str, sid: str, n: int) -> list[int]:
    hub: HubEventos = cliente.app.state.hub  # type: ignore[attr-defined]

    async def _todos() -> list[int]:
        return [
            int(
                await hub.publicar(  # type: ignore[arg-type]
                    usuario, "message.created", {"session_id": sid, "message": {"n": i}}, True
                )
            )
            for i in range(n)
        ]

    return asyncio.run(_todos())


def test_no_leidos_cuenta_los_message_created_posteriores_al_cursor(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]
    otra = _crear(cliente, h_marta)["session_id"]
    seqs = _publicar_mensajes(cliente, "marta", sid, 3)
    _publicar_mensajes(cliente, "marta", otra, 1)

    def no_leidos() -> dict[str, int]:
        lista = cliente.get("/v1/sessions", headers=h_marta).json()["sesiones"]
        return {s["session_id"]: s["no_leidos"] for s in lista}

    assert no_leidos()[sid] == 3 and no_leidos()[otra] == 1

    r = cliente.post(f"/v1/sessions/{sid}/read", json={"seq": seqs[1]}, headers=h_marta)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "no_leidos": 1}
    assert no_leidos()[sid] == 1 and no_leidos()[otra] == 1
    ultimo = _eventos(cliente, "marta")[-1]
    assert ultimo.tipo == "unread.changed"
    assert ultimo.payload == {"session_id": sid, "no_leidos": 1}


def test_el_cursor_de_leido_nunca_retrocede(cliente: TestClient, h_marta: dict[str, str]) -> None:
    sid = _crear(cliente, h_marta)["session_id"]
    seqs = _publicar_mensajes(cliente, "marta", sid, 3)
    cliente.post(f"/v1/sessions/{sid}/read", json={"seq": seqs[2]}, headers=h_marta)

    r = cliente.post(f"/v1/sessions/{sid}/read", json={"seq": seqs[0]}, headers=h_marta)

    assert r.status_code == 200
    assert r.json()["no_leidos"] == 0


def test_los_no_leidos_son_por_usuario(
    cliente: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]
    _publicar_mensajes(cliente, "luis", sid, 2)  # eventos de OTRO usuario con ese session_id

    lista = cliente.get("/v1/sessions", headers=h_marta).json()["sesiones"]

    assert next(s for s in lista if s["session_id"] == sid)["no_leidos"] == 0


def test_get_events_responde_con_los_headers_de_sse(
    hacer_cliente: Callable[..., TestClient], h_marta: dict[str, str]
) -> None:
    cliente = hacer_cliente()
    asyncio.run(cliente.app.state.hub.cerrar())  # type: ignore[attr-defined]  # el flujo termina enseguida: no cuelga el test

    with cliente.stream("GET", "/v1/events", headers=h_marta) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["cache-control"] == "no-cache"
        assert r.headers["x-accel-buffering"] == "no"


@pytest.mark.parametrize("cabecera", ["abc", "-3", ""])
def test_last_event_id_invalido_en_la_ruta_pide_resync(
    cliente: TestClient, h_marta: dict[str, str], cabecera: str
) -> None:
    hub = cliente.app.state.hub  # type: ignore[attr-defined]

    llamadas: list[dict] = []
    original = hub.abrir_flujo

    def espia(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        llamadas.append(dict(kwargs))
        return original(*args, **kwargs)

    hub.abrir_flujo = espia
    asyncio.run(hub.cerrar())
    with cliente.stream("GET", "/v1/events", headers={**h_marta, "Last-Event-ID": cabecera}):
        pass
    assert llamadas[-1].get("resync") is True


def test_last_event_id_ausente_o_valido_no_pide_resync(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    hub = cliente.app.state.hub  # type: ignore[attr-defined]
    llamadas: list[dict] = []
    original = hub.abrir_flujo

    def espia(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        llamadas.append(dict(kwargs))
        return original(*args, **kwargs)

    hub.abrir_flujo = espia
    asyncio.run(hub.cerrar())
    with cliente.stream("GET", "/v1/events", headers=h_marta):
        pass
    with cliente.stream("GET", "/v1/events", headers={**h_marta, "Last-Event-ID": "7"}):
        pass
    assert [c.get("resync", False) for c in llamadas] == [False, False]


# --- marcar como no leída -----------------------------------------------------------


def _no_leidos_de(cliente: TestClient, headers: dict[str, str], sid: str) -> int:
    lista = cliente.get("/v1/sessions", headers=headers).json()["sesiones"]
    return next(s for s in lista if s["session_id"] == sid)["no_leidos"]


def test_marcar_no_leida_una_sesion_al_dia_cuenta_uno_y_avisa(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]

    r = cliente.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "no_leidos": 1}
    ultimo = _eventos(cliente, "marta")[-1]
    assert ultimo.tipo == "unread.changed"
    assert ultimo.payload == {"session_id": sid, "no_leidos": 1}
    assert _no_leidos_de(cliente, h_marta, sid) == 1


def test_marcar_no_leida_es_idempotente_y_no_tapa_los_reales(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]
    _publicar_mensajes(cliente, "marta", sid, 3)

    cliente.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)
    r = cliente.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)

    assert r.json()["no_leidos"] == 3


def test_marcar_leida_limpia_la_marca_y_lleva_el_cursor_al_final(
    cliente: TestClient, h_marta: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]
    otra = _crear(cliente, h_marta)["session_id"]
    _publicar_mensajes(cliente, "marta", sid, 2)
    _publicar_mensajes(cliente, "marta", otra, 1)
    cliente.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)

    r = cliente.put(f"/v1/sessions/{sid}/unread", json={"no_leida": False}, headers=h_marta)
    r2 = cliente.put(f"/v1/sessions/{sid}/unread", json={"no_leida": False}, headers=h_marta)

    assert r.json() == {"session_id": sid, "no_leidos": 0}
    assert r2.json()["no_leidos"] == 0
    assert _no_leidos_de(cliente, h_marta, otra) == 1
    _publicar_mensajes(cliente, "marta", sid, 1)
    assert _no_leidos_de(cliente, h_marta, sid) == 1


def test_leer_con_el_cursor_quita_la_marca(cliente: TestClient, h_marta: dict[str, str]) -> None:
    sid = _crear(cliente, h_marta)["session_id"]
    seqs = _publicar_mensajes(cliente, "marta", sid, 1)
    cliente.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_marta)

    r = cliente.post(f"/v1/sessions/{sid}/read", json={"seq": seqs[0]}, headers=h_marta)

    assert r.json()["no_leidos"] == 0


def test_la_marca_es_por_usuario_y_404_para_sesion_ajena(
    cliente: TestClient, h_marta: dict[str, str], h_luis: dict[str, str]
) -> None:
    sid = _crear(cliente, h_marta)["session_id"]

    r = cliente.put(f"/v1/sessions/{sid}/unread", json={"no_leida": True}, headers=h_luis)
    falta = cliente.put("/v1/sessions/nope/unread", json={"no_leida": True}, headers=h_marta)
    malo = cliente.put(f"/v1/sessions/{sid}/unread", json={}, headers=h_marta)

    assert r.status_code == 404 and falta.status_code == 404
    assert malo.status_code == 422
    assert _no_leidos_de(cliente, h_marta, sid) == 0
