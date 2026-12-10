"""Media del canal gateway: ``POST /v1/sessions/{id}/messages`` multipart y ``GET /v1/files/{id}``.

Se prueba con la app real, un ``run_agent`` falso, ``SQLiteHistoryStore`` y registro de scopes
de verdad, y un workspace temporal. El transcriptor y ``process_photo`` son falsos (la
capacidad es de ``perception``; acá solo importa qué hace el canal con lo que devuelven).
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.ficheros import nombre_seguro
from inaki.channels.gateway.store import SqliteDispositivos
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.errors import TranscriptionError, TranscriptionFileTooLargeError
from inaki.shared.message import Role
from tests.channels.gateway.conftest import agente_falso, vincular_async
from tests.channels.gateway.test_turnos import MARTA, RegistroEspia, RunAgentFalso
from tests.conftest import FakeIdentityGate

LUIS = UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))
JPEG = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
OGG = b"OggS-fake-audio"


class TranscriptorFalso:
    def __init__(self, texto: str = "hola desde la voz", *, limite: int = 10_000_000) -> None:
        self.texto = texto
        self.limite = limite
        self.error: BaseException | None = None
        self.llamadas: list[tuple[bytes, str]] = []

    def check_size(self, size_bytes: int) -> None:
        if size_bytes > self.limite:
            raise TranscriptionFileTooLargeError(size_bytes, self.limite)

    async def execute(
        self, audio: bytes, mime_type: str, *, declared_size: int | None = None
    ) -> str:
        self.llamadas.append((audio, mime_type))
        self.check_size(declared_size or len(audio))
        if self.error is not None:
            raise self.error
        return self.texto


class FotoFalsa:
    """``process_photo`` falso: anota si el slot del scope estaba tomado cuando corrió."""

    def __init__(self, registro: RegistroEspia) -> None:
        self._registro = registro
        self.analisis = "Se ve un gato en una ventana."
        self.error: BaseException | None = None
        self.saltar = False
        self.llamadas: list[dict[str, Any]] = []
        self.slot_tomado: list[bool] = []

    async def execute(self, **kw: Any) -> SimpleNamespace:
        self.llamadas.append(kw)
        scope = ("dev", kw["channel"], kw["chat_id"])
        self.slot_tomado.append(scope in self._registro._busy)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            text_context=self.analisis, annotated_image=None, should_skip_run_agent=self.saltar
        )


@dataclass
class Entorno:
    app: Any
    http: httpx.AsyncClient
    store: SqliteDispositivos
    gate: FakeIdentityGate
    historial: SQLiteHistoryStore
    registro: RegistroEspia
    run_agent: RunAgentFalso
    transcriptor: TranscriptorFalso
    foto: FotoFalsa
    agente: SimpleNamespace
    workspace: Path
    eventos: list[tuple[str, dict[str, Any]]]
    headers: dict[str, str]
    h_luis: dict[str, str] = field(default_factory=dict)

    async def crear_sesion(self, headers: dict[str, str] | None = None) -> str:
        r = await self.http.post(
            "/v1/sessions", json={"agent_id": "dev"}, headers=headers or self.headers
        )
        assert r.status_code == 201, r.text
        return str(r.json()["sesion"]["session_id"])

    async def post(
        self,
        sid: str,
        *,
        data: dict[str, str] | None = None,
        files: list[tuple[str, tuple[str, bytes, str]]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        # Siempre multipart: los campos de texto van como partes sin nombre de fichero.
        partes: list[Any] = [(k, (None, v)) for k, v in (data or {}).items()] + list(files or [])
        return await self.http.post(
            f"/v1/sessions/{sid}/messages",
            files=partes,
            headers=headers or self.headers,
        )

    async def esperar(self) -> None:
        await self.app.state.turnos.esperar()

    def tipos(self) -> list[str]:
        return [t for t, _ in self.eventos]

    def payloads(self, tipo: str) -> list[dict[str, Any]]:
        return [p for t, p in self.eventos if t == tipo]

    async def filas(self, sid: str) -> list[tuple[Role, str]]:
        pagina = await self.historial.load_page("dev", "gateway", sid, None, 50)
        return [(m.role, m.content) for _, m in reversed(pagina)]

    async def fichero(self, file_id: str) -> Any:
        fila = await self.app.state.ficheros.obtener(file_id)
        assert fila is not None
        return fila


@pytest.fixture
async def entorno(
    tmp_path: Path, fake_identity_gate: FakeIdentityGate, historial: SQLiteHistoryStore
) -> AsyncIterator[Entorno]:
    registro = RegistroEspia()
    run_agent = RunAgentFalso(historial=historial)
    transcriptor = TranscriptorFalso()
    foto = FotoFalsa(registro)
    workspace = tmp_path / "ws"
    agente = agente_falso(
        "dev",
        historial,
        run_agent=run_agent,
        scope_registry=registro,
        history=ConversationHistory(historial, "dev"),
        workspace=workspace,
        transcribe_audio=transcriptor,
        process_photo=foto,
    )
    store = SqliteDispositivos(tmp_path / "gateway.db")
    app = create_app(
        store=store,
        identity_gate=fake_identity_gate,
        agentes={"dev": agente},  # type: ignore[dict-item]
        rate_limit_per_minute=10000,
        max_upload_mb=1,
    )
    eventos: list[tuple[str, dict[str, Any]]] = []
    hub = app.state.hub
    original = hub.publicar

    async def espiar(usuario_id: str, tipo: str, payload: dict[str, Any], durable: bool = False):
        eventos.append((tipo, payload))
        return await original(usuario_id, tipo, payload, durable)

    hub.publicar = espiar
    headers = await vincular_async(store, fake_identity_gate, MARTA, "dev-m", "tok-marta")
    h_luis = await vincular_async(store, fake_identity_gate, LUIS, "dev-l", "tok-luis")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as http:
        yield Entorno(
            app,
            http,
            store,
            fake_identity_gate,
            historial,
            registro,
            run_agent,
            transcriptor,
            foto,
            agente,
            workspace,
            eventos,
            headers,
            h_luis,
        )
        await app.state.turnos.drenar(1.0)


# --- texto por multipart y compatibilidad JSON ---------------------------------------


async def test_multipart_solo_texto_corre_el_turno_como_el_json(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(sid, data={"texto": "hola"})
    await entorno.esperar()

    assert r.status_code == 202
    assert r.json() == {"estado": "iniciado"}
    assert entorno.run_agent.llamadas[0]["user_input"] == "hola"


async def test_el_json_con_texto_sigue_funcionando(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.http.post(
        f"/v1/sessions/{sid}/messages", json={"texto": "hola json"}, headers=entorno.headers
    )
    await entorno.esperar()

    assert r.status_code == 202
    assert entorno.run_agent.llamadas[0]["user_input"] == "hola json"


async def test_sin_texto_ni_ficheros_ni_voz_es_422(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(sid, data={"texto": "   "})

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert entorno.run_agent.llamadas == []


async def test_voz_junto_con_ficheros_es_422(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(
        sid,
        files=[
            ("voz", ("n.ogg", OGG, "audio/ogg")),
            ("files", ("a.pdf", b"%PDF", "application/pdf")),
        ],
    )

    assert r.status_code == 422
    assert entorno.run_agent.llamadas == []


# --- voz -----------------------------------------------------------------------------


async def test_voz_transcripta_corre_el_turno_con_el_bloque_audio(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(sid, files=[("voz", ("nota.ogg", OGG, "audio/ogg"))])
    await entorno.esperar()

    assert r.status_code == 202
    cuerpo = r.json()
    assert cuerpo["estado"] == "iniciado"
    (adj,) = cuerpo["adjuntos"]
    fila = await entorno.fichero(adj["file_id"])
    assert entorno.transcriptor.llamadas == [(OGG, "audio/ogg")]
    esperado = f"@audio nota.ogg (audio/ogg) at {fila.ruta}\n@transcription: hola desde la voz"
    assert entorno.run_agent.llamadas[0]["user_input"] == esperado
    assert Path(fila.ruta).read_bytes() == OGG


async def test_voz_con_texto_lo_lleva_de_caption(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    await entorno.post(
        sid, data={"texto": "escuchá esto"}, files=[("voz", ("nota.ogg", OGG, "audio/ogg"))]
    )
    await entorno.esperar()

    assert entorno.run_agent.llamadas[0]["user_input"].endswith("@caption: escuchá esto")


@pytest.mark.parametrize(
    ("variante", "aviso"),
    [
        ("error", "transcripcion_fallida"),
        ("grande", "audio_demasiado_grande"),
        ("deshabilitada", "voz_deshabilitada"),
    ],
)
async def test_voz_que_no_se_transcribe_deja_el_bloque_audio_sin_turno(
    entorno: Entorno, variante: str, aviso: str
) -> None:
    if variante == "error":
        entorno.transcriptor.error = TranscriptionError("clave-secreta-123")
    elif variante == "grande":
        entorno.transcriptor.limite = 3
    else:
        entorno.agente.transcribe_audio = None
    sid = await entorno.crear_sesion()
    entorno.eventos.clear()

    r = await entorno.post(sid, files=[("voz", ("nota.ogg", OGG, "audio/ogg"))])
    await entorno.esperar()

    assert r.status_code == 202
    cuerpo = r.json()
    assert cuerpo["estado"] == "depositado"
    assert cuerpo["aviso"] == aviso
    assert "clave-secreta-123" not in r.text
    (adj,) = cuerpo["adjuntos"]
    fila = await entorno.fichero(adj["file_id"])
    # Persistencia simétrica: el bloque @audio queda aunque no haya transcripción.
    assert await entorno.filas(sid) == [(Role.USER, f"@audio nota.ogg (audio/ogg) at {fila.ruta}")]
    assert entorno.run_agent.llamadas == []
    assert entorno.tipos() == ["message.created"]


# --- fotos ---------------------------------------------------------------------------


async def test_foto_toma_el_slot_antes_de_analizar_y_corre_el_turno_derivado_del_historial(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    entorno.eventos.clear()

    r = await entorno.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])
    await entorno.esperar()

    assert r.status_code == 202
    assert r.json()["estado"] == "iniciado"
    fila = await entorno.fichero(r.json()["adjuntos"][0]["file_id"])
    assert entorno.foto.slot_tomado == [True]
    (llamada,) = entorno.foto.llamadas
    assert llamada["image_bytes"] == JPEG
    assert llamada["chat_type"] == "private"
    assert llamada["analysis_only"] is False
    assert llamada["channel"] == "gateway" and llamada["chat_id"] == sid
    # El bloque persistido lleva el análisis (el mismo history_id, sin segunda fila).
    filas = await entorno.filas(sid)
    assert filas[0] == (
        Role.USER,
        f"@photo gato.jpg (image/jpeg) at {fila.ruta}\n@analysis: Se ve un gato en una ventana.",
    )
    assert len([f for f in filas if f[0] is Role.USER]) == 1
    # Turno derivado del historial, no con el texto en la mano.
    assert entorno.run_agent.llamadas[0]["user_input"] is None
    assert entorno.tipos() == [
        "message.created",
        "turn.started",
        "message.created",
        "turn.finished",
    ]
    usuario = entorno.payloads("message.created")[0]["message"]
    assert usuario["role"] == "user" and usuario["id"] is not None


async def test_foto_con_caption_pide_solo_analisis_y_lo_conserva_al_final(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(
        sid,
        data={"texto": "¿qué es?"},
        files=[("files", ("gato.jpg", JPEG, "image/jpeg"))],
    )
    await entorno.esperar()

    fila = await entorno.fichero(r.json()["adjuntos"][0]["file_id"])
    assert entorno.foto.llamadas[0]["analysis_only"] is True
    (_, contenido) = (await entorno.filas(sid))[0]
    assert contenido == (
        f"@photo gato.jpg (image/jpeg) at {fila.ruta}\n"
        "@analysis: Se ve un gato en una ventana.\n@caption: ¿qué es?"
    )


async def test_foto_con_el_scope_ocupado_se_persiste_y_el_analisis_va_como_delta(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    assert await entorno.registro.try_mark_busy(("dev", "gateway", sid))
    entorno.eventos.clear()

    r = await entorno.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])
    await entorno.esperar()

    assert r.status_code == 202
    assert r.json()["estado"] == "encolado"
    fila = await entorno.fichero(r.json()["adjuntos"][0]["file_id"])
    # El análisis corre igual (el turno vivo lo necesita), pero sin tomar el slot propio.
    assert len(entorno.foto.llamadas) == 1
    assert not entorno.app.state.turnos.trabajando("dev", sid)
    assert entorno.run_agent.llamadas == []
    usuario = [c for r_, c in await entorno.filas(sid) if r_ is Role.USER]
    # El placeholder queda como está (el turno vivo ya lo drena) y el análisis es una fila nueva
    # que REFERENCIA la foto: nunca se repite el bloque completo.
    assert usuario == [
        f"@photo gato.jpg (image/jpeg) at {fila.ruta}",
        f"@analysis (for {fila.ruta}): Se ve un gato en una ventana.",
    ]
    assert entorno.tipos() == ["message.created", "inflight.ack"]
    # El scope sigue siendo del turno que ya lo tenía.
    assert not await entorno.registro.try_mark_busy(("dev", "gateway", sid))


async def test_foto_sin_process_photo_persiste_el_bloque_plano_y_corre_el_turno(
    entorno: Entorno,
) -> None:
    entorno.agente.process_photo = None
    sid = await entorno.crear_sesion()

    r = await entorno.post(
        sid, data={"texto": "mirá"}, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))]
    )
    await entorno.esperar()

    fila = await entorno.fichero(r.json()["adjuntos"][0]["file_id"])
    assert entorno.run_agent.llamadas[0]["user_input"] == (
        f"@photo gato.jpg (image/jpeg) at {fila.ruta}\n@caption: mirá"
    )
    assert entorno.foto.llamadas == []


async def test_si_el_analisis_falla_el_turno_no_corre_y_se_cuenta_el_fallo(
    entorno: Entorno,
) -> None:
    entorno.foto.error = RuntimeError("clave-secreta-123")
    sid = await entorno.crear_sesion()
    entorno.eventos.clear()

    r = await entorno.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])
    await entorno.esperar()

    assert r.status_code == 202
    assert entorno.run_agent.llamadas == []
    assert entorno.payloads("turn.failed") == [{"session_id": sid, "error_clase": "exception"}]
    assert "clave-secreta-123" not in str(entorno.eventos)
    # El scope quedó libre: el próximo mensaje corre normalmente.
    assert await entorno.registro.try_mark_busy(("dev", "gateway", sid))


async def test_foto_con_la_vision_apagada_deja_el_bloque_sin_turno(entorno: Entorno) -> None:
    entorno.foto.saltar = True
    sid = await entorno.crear_sesion()

    r = await entorno.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])
    await entorno.esperar()

    assert r.status_code == 202
    assert entorno.run_agent.llamadas == []
    assert len(await entorno.filas(sid)) == 1


async def test_album_de_fotos_persiste_un_bloque_album_y_corre_turno_derivado(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(
        sid,
        data={"texto": "mis fotos"},
        files=[
            ("files", ("a.jpg", JPEG, "image/jpeg")),
            ("files", ("b.png", b"\x89PNG-fake", "image/png")),
        ],
    )
    await entorno.esperar()

    assert r.status_code == 202
    a, b = [await entorno.fichero(x["file_id"]) for x in r.json()["adjuntos"]]
    esperado = (
        "@album (2 items):\n"
        f"@photo a.jpg (image/jpeg) at {a.ruta}\n"
        f"@photo b.png (image/png) at {b.ruta}\n"
        "@caption: mis fotos"
    )
    assert await entorno.filas(sid) == [(Role.USER, esperado), (Role.ASSISTANT, "hola humano")]
    assert entorno.run_agent.llamadas[0]["user_input"] is None
    assert entorno.foto.llamadas == []  # como Telegram: los álbumes no se analizan


async def test_album_con_el_scope_ocupado_solo_se_persiste(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    assert await entorno.registro.try_mark_busy(("dev", "gateway", sid))
    entorno.eventos.clear()

    r = await entorno.post(
        sid,
        files=[
            ("files", ("a.jpg", JPEG, "image/jpeg")),
            ("files[]", ("b.jpg", JPEG, "image/jpeg")),
        ],
    )
    await entorno.esperar()

    assert r.json()["estado"] == "encolado"
    assert entorno.run_agent.llamadas == []
    assert len(await entorno.filas(sid)) == 1
    assert entorno.tipos() == ["message.created", "inflight.ack"]


# --- otros ficheros ------------------------------------------------------------------


async def test_fichero_con_caption_corre_el_turno_con_el_bloque_file(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(
        sid,
        data={"texto": "resumime esto"},
        files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))],
    )
    await entorno.esperar()

    fila = await entorno.fichero(r.json()["adjuntos"][0]["file_id"])
    assert entorno.run_agent.llamadas[0]["user_input"] == (
        f"@file informe.pdf (application/pdf) at {fila.ruta}\n@caption: resumime esto"
    )


async def test_fichero_sin_caption_es_un_deposito_sin_turno(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    await entorno.esperar()

    assert r.json()["estado"] == "depositado"
    fila = await entorno.fichero(r.json()["adjuntos"][0]["file_id"])
    assert await entorno.filas(sid) == [
        (Role.USER, f"@file informe.pdf (application/pdf) at {fila.ruta}")
    ]
    assert entorno.run_agent.llamadas == []


async def test_un_video_es_un_bloque_video(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    await entorno.post(
        sid, data={"texto": "mirá"}, files=[("files", ("clip.mp4", b"\x00\x00ftyp", "video/mp4"))]
    )
    await entorno.esperar()

    assert entorno.run_agent.llamadas[0]["user_input"].startswith("@video clip.mp4 (video/mp4) at ")


# --- almacenamiento ------------------------------------------------------------------


async def test_el_fichero_se_guarda_por_sha256_en_el_workspace_y_en_la_tabla(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(sid, files=[("files", ("informe.PDF", b"%PDF-1.4", "application/pdf"))])
    await entorno.esperar()

    adj = r.json()["adjuntos"][0]
    sha = hashlib.sha256(b"%PDF-1.4").hexdigest()
    fila = await entorno.fichero(adj["file_id"])
    assert fila.ruta == str((entorno.workspace / "gateway" / f"{sha}.pdf").resolve())
    assert fila.sha256 == sha
    assert (fila.usuario_id, fila.session_id, fila.agent_id) == ("marta", sid, "dev")
    assert (fila.nombre, fila.mime, fila.tamano) == ("informe.PDF", "application/pdf", 8)
    assert adj == {
        "file_id": adj["file_id"],
        "nombre": "informe.PDF",
        "mime": "application/pdf",
        "tamano": 8,
    }
    assert len(adj["file_id"]) >= 24  # impredecible, no el sha ni un contador


async def test_el_nombre_del_cliente_nunca_decide_la_ruta_en_disco(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.post(
        sid,
        data={"texto": "x"},
        files=[("files", ('../../etc/pass wd"\r\n.sh', b"data", "text/plain"))],
    )
    await entorno.esperar()

    fila = await entorno.fichero(r.json()["adjuntos"][0]["file_id"])
    ruta = Path(fila.ruta)
    assert ruta.parent == (entorno.workspace / "gateway").resolve()
    assert ruta.name == f"{hashlib.sha256(b'data').hexdigest()}.sh"
    assert "/" not in fila.nombre and "\\" not in fila.nombre
    assert '"' not in fila.nombre and "\r" not in fila.nombre and "\n" not in fila.nombre
    assert not fila.nombre.startswith(".")


@pytest.mark.parametrize(
    ("crudo", "esperado"),
    [
        ("informe.pdf", "informe.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\x\\foto.jpg", "foto.jpg"),
        ("..", "fichero"),
        ("", "fichero"),
        (None, "fichero"),
        ("   .oculto  ", "oculto"),
        ("a\x00b\x1f.txt", "ab.txt"),
        ('co"mi"llas.txt', "comillas.txt"),
        ("x" * 300 + ".txt", ("x" * 120)),
    ],
)
def test_nombre_seguro(crudo: str | None, esperado: str) -> None:
    resultado = nombre_seguro(crudo)
    assert resultado == esperado or (len(esperado) == 120 and resultado.startswith(esperado[:100]))
    assert len(resultado) <= 120


# --- límite de subida ----------------------------------------------------------------


async def test_un_content_length_sobre_el_limite_se_rechaza_con_413_sin_leer_el_cuerpo(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    grande = b"0" * (1024 * 1024 + 10)

    r = await entorno.post(
        sid, files=[("files", ("grande.bin", grande, "application/octet-stream"))]
    )

    assert r.status_code == 413
    assert r.json()["error"] == "adjunto_demasiado_grande"
    assert not (entorno.workspace / "gateway").exists()
    assert entorno.run_agent.llamadas == []


async def test_un_cliente_que_miente_o_no_declara_el_tamano_se_corta_al_leer(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    leidos = 0
    trozo = b"\x00" * (100 * 1024)

    async def cuerpo() -> AsyncIterator[bytes]:
        nonlocal leidos
        yield (
            b'--LIMITE\r\nContent-Disposition: form-data; name="files"; filename="a.bin"\r\n'
            b"Content-Type: application/octet-stream\r\n\r\n"
        )
        for _ in range(200):  # 20 MB si se leyera todo
            leidos += 1
            yield trozo

    r = await entorno.http.post(
        f"/v1/sessions/{sid}/messages",
        content=cuerpo(),
        headers={**entorno.headers, "Content-Type": "multipart/form-data; boundary=LIMITE"},
    )

    assert r.status_code == 413
    assert r.json()["error"] == "adjunto_demasiado_grande"
    assert leidos < 20  # cortó cerca del megabyte, no leyó los 20 MB
    assert entorno.run_agent.llamadas == []


async def test_un_json_enorme_tambien_es_413(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.http.post(
        f"/v1/sessions/{sid}/messages",
        content=b'{"texto": "' + b"a" * (2 * 1024 * 1024) + b'"}',
        headers={**entorno.headers, "Content-Type": "application/json"},
    )

    assert r.status_code == 413


# --- descarga ------------------------------------------------------------------------


async def test_el_dueno_descarga_su_fichero(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    r = await entorno.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    file_id = r.json()["adjuntos"][0]["file_id"]

    d = await entorno.http.get(f"/v1/files/{file_id}", headers=entorno.headers)

    assert d.status_code == 200
    assert d.content == b"%PDF-1.4"
    assert d.headers["content-type"].startswith("application/pdf")
    assert d.headers["content-disposition"].startswith("attachment")
    assert "informe.pdf" in d.headers["content-disposition"]
    assert d.headers["x-content-type-options"] == "nosniff"


async def test_las_imagenes_se_sirven_inline(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    r = await entorno.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])

    d = await entorno.http.get(
        f"/v1/files/{r.json()['adjuntos'][0]['file_id']}", headers=entorno.headers
    )

    assert d.headers["content-disposition"].startswith("inline")


async def test_el_fichero_de_otro_usuario_o_inexistente_es_404(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    r = await entorno.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    file_id = r.json()["adjuntos"][0]["file_id"]

    for destino, cabecera in (
        (file_id, entorno.h_luis),
        ("no-existe", entorno.headers),
    ):
        d = await entorno.http.get(f"/v1/files/{destino}", headers=cabecera)
        assert d.status_code == 404
        assert d.json()["error"] == "fichero_no_encontrado"


async def test_la_descarga_exige_bearer(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    r = await entorno.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])

    d = await entorno.http.get(f"/v1/files/{r.json()['adjuntos'][0]['file_id']}")

    assert d.status_code == 401


async def test_si_el_fichero_ya_no_esta_en_disco_es_404(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    r = await entorno.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    fila = await entorno.fichero(r.json()["adjuntos"][0]["file_id"])
    Path(fila.ruta).unlink()

    d = await entorno.http.get(f"/v1/files/{fila.file_id}", headers=entorno.headers)

    assert d.status_code == 404


# --- historial ----------------------------------------------------------------------


async def test_el_historial_expone_los_adjuntos_de_cada_fila(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    # Sin caption es un depósito: la fila queda en el historial (el run_agent falso no persiste).
    r = await entorno.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    await entorno.esperar()
    adj = r.json()["adjuntos"][0]

    h = await entorno.http.get(f"/v1/sessions/{sid}/messages", headers=entorno.headers)

    mensajes = h.json()["mensajes"]
    con = [m for m in mensajes if m.get("adjuntos")]
    assert [m["adjuntos"] for m in con] == [[adj]]
    assert con[0]["role"] == "user"
    assert "@file informe.pdf" in con[0]["content"]  # el contenido crudo sigue ahí
    sin = [m for m in mensajes if not m.get("adjuntos")]
    assert all("adjuntos" not in m for m in sin)


# --- hallazgos del verificador de T13 ---------------------------------------------


async def test_un_multipart_malformado_es_422_con_error_estable(entorno: Entorno) -> None:
    """``python-multipart`` lanza su propio ``MultipartParseError``, que no es el
    ``MultiPartException`` de starlette: sin capturarlo salía un 500 genérico."""
    sid = await entorno.crear_sesion()

    r = await entorno.http.post(
        f"/v1/sessions/{sid}/messages",
        content=b"garbage-not-multipart",
        headers={**entorno.headers, "Content-Type": "multipart/form-data; boundary=xyz"},
    )

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"


async def test_un_svg_no_se_sirve_inline(entorno: Entorno) -> None:
    """Un SVG puede llevar script: si la app lo abre en un WebView, inline es XSS."""
    sid = await entorno.crear_sesion()
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'
    r = await entorno.post(
        sid, data={"texto": "mirá"}, files=[("files", ("p.svg", svg, "image/svg+xml"))]
    )

    d = await entorno.http.get(
        f"/v1/files/{r.json()['adjuntos'][0]['file_id']}", headers=entorno.headers
    )

    assert d.headers["content-disposition"].startswith("attachment")
    assert "sandbox" in d.headers["content-security-policy"]
