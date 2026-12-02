"""Nada de lo que sale hacia la app lleva la ruta del servidor: sale como ``file:<file_id>``.

``history.db`` conserva la ruta real (el agente la necesita). La asociación fichero→mensaje
se guarda al escribir el mensaje, así que dos subidas de los mismos bytes son dos adjuntos.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from inaki.shared.message import Message, Role
from tests.channels.android.test_media import JPEG, Entorno, entorno  # noqa: F401
from tests.channels.android.test_turnos import RunAgentFalso

PDF = b"%PDF-1.4 mismos bytes"


class RunAgentComoElKernel(RunAgentFalso):
    """Como el kernel: el mensaje del usuario entra a ``history.db`` al empezar el turno."""

    async def execute(self, **kw: Any) -> str:
        assert self.historial is not None
        if kw["user_input"]:  # el turno derivado de un álbum no trae entrada propia
            await self.historial.append(
                "dev",
                Message(role=Role.USER, content=kw["user_input"]),
                channel=kw["channel"],
                chat_id=kw["chat_id"],
            )
        return await super().execute(**kw)


@pytest.fixture
def e(entorno: Entorno) -> Entorno:  # noqa: F811
    nuevo = RunAgentComoElKernel(historial=entorno.historial)
    entorno.agente.run_agent = nuevo
    entorno.run_agent = nuevo
    return entorno


async def _pagina(e: Entorno, sid: str) -> list[dict[str, Any]]:
    h = await e.http.get(f"/v1/sessions/{sid}/messages", headers=e.headers)
    assert h.status_code == 200
    return list(h.json()["mensajes"])


async def test_un_mensaje_con_fichero_llega_a_la_app_con_file_id_y_no_con_la_ruta(
    e: Entorno,
) -> None:
    sid = await e.crear_sesion()

    r = await e.post(
        sid, data={"texto": "leelo"}, files=[("files", ("informe.pdf", PDF, "application/pdf"))]
    )
    await e.esperar()

    fid = r.json()["adjuntos"][0]["file_id"]
    ruta = (await e.fichero(fid)).ruta
    # message.created
    creado = [p["message"] for p in e.payloads("message.created")]
    usuario = [m for m in creado if m["role"] == "user"][0]
    assert (
        usuario["content"] == f"@file informe.pdf (application/pdf) at file:{fid}\n@caption: leelo"
    )
    # la página de historial
    page = [m for m in await _pagina(e, sid) if m["role"] == "user"]
    assert page[0]["content"] == usuario["content"]
    assert [a["file_id"] for a in page[0]["adjuntos"]] == [fid]
    # el replay del evento durable
    guardados = await e.app.state.sesiones.eventos_desde("marta", 0)
    replay = [e.payload["message"] for e in guardados if e.tipo == "message.created"]
    assert all(ruta not in str(m) for m in replay)
    assert any(f"file:{fid}" in m["content"] for m in replay)
    assert all(ruta not in str(p) for p in e.payloads("message.created"))


async def test_history_db_conserva_la_ruta_real_del_fichero(e: Entorno) -> None:
    sid = await e.crear_sesion()

    r = await e.post(
        sid, data={"texto": "leelo"}, files=[("files", ("informe.pdf", PDF, "application/pdf"))]
    )
    await e.esperar()

    ruta = (await e.fichero(r.json()["adjuntos"][0]["file_id"])).ruta
    usuario = [c for rol, c in await e.filas(sid) if rol is Role.USER]
    assert usuario == [f"@file informe.pdf (application/pdf) at {ruta}\n@caption: leelo"]


async def test_dos_subidas_de_los_mismos_bytes_son_dos_adjuntos_cada_uno_con_su_id(
    e: Entorno,
) -> None:
    sid = await e.crear_sesion()

    r1 = await e.post(
        sid, data={"texto": "uno"}, files=[("files", ("a.pdf", PDF, "application/pdf"))]
    )
    await e.esperar()
    r2 = await e.post(
        sid, data={"texto": "dos"}, files=[("files", ("b.pdf", PDF, "application/pdf"))]
    )
    await e.esperar()

    id1 = r1.json()["adjuntos"][0]["file_id"]
    id2 = r2.json()["adjuntos"][0]["file_id"]
    assert id1 != id2
    assert (await e.fichero(id1)).ruta == (await e.fichero(id2)).ruta
    usuarios = [m for m in await _pagina(e, sid) if m["role"] == "user"]
    por_id = {m["adjuntos"][0]["nombre"]: m for m in usuarios}
    assert [a["file_id"] for a in por_id["a.pdf"]["adjuntos"]] == [id1]
    assert [a["file_id"] for a in por_id["b.pdf"]["adjuntos"]] == [id2]
    assert f"at file:{id1}\n" in por_id["a.pdf"]["content"]
    assert f"at file:{id2}\n" in por_id["b.pdf"]["content"]
    anunciados = [p["message"] for p in e.payloads("message.created")]
    assert [m["content"] for m in anunciados if m["role"] == "user"] == [
        por_id["a.pdf"]["content"],
        por_id["b.pdf"]["content"],
    ]


async def test_un_album_con_los_mismos_bytes_lista_cada_fichero_en_su_mensaje(
    e: Entorno,
) -> None:
    sid = await e.crear_sesion()

    r = await e.post(
        sid,
        files=[
            ("files", ("a.pdf", PDF, "application/pdf")),
            ("files", ("b.pdf", PDF, "application/pdf")),
        ],
    )
    await e.esperar()

    ids = [a["file_id"] for a in r.json()["adjuntos"]]
    page = [m for m in await _pagina(e, sid) if m["role"] == "user"]
    assert len(page) == 1
    assert sorted(a["file_id"] for a in page[0]["adjuntos"]) == sorted(ids)
    assert (await e.fichero(ids[0])).ruta not in page[0]["content"]


async def test_el_analisis_de_una_foto_se_reescribe_como_file_id(
    e: Entorno,
) -> None:
    sid = await e.crear_sesion()
    assert await e.registro.try_mark_busy(("dev", "android", sid))
    e.eventos.clear()

    r = await e.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])
    await e.esperar()

    fid = r.json()["adjuntos"][0]["file_id"]
    ruta = (await e.fichero(fid)).ruta
    # history.db: la ruta real, también en el delta del análisis
    assert f"@analysis (for {ruta}): Se ve un gato en una ventana." in [
        c for _, c in await e.filas(sid)
    ]
    mensajes = await _pagina(e, sid)
    assert f"@analysis (for file:{fid}): Se ve un gato en una ventana." in [
        m["content"] for m in mensajes
    ]
    assert all(ruta not in m["content"] for m in mensajes)


async def test_la_respuesta_del_asistente_y_los_intermedios_no_llevan_la_ruta(
    e: Entorno,
) -> None:
    sid = await e.crear_sesion()
    r = await e.post(
        sid, data={"texto": "uno"}, files=[("files", ("a.pdf", PDF, "application/pdf"))]
    )
    await e.esperar()
    fid = r.json()["adjuntos"][0]["file_id"]
    ruta = (await e.fichero(fid)).ruta
    e.run_agent.respuesta = f"lo dejé en {ruta}"

    async def pasos(sink: Any) -> None:
        await sink.emit(f"leyendo {ruta}")

    e.run_agent.pasos = pasos  # type: ignore[attr-defined]
    e.eventos.clear()
    await e.post(sid, data={"texto": "otra"})
    await e.esperar()

    assert e.payloads("turn.intermediate") == [{"session_id": sid, "text": f"leyendo file:{fid}"}]
    asistente = [
        p["message"]["content"]
        for p in e.payloads("message.created")
        if p["message"]["role"] == "assistant"
    ]
    assert asistente == [f"lo dejé en file:{fid}"]


async def test_sin_adjuntos_el_historial_sale_igual_que_antes(e: Entorno) -> None:
    sid = await e.crear_sesion()

    await e.post(sid, data={"texto": "hola /tmp/x.pdf"})
    await e.esperar()

    mensajes = await _pagina(e, sid)
    assert [m["content"] for m in mensajes if m["role"] == "user"] == ["hola /tmp/x.pdf"]
    assert all("adjuntos" not in m for m in mensajes)


async def test_una_android_db_anterior_gana_la_columna_mensaje_id_sin_perder_filas(
    tmp_path: Path,
) -> None:
    import sqlite3

    from inaki.channels.android.ficheros import SqliteFicheros

    db = tmp_path / "android.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE ficheros (file_id TEXT PRIMARY KEY, usuario_id TEXT NOT NULL, "
        "session_id TEXT, agent_id TEXT NOT NULL, ruta TEXT NOT NULL, nombre TEXT NOT NULL, "
        "mime TEXT NOT NULL, sha256 TEXT NOT NULL, tamano INTEGER NOT NULL, creado TEXT NOT NULL)"
    )
    con.execute(
        "INSERT INTO ficheros VALUES ('f1', 'marta', 's1', 'dev', '/ws/a.pdf', 'a.pdf', "
        "'application/pdf', 'x', 3, '2026-01-01T00:00:00+00:00')"
    )
    con.commit()
    con.close()

    ficheros = SqliteFicheros(db)
    await ficheros.ensure_schema()
    await SqliteFicheros(db).ensure_schema()  # idempotente

    fila = await ficheros.obtener("f1")
    assert fila is not None and fila.mensaje_id is None and fila.ruta == "/ws/a.pdf"


async def test_los_ficheros_sin_asociacion_conocida_caen_por_ruta_uno_por_mensaje(
    e: Entorno,
) -> None:
    sid = await e.crear_sesion()
    r1 = await e.post(
        sid, data={"texto": "uno"}, files=[("files", ("a.pdf", PDF, "application/pdf"))]
    )
    await e.esperar()
    r2 = await e.post(
        sid, data={"texto": "dos"}, files=[("files", ("b.pdf", PDF, "application/pdf"))]
    )
    await e.esperar()
    id1, id2 = (r["adjuntos"][0]["file_id"] for r in (r1.json(), r2.json()))
    # una fila vieja: ninguna asociación guardada
    import aiosqlite

    async with aiosqlite.connect(e.app.state.ficheros._db_path) as db:  # noqa: SLF001
        await db.execute("UPDATE ficheros SET mensaje_id = NULL")
        await db.commit()

    usuarios = [m for m in await _pagina(e, sid) if m["role"] == "user"]

    # el fichero más viejo va al mensaje más viejo, y cada mensaje recibe solo uno
    assert [
        [a["file_id"] for a in m["adjuntos"]] for m in sorted(usuarios, key=lambda m: m["id"])
    ] == [
        [id1],
        [id2],
    ]


def test_la_reescritura_no_corta_una_ruta_mas_larga_que_empieza_igual() -> None:
    from inaki.channels.android.mensajes import reescribir_rutas

    refs = {"/w/a.png": "file:1"}

    assert reescribir_rutas("ver /w/a.png.bak y /w/a.png2", refs) == "ver /w/a.png.bak y /w/a.png2"
    assert reescribir_rutas("ver /w/a.png/x", refs) == "ver /w/a.png/x"
    # Al final de una frase o entre signos sí es la ruta del fichero.
    assert reescribir_rutas("ver /w/a.png. Y (/w/a.png)", refs) == "ver file:1. Y (file:1)"
