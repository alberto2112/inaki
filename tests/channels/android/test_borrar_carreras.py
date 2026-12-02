"""Borrar una sesión contra lo que corre a su alrededor: un mensaje en vuelo no la resucita,
un turno que escribe durante la espera no se borra sin preguntar, y el guardado deduplicado
no pierde su fichero contra un borrado concurrente."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from inaki.channels.android.errores import ErrorApi
from inaki.channels.android.ficheros import AlmacenFicheros, Fichero, SqliteFicheros
from inaki.shared.identity import IdentityScope
from tests.channels.android.fabrica import MARTA, Entorno, construir
from tests.conftest import FakeIdentityGate


@pytest.fixture
async def entorno(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Entorno]:
    async with construir(tmp_path, fake_identity_gate, espera_borrado=0.3) as e:
        yield e


async def _eventos_con_contenido(e: Entorno, sid: str) -> list[str]:
    guardados = await e.app.state.sesiones.eventos_desde("marta", 0)
    return [x.tipo for x in guardados if x.payload.get("session_id") == sid]


# --- B1: un mensaje en vuelo no resucita la sesión ----------------------------------------


async def test_lanzar_un_turno_con_una_sesion_ya_borrada_es_404_y_no_escribe(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    rancia = await entorno.app.state.sesiones.obtener("marta", sid)
    assert rancia is not None
    assert (await entorno.borrar(sid)).status_code == 200
    entorno.eventos.clear()

    with pytest.raises(ErrorApi) as info:
        await entorno.app.state.turnos.iniciar(MARTA, rancia, "hola")
    await entorno.esperar()

    assert info.value.status == 404
    assert info.value.error == "sesion_no_encontrada"
    assert entorno.filas_historial(sid) == 0
    assert "message.created" not in entorno.tipos()
    assert "message.created" not in await _eventos_con_contenido(entorno, sid)


async def test_depositar_con_una_sesion_ya_borrada_es_404_y_no_escribe(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    rancia = await entorno.app.state.sesiones.obtener("marta", sid)
    assert rancia is not None
    assert (await entorno.borrar(sid)).status_code == 200

    with pytest.raises(ErrorApi) as info:
        await entorno.app.state.turnos.depositar(MARTA, rancia, "@file(x)")

    assert info.value.status == 404
    assert entorno.filas_historial(sid) == 0
    assert "message.created" not in await _eventos_con_contenido(entorno, sid)


async def test_con_la_marca_de_borrado_puesta_un_mensaje_es_409_y_no_escribe(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    entorno.registro.libera = False
    entorno.run_agent.espera = asyncio.Event()
    assert (await entorno.enviar(sid, "primero")).status_code == 202
    await entorno.run_agent.arranco.wait()

    borrado = asyncio.create_task(entorno.borrar(sid, "no"))  # espera al turno (0.3 s)
    async with asyncio.timeout(2):
        while not entorno.app.state.turnos.borrando("dev", sid):
            await asyncio.sleep(0.005)
    filas_antes = entorno.filas_historial(sid)  # la fila del primer mensaje, ya escrita
    assert filas_antes == 1
    r = await entorno.enviar(sid, "segundo")
    deposito = await entorno.http.post(
        f"/v1/sessions/{sid}/messages",
        files=[("files", ("a.txt", b"datos", "text/plain"))],
        headers=entorno.headers,
    )

    assert r.status_code == 409
    assert r.json()["error"] == "sesion_borrandose"
    assert deposito.status_code == 409
    assert deposito.json()["error"] == "sesion_borrandose"
    assert entorno.filas_historial(sid) == filas_antes
    assert (await borrado).status_code == 409  # el turno no terminó: no se borró
    assert entorno.consulta(entorno.db_android, "SELECT COUNT(*) FROM ficheros")[0][0] == 0
    assert not list((entorno.workspace / "android").glob("*"))

    # El borrado fallido suelta la marca: la sesión vuelve a aceptar mensajes.
    entorno.run_agent.espera.set()
    await entorno.esperar()
    assert (await entorno.enviar(sid, "tercero")).status_code == 202
    await entorno.esperar()


async def test_un_post_multipart_lento_contra_un_delete_no_deja_nada(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    sigue = asyncio.Event()
    frontera = "xxfronteraxx"
    cabeza = (
        f'--{frontera}\r\nContent-Disposition: form-data; name="texto"\r\n\r\nhola\r\n'
        f'--{frontera}\r\nContent-Disposition: form-data; name="files"; '
        'filename="a.txt"\r\nContent-Type: text/plain\r\n\r\ndatos'
    ).encode()
    cola = f"\r\n--{frontera}--\r\n".encode()

    async def cuerpo() -> AsyncIterator[bytes]:
        yield cabeza
        await sigue.wait()
        yield cola

    async def post_lento() -> httpx.Response:
        return await entorno.http.post(
            f"/v1/sessions/{sid}/messages",
            content=cuerpo(),
            headers={
                **entorno.headers,
                "Content-Type": f"multipart/form-data; boundary={frontera}",
            },
        )

    lento = asyncio.create_task(post_lento())
    await asyncio.sleep(0.1)  # la ruta ya validó la sesión y está leyendo el cuerpo
    borrado = await entorno.borrar(sid)
    assert borrado.status_code == 200
    sigue.set()
    r = await lento
    await entorno.esperar()

    assert r.status_code == 404
    assert entorno.filas_historial(sid) == 0
    assert "message.created" not in await _eventos_con_contenido(entorno, sid)
    assert entorno.consulta(entorno.db_android, "SELECT COUNT(*) FROM ficheros")[0][0] == 0
    assert not list((entorno.workspace / "android").glob("*"))


async def test_un_fichero_guardado_para_un_mensaje_rechazado_se_descarta_con_su_huerfano(
    entorno: Entorno,
) -> None:
    """La subida ya guardó el fichero (y su fila) cuando el lanzamiento se rechaza."""
    sid = await entorno.crear_sesion()
    otra = await entorno.crear_sesion()
    almacen = entorno.app.state.almacen
    ws = str(entorno.workspace)
    ajeno = await almacen.guardar(
        workspace=ws, usuario_id="marta", session_id=otra, agent_id="dev",
        nombre="b.txt", mime="text/plain", datos=b"compartido",
    )  # fmt: skip
    nuevo = await almacen.guardar(
        workspace=ws, usuario_id="marta", session_id=sid, agent_id="dev",
        nombre="b.txt", mime="text/plain", datos=b"compartido",
    )  # fmt: skip
    propio = await almacen.guardar(
        workspace=ws, usuario_id="marta", session_id=sid, agent_id="dev",
        nombre="c.txt", mime="text/plain", datos=b"solo mio",
    )  # fmt: skip

    await almacen.descartar(ws, [nuevo, propio])

    assert Path(ajeno.ruta).exists()  # otra fila lo sigue usando
    assert not Path(propio.ruta).exists()
    assert await almacen.ficheros.obtener(nuevo.file_id) is None
    assert await almacen.ficheros.obtener(propio.file_id) is None


# --- N1: lo que el turno escribe mientras se espera no se borra sin preguntar ------------


async def test_un_turno_que_escribe_durante_la_espera_frena_el_borrado_con_409(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    entorno.run_agent.espera = asyncio.Event()
    assert (await entorno.enviar(sid)).status_code == 202
    await entorno.run_agent.arranco.wait()
    medidas: list[int] = []

    async def pendientes(conversacion: IdentityScope) -> int:
        medidas.append(1)
        # Antes de cancelar el turno no hay nada; el turno, al cerrarse, deja filas.
        return 0 if len(medidas) == 1 else 2

    entorno.consolidador.pendientes = pendientes  # type: ignore[method-assign]

    r = await entorno.borrar(sid)

    assert r.status_code == 409
    assert r.json()["error"] == "sin_consolidar"
    assert r.json()["pendientes"] == 2
    assert entorno.filas_historial(sid) >= 1
    assert await entorno.app.state.sesiones.obtener("marta", sid) is not None
    # La marca se soltó: la sesión sigue usable.
    assert (await entorno.enviar(sid, "sigo")).status_code == 202
    await entorno.esperar()


# --- N2: guardar con dedupe contra un borrado concurrente -------------------------------


async def test_guardar_deduplicado_no_pierde_su_fichero_contra_un_borrado_concurrente(
    tmp_path: Path,
) -> None:
    ficheros = SqliteFicheros(tmp_path / "android.db")
    almacen = AlmacenFicheros(ficheros)
    ws = str(tmp_path / "ws")
    directorio = Path(ws).resolve() / "android"
    previo = await almacen.guardar(
        workspace=ws, usuario_id="marta", session_id="s1", agent_id="dev",
        nombre="a.txt", mime="text/plain", datos=b"mismo contenido",
    )  # fmt: skip
    entre = asyncio.Event()
    seguir = asyncio.Event()
    registrar = ficheros.registrar

    async def registrar_lento(fichero: Fichero) -> None:
        entre.set()  # el fichero ya está en disco; la fila aún no
        await seguir.wait()
        await registrar(fichero)

    ficheros.registrar = registrar_lento  # type: ignore[method-assign]
    guardado = asyncio.create_task(
        almacen.guardar(
            workspace=ws,
            usuario_id="marta",
            session_id="s2",
            agent_id="dev",
            nombre="a.txt",
            mime="text/plain",
            datos=b"mismo contenido",
        )  # fmt: skip
    )
    await entre.wait()
    borrado = asyncio.create_task(ficheros.borrar_sesion_con_disco("marta", "s1", directorio))
    await asyncio.sleep(0.1)  # el borrado cuenta y desvincula, o espera al candado
    seguir.set()
    nuevo = await guardado
    await borrado

    assert Path(nuevo.ruta).exists()
    assert Path(previo.ruta) == Path(nuevo.ruta)
    fila = await ficheros.obtener(nuevo.file_id)
    assert fila is not None and Path(fila.ruta).exists()
    assert datetime.now(timezone.utc) >= fila.creado
