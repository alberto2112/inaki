"""Salidas con media del canal Android: ``AndroidChannelOutbound.send`` con ``sources``.

Un recordatorio, un ``channel_send`` o un ``bg-N`` pueden mandar fotos, audios, vídeos,
ficheros o álbumes. Cada fuente se COPIA al almacén del usuario (``file_id`` nuevo) y el
evento ``message.created`` lleva ``adjuntos`` con lo que la app necesita para bajarla.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from inaki.channels.android.entrega import EntregaProactiva
from inaki.channels.android.ficheros import AlmacenFicheros, SqliteFicheros
from inaki.channels.android.hub import HubEventos
from inaki.channels.android.outbound import AndroidChannelOutbound
from inaki.channels.android.servicio import ServicioSesiones
from inaki.channels.android.sesiones import TIPO_PERSISTENTE, SqliteSesiones
from inaki.channels.android.store import SqliteDispositivos
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.message import Role
from tests.channels.android.conftest import agente_falso, vincular_async
from tests.conftest import FakeIdentityGate

MARTA = UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)
AHORA = datetime(2026, 1, 1, tzinfo=timezone.utc)


@dataclass
class Entorno:
    outbound: AndroidChannelOutbound
    ficheros: SqliteFicheros
    sesiones: SqliteSesiones
    historial: SQLiteHistoryStore
    eventos: list[tuple[str, dict[str, Any]]]
    workspace: Path
    tmp: Path
    session_id: str


@pytest.fixture
async def entorno(
    tmp_path: Path, fake_identity_gate: FakeIdentityGate, historial: SQLiteHistoryStore
) -> Entorno:
    store = SqliteDispositivos(tmp_path / "android.db")
    sesiones = SqliteSesiones(tmp_path / "android.db")
    hub = HubEventos(sesiones, retencion_horas=72)
    eventos: list[tuple[str, dict[str, Any]]] = []
    original = hub.publicar

    async def espiar(usuario_id: str, tipo: str, payload: dict[str, Any], durable: bool = False):
        eventos.append((tipo, payload))
        return await original(usuario_id, tipo, payload, durable)  # type: ignore[call-overload]

    hub.publicar = espiar  # type: ignore[method-assign,assignment]
    await vincular_async(store, fake_identity_gate, MARTA, "dev-m", "t1")
    ficheros = SqliteFicheros(tmp_path / "android.db")
    workspace = tmp_path / "ws"
    entrega = EntregaProactiva(
        sesiones=sesiones,
        servicio=ServicioSesiones(sesiones, hub),
        hub=hub,
        store=store,
        identity_gate=fake_identity_gate,
        agentes={"dev": agente_falso("dev", historial, workspace=workspace)},  # type: ignore[dict-item]
        almacen=AlmacenFicheros(ficheros),
    )
    outbound = AndroidChannelOutbound(
        get_entrega=lambda: entrega, history=historial, agent_id="dev"
    )
    sesion = await sesiones.crear("marta", "dev", TIPO_PERSISTENTE, None, AHORA)
    return Entorno(
        outbound, ficheros, sesiones, historial, eventos, workspace, tmp_path, sesion.session_id
    )


def _fuente(e: Entorno, nombre: str, datos: bytes) -> Path:
    ruta = e.tmp / "origen" / nombre
    ruta.parent.mkdir(exist_ok=True)
    ruta.write_bytes(datos)
    return ruta


def _creado(e: Entorno) -> dict[str, Any]:
    (payload,) = [p for t, p in e.eventos if t == "message.created"]
    return payload["message"]


def test_declara_todos_los_kinds(entorno: Entorno) -> None:
    assert entorno.outbound.capabilities() == {
        OutboundKind.TEXT,
        OutboundKind.PHOTO,
        OutboundKind.AUDIO,
        OutboundKind.VIDEO,
        OutboundKind.FILE,
        OutboundKind.ALBUM,
    }


async def test_una_foto_se_copia_al_almacen_y_se_anuncia_con_adjuntos(entorno: Entorno) -> None:
    origen = _fuente(entorno, "grafico.png", b"\x89PNG-datos")

    await entorno.outbound.send(
        chat_id=f"marta/{entorno.session_id}",
        kind=OutboundKind.PHOTO,
        sources=[origen],
        caption="el gráfico de hoy",
    )

    mensaje = _creado(entorno)
    (adj,) = mensaje["adjuntos"]
    fila = await entorno.ficheros.obtener(adj["file_id"])
    assert fila is not None
    sha = hashlib.sha256(b"\x89PNG-datos").hexdigest()
    assert fila.ruta == str((entorno.workspace / "android" / f"{sha}.png").resolve())
    assert Path(fila.ruta).read_bytes() == b"\x89PNG-datos"
    assert origen.exists()  # se copia, no se mueve
    assert (fila.usuario_id, fila.session_id, fila.agent_id) == ("marta", entorno.session_id, "dev")
    assert adj == {
        "file_id": fila.file_id,
        "nombre": "grafico.png",
        "mime": "image/png",
        "tamano": len(b"\x89PNG-datos"),
    }
    esperado = f"@photo grafico.png (image/png) at {fila.ruta}\n@caption: el gráfico de hoy"
    # hacia la app la ruta del servidor sale como ``file:<file_id>``; ``history.db`` la conserva
    assert mensaje["content"] == (
        f"@photo grafico.png (image/png) at file:{fila.file_id}\n@caption: el gráfico de hoy"
    )
    assert mensaje["role"] == "assistant"
    pagina = await entorno.historial.load_page("dev", "android", entorno.session_id, None, 10)
    assert [(m.role, m.content) for _, m in pagina] == [(Role.ASSISTANT, esperado)]
    assert mensaje["id"] == pagina[0][0]
    assert fila.mensaje_id == mensaje["id"]  # la asociación se guarda al escribir


async def test_con_record_history_false_se_anuncia_pero_no_se_escribe_el_historial(
    entorno: Entorno,
) -> None:
    origen = _fuente(entorno, "nota.ogg", b"OggS")

    await entorno.outbound.send(
        chat_id=f"marta/{entorno.session_id}",
        kind=OutboundKind.AUDIO,
        sources=[origen],
        record_history=False,
    )

    (adj,) = _creado(entorno)["adjuntos"]
    assert adj["mime"].startswith("audio/")
    assert await entorno.historial.load_page("dev", "android", entorno.session_id, None, 10) == []


async def test_un_fichero_y_un_video(entorno: Entorno) -> None:
    pdf = _fuente(entorno, "informe.pdf", b"%PDF")
    mp4 = _fuente(entorno, "clip.mp4", b"ftyp")

    await entorno.outbound.send(
        chat_id=f"marta/{entorno.session_id}", kind=OutboundKind.FILE, sources=[pdf]
    )
    await entorno.outbound.send(
        chat_id=f"marta/{entorno.session_id}", kind=OutboundKind.VIDEO, sources=[mp4]
    )

    contenidos = [p["message"]["content"] for t, p in entorno.eventos if t == "message.created"]
    assert contenidos[0].startswith("@file informe.pdf (application/pdf) at ")
    assert contenidos[1].startswith("@video clip.mp4 (video/mp4) at ")
    assert "@caption" not in contenidos[0]


async def test_un_album_lleva_todas_las_fuentes(entorno: Entorno) -> None:
    a = _fuente(entorno, "a.jpg", b"jpg-a")
    b = _fuente(entorno, "b.jpg", b"jpg-b")

    await entorno.outbound.send(
        chat_id=f"marta/{entorno.session_id}",
        kind=OutboundKind.ALBUM,
        sources=[a, b],
        caption="las dos",
    )

    mensaje = _creado(entorno)
    assert [x["nombre"] for x in mensaje["adjuntos"]] == ["a.jpg", "b.jpg"]
    filas = [await entorno.ficheros.obtener(x["file_id"]) for x in mensaje["adjuntos"]]
    assert mensaje["content"] == (
        "@album (2 items):\n"
        f"@photo a.jpg (image/jpeg) at file:{filas[0].file_id}\n"  # type: ignore[union-attr]
        f"@photo b.jpg (image/jpeg) at file:{filas[1].file_id}\n"  # type: ignore[union-attr]
        "@caption: las dos"
    )


async def test_cada_envio_tiene_su_file_id_aunque_el_contenido_sea_el_mismo(
    entorno: Entorno,
) -> None:
    origen = _fuente(entorno, "a.png", b"igual")

    for _ in range(2):
        await entorno.outbound.send(
            chat_id=f"marta/{entorno.session_id}", kind=OutboundKind.PHOTO, sources=[origen]
        )

    ids = [
        p["message"]["adjuntos"][0]["file_id"] for t, p in entorno.eventos if t == "message.created"
    ]
    assert len(set(ids)) == 2


@pytest.mark.parametrize(
    ("kind", "kwargs", "error"),
    [
        (OutboundKind.TEXT, {"text": "  "}, ValueError),
        (OutboundKind.PHOTO, {}, ValueError),
        (OutboundKind.FILE, {"sources": []}, ValueError),
        (OutboundKind.ALBUM, {"sources": []}, ValueError),
        (OutboundKind.PHOTO, {"sources": ["a", "b"]}, ValueError),
        (OutboundKind.PHOTO, {"sources": ["no-existe.png"]}, FileNotFoundError),
        (OutboundKind.ALBUM, {"sources": ["no-existe.png"]}, FileNotFoundError),
    ],
)
async def test_precondiciones_del_contrato(
    entorno: Entorno, kind: OutboundKind, kwargs: dict[str, Any], error: type[Exception]
) -> None:
    kwargs = dict(kwargs)
    if "sources" in kwargs and len(kwargs["sources"]) == 2:
        kwargs["sources"] = [_fuente(entorno, "a.png", b"1"), _fuente(entorno, "b.png", b"2")]
    elif kwargs.get("sources") == ["no-existe.png"]:
        kwargs["sources"] = [entorno.tmp / "no-existe.png"]

    with pytest.raises(error):
        await entorno.outbound.send(chat_id=f"marta/{entorno.session_id}", kind=kind, **kwargs)

    assert entorno.eventos == []
