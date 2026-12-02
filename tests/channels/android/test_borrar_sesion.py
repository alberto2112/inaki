"""``DELETE /v1/sessions/{id}``: 409 sin consolidar, consolidar o no, turno en curso y todo lo
que el borrado se lleva (historial, ficheros, eventos, leídos) y lo que deja (identidad)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from inaki.channels.android.sesiones import SqliteSesiones
from inaki.shared.errors import ConsolidationError
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role
from tests.channels.android.fabrica import LUIS, Entorno, construir
from tests.conftest import FakeIdentityGate


@pytest.fixture
async def entorno(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Entorno]:
    async with construir(tmp_path, fake_identity_gate, espera_borrado=0.3) as e:
        yield e


async def _poblar(e: Entorno, sid: str, usuario: str = "marta") -> None:
    """Deja en la sesión: historial, identidad, leído y un evento durable."""
    await e.historial.append(
        "dev", Message(role=Role.USER, content="hola"), channel="android", chat_id=sid
    )
    await e.historial.save_identity(
        "dev", IdentityScope("android", sid), IdentityScope("user", usuario)
    )
    sesiones: SqliteSesiones = e.app.state.sesiones
    from datetime import datetime, timezone

    await sesiones.agregar_evento(
        usuario,
        "message.created",
        {"session_id": sid, "message": {"content": "secreto"}},
        datetime.now(timezone.utc),
    )
    await sesiones.marcar_leido(usuario, sid, 1)


# --- el 409 y los modos de consolidar ----------------------------------------------


async def test_con_pendientes_y_sin_parametro_es_409_y_no_borra_nada(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    await _poblar(entorno, sid)
    entorno.consolidador.n_pendientes = 3

    r = await entorno.borrar(sid)

    assert r.status_code == 409
    cuerpo = r.json()
    assert cuerpo["error"] == "sin_consolidar"
    assert cuerpo["pendientes"] == 3
    assert cuerpo["detalle"]
    assert entorno.consolidador.consultados == [IdentityScope("android", sid)]
    assert entorno.consolidador.consolidados == []
    assert entorno.filas_historial(sid) == 1
    assert await entorno.app.state.sesiones.obtener("marta", sid) is not None


async def test_sin_pendientes_y_sin_parametro_borra(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    await _poblar(entorno, sid)

    r = await entorno.borrar(sid)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "consolidado": False}
    assert await entorno.app.state.sesiones.obtener("marta", sid) is None
    assert entorno.consolidador.consolidados == []


async def test_consolidar_si_consolida_esa_conversacion_y_despues_borra(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    await _poblar(entorno, sid)
    entorno.consolidador.n_pendientes = 2

    r = await entorno.borrar(sid, "si")

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "consolidado": True}
    assert entorno.consolidador.consolidados == [IdentityScope("android", sid)]
    assert entorno.filas_historial(sid) == 0
    assert await entorno.app.state.sesiones.obtener("marta", sid) is None


async def test_si_la_consolidacion_falla_no_se_borra_nada(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    await _poblar(entorno, sid)
    entorno.consolidador.n_pendientes = 2
    entorno.consolidador.error = ConsolidationError("clave-secreta-del-provider")

    r = await entorno.borrar(sid, "si")

    assert r.status_code == 502
    assert r.json()["error"] == "consolidacion_fallida"
    assert "clave-secreta" not in r.text  # nunca str(exc)
    assert entorno.filas_historial(sid) == 1
    assert await entorno.app.state.sesiones.obtener("marta", sid) is not None
    assert entorno.consulta(entorno.db_android, "SELECT COUNT(*) FROM leidos")[0][0] == 1


async def test_consolidar_no_borra_sin_consolidar_aunque_haya_pendientes(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    await _poblar(entorno, sid)
    entorno.consolidador.n_pendientes = 5

    r = await entorno.borrar(sid, "no")

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "consolidado": False}
    assert entorno.consolidador.consolidados == []
    assert entorno.consolidador.consultados == []  # ni siquiera pregunta
    assert await entorno.app.state.sesiones.obtener("marta", sid) is None


async def test_un_valor_de_consolidar_invalido_es_422(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    r = await entorno.borrar(sid, "quizas")
    assert r.status_code == 422
    assert await entorno.app.state.sesiones.obtener("marta", sid) is not None


async def test_borrar_exige_bearer_y_la_ajena_es_404(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    sin = await entorno.http.delete(f"/v1/sessions/{sid}")
    ajena = await entorno.borrar(sid, headers=entorno.headers_luis)
    inexistente = await entorno.borrar("no-existe")

    assert sin.status_code == 401
    assert ajena.status_code == 404
    assert ajena.json()["error"] == "sesion_no_encontrada"
    assert inexistente.status_code == 404
    assert await entorno.app.state.sesiones.obtener("marta", sid) is not None
    assert entorno.consolidador.consultados == []


# --- turno en curso -------------------------------------------------------------------


async def test_un_turno_en_curso_se_cancela_y_se_espera_antes_de_borrar(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    entorno.run_agent.espera = asyncio.Event()
    assert (await entorno.enviar(sid)).status_code == 202
    await entorno.run_agent.arranco.wait()

    r = await entorno.borrar(sid, "no")

    assert r.status_code == 200
    assert entorno.registro.cancelados == [("dev", "android", sid)]
    assert not entorno.app.state.turnos.trabajando("dev", sid)
    assert entorno.filas_historial(sid) == 0
    assert await entorno.app.state.sesiones.obtener("marta", sid) is None


async def test_la_consolidacion_corre_despues_de_que_el_turno_terminó(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    entorno.run_agent.espera = asyncio.Event()
    await entorno.enviar(sid)
    await entorno.run_agent.arranco.wait()
    entorno.consolidador.n_pendientes = 1
    visto: list[bool] = []
    original = entorno.consolidador.execute

    async def espiar(conversacion: IdentityScope | None = None) -> str:
        visto.append(entorno.app.state.turnos.trabajando("dev", sid))
        return await original(conversacion)

    entorno.consolidador.execute = espiar  # type: ignore[method-assign]

    r = await entorno.borrar(sid, "si")

    assert r.status_code == 200
    assert visto == [False]


async def test_un_turno_que_no_termina_es_409_y_no_borra_nada(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    entorno.registro.libera = False
    entorno.run_agent.espera = asyncio.Event()
    await entorno.enviar(sid)
    await entorno.run_agent.arranco.wait()
    entorno.consolidador.n_pendientes = 1

    r = await entorno.borrar(sid, "si")

    assert r.status_code == 409
    assert r.json()["error"] == "turno_en_curso"
    assert entorno.consolidador.consolidados == []  # ni consolidó: no hay borrado a medias
    assert await entorno.app.state.sesiones.obtener("marta", sid) is not None
    assert entorno.filas_historial(sid) >= 1
    entorno.run_agent.espera.set()
    await entorno.esperar()


# --- lo que se lleva y lo que deja ------------------------------------------------------


async def test_borra_el_historial_pero_deja_la_identidad_de_la_conversacion(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    await _poblar(entorno, sid)

    assert (await entorno.borrar(sid)).status_code == 200

    assert entorno.filas_historial(sid) == 0
    assert await entorno.historial.load_identity("dev", "android", sid) == IdentityScope(
        "user", "marta"
    )


async def test_borra_los_ficheros_y_solo_desvincula_del_disco_los_no_compartidos(
    entorno: Entorno,
) -> None:
    almacen = entorno.app.state.almacen
    s1 = await entorno.crear_sesion()
    s2 = await entorno.crear_sesion()
    s3 = await entorno.crear_sesion(entorno.headers_luis)
    ws = str(entorno.workspace)

    async def guardar(sid: str, usuario: str, datos: bytes, nombre: str):
        return await almacen.guardar(
            workspace=ws,
            usuario_id=usuario,
            session_id=sid,
            agent_id="dev",
            nombre=nombre,
            mime="text/plain",
            datos=datos,
        )

    propio = await guardar(s1, "marta", b"solo de s1", "a.txt")
    compartido_sesion = await guardar(s1, "marta", b"en s1 y s2", "b.txt")
    await guardar(s2, "marta", b"en s1 y s2", "b.txt")
    compartido_usuario = await guardar(s1, "marta", b"de marta y luis", "c.txt")
    ajeno = await guardar(s3, "luis", b"de marta y luis", "c.txt")

    r = await entorno.borrar(s1)

    assert r.status_code == 200
    assert entorno.consulta(
        entorno.db_android, "SELECT COUNT(*) FROM ficheros WHERE session_id = ?", s1
    ) == [(0,)]
    assert not Path(propio.ruta).exists()
    assert Path(compartido_sesion.ruta).exists()
    assert Path(compartido_usuario.ruta).exists()
    assert await almacen.ficheros.obtener(ajeno.file_id) is not None
    assert await almacen.ficheros.obtener(compartido_usuario.file_id) is None


async def test_no_borra_un_fichero_fuera_del_directorio_del_canal(
    entorno: Entorno, tmp_path: Path
) -> None:
    from datetime import datetime, timezone

    from inaki.channels.android.ficheros import Fichero

    sid = await entorno.crear_sesion()
    fuera = tmp_path / "importante.txt"
    fuera.write_text("no me toques")
    enlace_destino = entorno.workspace / "android"
    enlace_destino.mkdir(exist_ok=True)
    enlace = enlace_destino / "enlace.txt"
    enlace.symlink_to(fuera)
    ficheros = entorno.app.state.ficheros
    for ruta, fid in ((fuera, "f1"), (enlace, "f2")):
        await ficheros.registrar(
            Fichero(
                file_id=fid,
                usuario_id="marta",
                session_id=sid,
                agent_id="dev",
                ruta=str(ruta),
                nombre="x",
                mime="text/plain",
                sha256="0",
                tamano=1,
                creado=datetime.now(timezone.utc),
            )
        )

    r = await entorno.borrar(sid)

    assert r.status_code == 200
    assert fuera.exists()
    assert enlace.is_symlink()
    assert await ficheros.obtener("f1") is None  # la fila sí se va


async def test_borra_los_eventos_y_el_leido_de_esa_sesion_y_deja_los_de_las_demas(
    entorno: Entorno,
) -> None:
    s1 = await entorno.crear_sesion()
    s2 = await entorno.crear_sesion()
    await _poblar(entorno, s1)
    await _poblar(entorno, s2)

    assert (await entorno.borrar(s1)).status_code == 200

    sesiones: SqliteSesiones = entorno.app.state.sesiones
    eventos = await sesiones.eventos_desde("marta", 0)

    def de(sid: str) -> list[str]:
        return [
            e.tipo
            for e in eventos
            if sid
            in (e.payload.get("session_id"), (e.payload.get("session") or {}).get("session_id"))
        ]

    assert de(s1) == ["session.deleted"]  # ni message.created ni session.created
    assert "message.created" in de(s2) and "session.created" in de(s2)
    assert "secreto" not in str([e.payload for e in eventos if e.payload.get("session_id") == s1])
    leidos = entorno.consulta(entorno.db_android, "SELECT session_id FROM leidos")
    assert leidos == [(s2,)]


async def test_publica_session_deleted_durable(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    entorno.eventos.clear()

    await entorno.borrar(sid)

    assert ("session.deleted", {"session_id": sid}) in entorno.eventos
    guardados = await entorno.app.state.sesiones.eventos_desde("marta", 0)
    assert [e.payload for e in guardados if e.tipo == "session.deleted"] == [{"session_id": sid}]


async def test_la_bandeja_se_puede_borrar_y_se_recrea_en_el_siguiente_listado(
    entorno: Entorno,
) -> None:
    r = await entorno.http.get("/v1/sessions", headers=entorno.headers)
    bandeja = next(
        s for s in r.json()["sesiones"] if s["tipo"] == "bandeja" and s["agent_id"] == "dev"
    )

    borrado = await entorno.borrar(bandeja["session_id"])
    assert borrado.status_code == 200

    otra = await entorno.http.get("/v1/sessions", headers=entorno.headers)
    nueva = [
        s for s in otra.json()["sesiones"] if s["tipo"] == "bandeja" and s["agent_id"] == "dev"
    ]
    assert len(nueva) == 1
    assert nueva[0]["session_id"] != bandeja["session_id"]


async def test_un_invitado_borra_su_sesion_pero_no_la_de_marta(
    entorno: Entorno,
) -> None:
    de_marta = await entorno.crear_sesion()
    de_luis = await entorno.crear_sesion(entorno.headers_luis)

    assert (await entorno.borrar(de_marta, headers=entorno.headers_luis)).status_code == 404
    assert (await entorno.borrar(de_luis, headers=entorno.headers_luis)).status_code == 200
    assert LUIS.usuario_id == "luis"
    assert await entorno.app.state.sesiones.obtener("marta", de_marta) is not None
