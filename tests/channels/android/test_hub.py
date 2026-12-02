"""Hub SSE: durables con ``id`` y retención, transitorios sin ``id``, ``Last-Event-ID``,
``resync``, heartbeat que corta si el vínculo desapareció y cierre ordenado."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.channels.android.hub import HubEventos
from inaki.channels.android.sesiones import SqliteSesiones

T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


class Reloj:
    def __init__(self) -> None:
        self.ahora = T0

    def __call__(self) -> datetime:
        return self.ahora


@pytest.fixture
def reloj() -> Reloj:
    return Reloj()


@pytest.fixture
def sesiones(tmp_path: Path) -> SqliteSesiones:
    return SqliteSesiones(tmp_path / "android.db")


@pytest.fixture
def hub(sesiones: SqliteSesiones, reloj: Reloj) -> HubEventos:
    return HubEventos(sesiones, retencion_horas=72, reloj=reloj)


async def _vigente() -> bool:
    return True


def _parsear(chunk: str) -> dict[str, str]:
    campos: dict[str, str] = {}
    for linea in chunk.strip("\n").split("\n"):
        clave, _, valor = linea.partition(": ")
        campos[clave] = valor
    return campos


async def _tomar(flujo: AsyncIterator[str], n: int) -> list[str]:
    return [await asyncio.wait_for(anext(flujo), timeout=2) for _ in range(n)]


async def test_un_durable_lleva_id_y_uno_transitorio_no(hub: HubEventos) -> None:
    flujo = hub.abrir_flujo("marta", None, _vigente, 5)

    seq = await hub.publicar("marta", "session.created", {"session": {"session_id": "s1"}}, True)
    await hub.publicar("marta", "turn.started", {"session_id": "s1"}, False)

    durable, transitorio = (_parsear(c) for c in await _tomar(flujo, 2))
    assert durable["event"] == "session.created"
    assert durable["id"] == str(seq)
    assert json.loads(durable["data"]) == {"session": {"session_id": "s1"}}
    assert transitorio["event"] == "turn.started"
    assert "id" not in transitorio
    await flujo.aclose()


async def test_el_fan_out_llega_a_todos_los_dispositivos_del_usuario_y_a_nadie_mas(
    hub: HubEventos,
) -> None:
    movil = hub.abrir_flujo("marta", None, _vigente, 5)
    tablet = hub.abrir_flujo("marta", None, _vigente, 5)
    ajeno = hub.abrir_flujo("luis", None, _vigente, 0.05)

    await hub.publicar("marta", "unread.changed", {"session_id": "s1", "no_leidos": 2}, True)

    assert _parsear((await _tomar(movil, 1))[0])["event"] == "unread.changed"
    assert _parsear((await _tomar(tablet, 1))[0])["event"] == "unread.changed"
    assert (await _tomar(ajeno, 1))[0].startswith(": ping")  # lo de Marta no es suyo
    for f in (movil, tablet, ajeno):
        await f.aclose()


async def test_un_transitorio_no_se_guarda_ni_se_reproduce(
    hub: HubEventos, sesiones: SqliteSesiones
) -> None:
    await hub.publicar("marta", "turn.thinking", {"session_id": "s1"}, False)

    assert await sesiones.eventos_desde("marta", 0) == []
    flujo = hub.abrir_flujo("marta", 0, _vigente, 0.05)
    assert (await _tomar(flujo, 1))[0].startswith(": ping")
    await flujo.aclose()


async def test_last_event_id_reproduce_los_durables_posteriores_y_sigue_en_vivo(
    hub: HubEventos,
) -> None:
    s1 = await hub.publicar("marta", "session.created", {"n": 1}, True)
    await hub.publicar("marta", "session.updated", {"n": 2}, True)
    await hub.publicar("luis", "session.updated", {"n": 99}, True)  # de otro usuario
    await hub.publicar("marta", "message.created", {"n": 3}, True)

    flujo = hub.abrir_flujo("marta", s1, _vigente, 5)
    repetidos = [_parsear(c) for c in await _tomar(flujo, 2)]
    assert [json.loads(r["data"])["n"] for r in repetidos] == [2, 3]

    await hub.publicar("marta", "unread.changed", {"n": 4}, True)
    vivo = _parsear((await _tomar(flujo, 1))[0])
    assert json.loads(vivo["data"])["n"] == 4
    assert int(vivo["id"]) > int(repetidos[-1]["id"])
    await flujo.aclose()


async def test_resync_si_el_id_es_anterior_a_lo_que_la_retencion_conserva(
    hub: HubEventos, reloj: Reloj
) -> None:
    viejo = await hub.publicar("marta", "session.created", {"n": 1}, True)
    reloj.ahora = T0 + timedelta(hours=73)
    reciente = await hub.publicar("marta", "session.updated", {"n": 2}, True)
    assert await hub.purgar() == 1

    flujo = hub.abrir_flujo("marta", viejo, _vigente, 5)
    primero = _parsear((await _tomar(flujo, 1))[0])
    assert primero["event"] == "resync"
    assert primero["data"] == "{}"
    assert "id" not in primero
    # Y sigue en vivo; lo conservado NO se reproduce (la app recarga todo).
    await hub.publicar("marta", "session.updated", {"n": 3}, True)
    assert json.loads(_parsear((await _tomar(flujo, 1))[0])["data"])["n"] == 3
    assert reciente > viejo
    await flujo.aclose()


async def test_un_id_dentro_de_la_retencion_no_dispara_resync(
    hub: HubEventos, reloj: Reloj
) -> None:
    primero = await hub.publicar("marta", "session.created", {"n": 1}, True)
    reloj.ahora = T0 + timedelta(hours=73)
    await hub.publicar("marta", "session.updated", {"n": 2}, True)
    await hub.purgar()  # se va el primero; el cliente ya había visto hasta el segundo
    flujo = hub.abrir_flujo("marta", primero + 1, _vigente, 0.05)

    assert (await _tomar(flujo, 1))[0].startswith(": ping")
    await flujo.aclose()


async def test_la_purga_borra_solo_lo_vencido(
    hub: HubEventos, sesiones: SqliteSesiones, reloj: Reloj
) -> None:
    await hub.publicar("marta", "session.created", {}, True)
    reloj.ahora = T0 + timedelta(hours=71)
    await hub.publicar("marta", "session.updated", {}, True)
    reloj.ahora = T0 + timedelta(hours=73)

    assert await hub.purgar() == 1
    assert [e.tipo for e in await sesiones.eventos_desde("marta", 0)] == ["session.updated"]


async def test_el_heartbeat_cierra_el_flujo_si_el_vinculo_desaparecio(hub: HubEventos) -> None:
    vinculado = True

    async def vigente() -> bool:
        return vinculado

    flujo = hub.abrir_flujo("marta", None, vigente, 0.02)
    assert (await _tomar(flujo, 1))[0] == ": ping\n\n"

    vinculado = False  # ``unlink`` / ``revoke`` desde el CLI
    with pytest.raises(StopAsyncIteration):
        await _tomar(flujo, 5)
    assert hub.suscriptores("marta") == 0


async def test_cerrar_emite_server_restarting_y_termina_los_flujos(hub: HubEventos) -> None:
    uno = hub.abrir_flujo("marta", None, _vigente, 5)
    dos = hub.abrir_flujo("luis", None, _vigente, 5)

    await hub.cerrar()

    for flujo in (uno, dos):
        evento = _parsear((await _tomar(flujo, 1))[0])
        assert evento["event"] == "server.restarting"
        assert "id" not in evento
        with pytest.raises(StopAsyncIteration):
            await _tomar(flujo, 1)
    assert hub.suscriptores("marta") == 0
    await hub.cerrar()  # idempotente


async def test_un_flujo_nuevo_tras_cerrar_termina_enseguida(hub: HubEventos) -> None:
    await hub.cerrar()

    flujo = hub.abrir_flujo("marta", None, _vigente, 5)

    with pytest.raises(StopAsyncIteration):
        await _tomar(flujo, 1)


async def test_tipos_desconocidos_o_con_durabilidad_cruzada_se_rechazan(hub: HubEventos) -> None:
    with pytest.raises(ValueError):
        await hub.publicar("marta", "inventado", {}, False)
    with pytest.raises(ValueError):
        await hub.publicar("marta", "turn.started", {}, True)
    with pytest.raises(ValueError):
        await hub.publicar("marta", "session.created", {}, False)


# --- correcciones del verificador independiente ------------------------------------------


async def test_revocado_con_trafico_continuo_el_flujo_se_corta_en_un_intervalo(
    hub: HubEventos,
) -> None:
    vinculado = True

    async def vigente() -> bool:
        return vinculado

    flujo = hub.abrir_flujo("marta", None, vigente, 0.1)

    async def trafico() -> None:
        while True:
            await hub.publicar("marta", "turn.thinking", {"session_id": "s1"}, False)
            await asyncio.sleep(0.01)

    emisor = asyncio.create_task(trafico())
    try:
        await _tomar(flujo, 3)  # el tráfico fluye con el vínculo vivo
        vinculado = False
        recibidos = 0
        cortado = False
        for _ in range(200):
            try:
                await _tomar(flujo, 1)
            except StopAsyncIteration:
                cortado = True
                break
            recibidos += 1
        # Un intervalo (0.1 s) a ~100 eventos/s ⇒ ~10 chunks de margen; antes seguía sin fin.
        assert cortado and recibidos <= 20
    finally:
        emisor.cancel()
    assert hub.suscriptores("marta") == 0


async def test_una_purga_entre_leer_la_retencion_y_reproducir_dispara_resync(
    hub: HubEventos, sesiones: SqliteSesiones, reloj: Reloj
) -> None:
    primero = await hub.publicar("marta", "session.created", {"n": 1}, True)
    reloj.ahora = T0 + timedelta(hours=73)
    await hub.publicar("marta", "session.updated", {"n": 2}, True)

    original = sesiones.eventos_desde

    async def con_purga_en_medio(usuario_id: str, seq: int):  # type: ignore[no-untyped-def]
        eventos = await original(usuario_id, seq)
        await hub.purgar()  # la purga corre entre las dos lecturas
        return eventos

    sesiones.eventos_desde = con_purga_en_medio  # type: ignore[method-assign]
    flujo = hub.abrir_flujo("marta", primero - 1, _vigente, 5)

    assert _parsear((await _tomar(flujo, 1))[0])["event"] == "resync"
    await flujo.aclose()


async def test_last_event_id_invalido_emite_resync_y_sigue_en_vivo(hub: HubEventos) -> None:
    flujo = hub.abrir_flujo("marta", None, _vigente, 5, resync=True)

    assert _parsear((await _tomar(flujo, 1))[0])["event"] == "resync"
    await hub.publicar("marta", "unread.changed", {"n": 1}, True)
    assert _parsear((await _tomar(flujo, 1))[0])["event"] == "unread.changed"
    await flujo.aclose()


async def test_aclose_de_un_flujo_que_nunca_arranco_libera_al_suscriptor(
    hub: HubEventos,
) -> None:
    flujo = hub.abrir_flujo("marta", None, _vigente, 5)
    assert hub.suscriptores("marta") == 1

    await flujo.aclose()

    assert hub.suscriptores("marta") == 0


async def test_replay_con_publicaciones_concurrentes_da_ids_exactos_sin_duplicados(
    hub: HubEventos,
) -> None:
    base = await hub.publicar("marta", "session.created", {"n": 0}, True)
    for n in range(1, 4):
        await hub.publicar("marta", "session.updated", {"n": n}, True)
    flujo = hub.abrir_flujo("marta", base, _vigente, 5)

    async def publicar_mas() -> None:
        for n in range(4, 10):
            await hub.publicar("marta", "session.updated", {"n": n}, True)
            await asyncio.sleep(0)

    emisor = asyncio.create_task(publicar_mas())
    recibidos = [_parsear(c) for c in await _tomar(flujo, 9)]
    await emisor

    ids = [int(r["id"]) for r in recibidos]
    assert ids == list(range(base + 1, base + 10))
    assert [json.loads(r["data"])["n"] for r in recibidos] == list(range(1, 10))
    await flujo.aclose()


async def test_cola_llena_cierra_el_flujo_y_libera_al_suscriptor(
    hub: HubEventos, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("inaki.channels.android.hub._MAX_PENDIENTES", 2)
    flujo = hub.abrir_flujo("marta", None, _vigente, 5)

    for _ in range(3):  # nadie consume: la tercera desborda
        await hub.publicar("marta", "turn.thinking", {"session_id": "s1"}, False)

    assert hub.suscriptores("marta") == 0
    with pytest.raises(StopAsyncIteration):
        await _tomar(flujo, 1)
