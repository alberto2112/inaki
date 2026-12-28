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
from inaki.channels.gateway.files import safe_name
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.errors import TranscriptionError, TranscriptionFileTooLargeError
from inaki.shared.message import Role
from tests.channels.gateway.conftest import fake_agent, link_async
from tests.channels.gateway.test_turns import MARTA, SpyRegistry, FakeRunAgent
from tests.conftest import FakeIdentityGate

LUIS = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
JPEG = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
OGG = b"OggS-fake-audio"


class FakeTranscriber:
    def __init__(self, text: str = "hola desde la voz", *, limit: int = 10_000_000) -> None:
        self.text = text
        self.limit = limit
        self.error: BaseException | None = None
        self.calls: list[tuple[bytes, str]] = []

    def check_size(self, size_bytes: int) -> None:
        if size_bytes > self.limit:
            raise TranscriptionFileTooLargeError(size_bytes, self.limit)

    async def execute(
        self, audio: bytes, mime_type: str, *, declared_size: int | None = None
    ) -> str:
        self.calls.append((audio, mime_type))
        self.check_size(declared_size or len(audio))
        if self.error is not None:
            raise self.error
        return self.text


class FakePhoto:
    """``process_photo`` falso: anota si el slot del scope estaba tomado cuando corrió."""

    def __init__(self, registry: SpyRegistry) -> None:
        self._registry = registry
        self.analysis = "Se ve un gato en una ventana."
        self.error: BaseException | None = None
        self.skip = False
        self.calls: list[dict[str, Any]] = []
        self.slot_taken: list[bool] = []

    async def execute(self, **kw: Any) -> SimpleNamespace:
        self.calls.append(kw)
        scope = ("dev", kw["channel"], kw["chat_id"])
        self.slot_taken.append(scope in self._registry._busy)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            text_context=self.analysis, annotated_image=None, should_skip_run_agent=self.skip
        )


@dataclass
class Env:
    app: Any
    http: httpx.AsyncClient
    store: SqliteDevices
    gate: FakeIdentityGate
    history: SQLiteHistoryStore
    registry: SpyRegistry
    run_agent: FakeRunAgent
    transcriber: FakeTranscriber
    photo: FakePhoto
    agent: SimpleNamespace
    workspace: Path
    events: list[tuple[str, dict[str, Any]]]
    headers: dict[str, str]
    h_luis: dict[str, str] = field(default_factory=dict)

    async def create_session(self, headers: dict[str, str] | None = None) -> str:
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
        parts: list[Any] = [(k, (None, v)) for k, v in (data or {}).items()] + list(files or [])
        return await self.http.post(
            f"/v1/sessions/{sid}/messages",
            files=parts,
            headers=headers or self.headers,
        )

    async def wait_for(self) -> None:
        await self.app.state.turns.wait_for()

    def kinds(self) -> list[str]:
        return [t for t, _ in self.events]

    def payloads(self, kind: str) -> list[dict[str, Any]]:
        return [p for t, p in self.events if t == kind]

    async def rows(self, sid: str) -> list[tuple[Role, str]]:
        page = await self.history.load_page("dev", "gateway", sid, None, 50)
        return [(m.role, m.content) for _, m in reversed(page)]

    async def file(self, file_id: str) -> Any:
        row = await self.app.state.files.get(file_id)
        assert row is not None
        return row


@pytest.fixture
async def env(
    tmp_path: Path, fake_identity_gate: FakeIdentityGate, history: SQLiteHistoryStore
) -> AsyncIterator[Env]:
    registry = SpyRegistry()
    run_agent = FakeRunAgent(history=history)
    transcriber = FakeTranscriber()
    photo = FakePhoto(registry)
    workspace = tmp_path / "ws"
    agent = fake_agent(
        "dev",
        history,
        run_agent=run_agent,
        scope_registry=registry,
        history=ConversationHistory(history, "dev"),
        workspace=workspace,
        transcribe_audio=transcriber,
        process_photo=photo,
    )
    store = SqliteDevices(tmp_path / "gateway.db")
    app = create_app(
        store=store,
        identity_gate=fake_identity_gate,
        agents={"dev": agent},  # type: ignore[dict-item]
        rate_limit_per_minute=10000,
        max_upload_mb=1,
    )
    events: list[tuple[str, dict[str, Any]]] = []
    hub = app.state.hub
    original = hub.publish

    async def spy_on(user_id: str, kind: str, payload: dict[str, Any], durable: bool = False):
        events.append((kind, payload))
        return await original(user_id, kind, payload, durable)

    hub.publish = spy_on
    headers = await link_async(store, fake_identity_gate, MARTA, "dev-m", "tok-marta")
    h_luis = await link_async(store, fake_identity_gate, LUIS, "dev-l", "tok-luis")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as http:
        yield Env(
            app,
            http,
            store,
            fake_identity_gate,
            history,
            registry,
            run_agent,
            transcriber,
            photo,
            agent,
            workspace,
            events,
            headers,
            h_luis,
        )
        await app.state.turns.drain(1.0)


# --- texto por multipart y compatibilidad JSON ---------------------------------------


async def test_text_only_multipart_runs_turn_like_json(env: Env) -> None:
    sid = await env.create_session()

    r = await env.post(sid, data={"texto": "hola"})
    await env.wait_for()

    assert r.status_code == 202
    assert r.json() == {"estado": "iniciado"}
    assert env.run_agent.calls[0]["user_input"] == "hola"


async def test_json_with_text_still_works(env: Env) -> None:
    sid = await env.create_session()

    r = await env.http.post(
        f"/v1/sessions/{sid}/messages", json={"texto": "hola json"}, headers=env.headers
    )
    await env.wait_for()

    assert r.status_code == 202
    assert env.run_agent.calls[0]["user_input"] == "hola json"


async def test_without_text_files_or_voice_is_422(env: Env) -> None:
    sid = await env.create_session()

    r = await env.post(sid, data={"texto": "   "})

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert env.run_agent.calls == []


async def test_voice_together_with_files_is_422(env: Env) -> None:
    sid = await env.create_session()

    r = await env.post(
        sid,
        files=[
            ("voz", ("n.ogg", OGG, "audio/ogg")),
            ("files", ("a.pdf", b"%PDF", "application/pdf")),
        ],
    )

    assert r.status_code == 422
    assert env.run_agent.calls == []


# --- voz -----------------------------------------------------------------------------


async def test_transcribed_voice_runs_turn_with_audio_block(env: Env) -> None:
    sid = await env.create_session()

    r = await env.post(sid, files=[("voz", ("nota.ogg", OGG, "audio/ogg"))])
    await env.wait_for()

    assert r.status_code == 202
    body = r.json()
    assert body["estado"] == "iniciado"
    (attachment,) = body["adjuntos"]
    row = await env.file(attachment["file_id"])
    assert env.transcriber.calls == [(OGG, "audio/ogg")]
    expected = f"@audio nota.ogg (audio/ogg) at {row.path}\n@transcription: hola desde la voz"
    assert env.run_agent.calls[0]["user_input"] == expected
    assert (await env.rows(sid))[0] == (Role.USER, expected)
    assert Path(row.path).read_bytes() == OGG


async def test_voice_with_text_carries_it_as_caption(env: Env) -> None:
    sid = await env.create_session()

    await env.post(
        sid, data={"texto": "escuchá esto"}, files=[("voz", ("nota.ogg", OGG, "audio/ogg"))]
    )
    await env.wait_for()

    assert env.run_agent.calls[0]["user_input"].endswith("@caption: escuchá esto")


@pytest.mark.parametrize(
    ("variant", "warning"),
    [
        ("error", "transcripcion_fallida"),
        ("grande", "audio_demasiado_grande"),
        ("deshabilitada", "voz_deshabilitada"),
    ],
)
async def test_voice_that_is_not_transcribed_leaves_audio_block_without_turn(
    env: Env, variant: str, warning: str
) -> None:
    if variant == "error":
        env.transcriber.error = TranscriptionError("clave-secreta-123")
    elif variant == "grande":
        env.transcriber.limit = 3
    else:
        env.agent.transcribe_audio = None
    sid = await env.create_session()
    env.events.clear()

    r = await env.post(sid, files=[("voz", ("nota.ogg", OGG, "audio/ogg"))])
    await env.wait_for()

    assert r.status_code == 202
    body = r.json()
    assert body["estado"] == "depositado"
    assert body["aviso"] == warning
    assert "clave-secreta-123" not in r.text
    (attachment,) = body["adjuntos"]
    row = await env.file(attachment["file_id"])
    # Persistencia simétrica: el bloque @audio queda aunque no haya transcripción.
    assert await env.rows(sid) == [(Role.USER, f"@audio nota.ogg (audio/ogg) at {row.path}")]
    assert env.run_agent.calls == []
    assert env.kinds() == ["message.created", "session.updated"]


# --- fotos ---------------------------------------------------------------------------


async def test_photo_takes_slot_before_analyzing_and_runs_turn_derived_from_history(
    env: Env,
) -> None:
    sid = await env.create_session()
    env.events.clear()

    r = await env.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])
    await env.wait_for()

    assert r.status_code == 202
    assert r.json()["estado"] == "iniciado"
    row = await env.file(r.json()["adjuntos"][0]["file_id"])
    assert env.photo.slot_taken == [True]
    (call,) = env.photo.calls
    assert call["image_bytes"] == JPEG
    assert call["chat_type"] == "private"
    assert call["analysis_only"] is False
    assert call["channel"] == "gateway" and call["chat_id"] == sid
    # El bloque persistido lleva el análisis (el mismo history_id, sin segunda fila).
    rows = await env.rows(sid)
    assert rows[0] == (
        Role.USER,
        f"@photo gato.jpg (image/jpeg) at {row.path}\n@analysis: Se ve un gato en una ventana.",
    )
    assert len([f for f in rows if f[0] is Role.USER]) == 1
    # Turno derivado del historial, no con el texto en la mano.
    assert env.run_agent.calls[0]["user_input"] is None
    assert env.kinds() == [
        "message.created",
        "session.updated",
        "turn.started",
        "message.created",
        "session.updated",
        "turn.finished",
    ]
    user = env.payloads("message.created")[0]["message"]
    assert user["role"] == "user" and user["id"] is not None


async def test_photo_with_caption_requests_only_analysis_and_keeps_it_at_end(
    env: Env,
) -> None:
    sid = await env.create_session()

    r = await env.post(
        sid,
        data={"texto": "¿qué es?"},
        files=[("files", ("gato.jpg", JPEG, "image/jpeg"))],
    )
    await env.wait_for()

    row = await env.file(r.json()["adjuntos"][0]["file_id"])
    assert env.photo.calls[0]["analysis_only"] is True
    (_, content) = (await env.rows(sid))[0]
    assert content == (
        f"@photo gato.jpg (image/jpeg) at {row.path}\n"
        "@analysis: Se ve un gato en una ventana.\n@caption: ¿qué es?"
    )


async def _post_photo_while_busy(env: Env) -> tuple[str, dict[str, Any]]:
    sid = await env.create_session()
    assert await env.registry.try_mark_busy(("dev", "gateway", sid))
    env.events.clear()
    r = await env.post(
        sid,
        data={"client_message_id": "c-photo"},
        files=[("files", ("gato.jpg", JPEG, "image/jpeg"))],
    )
    assert r.status_code == 202
    assert r.json()["estado"] == "encolado"
    return sid, r.json()


async def test_photo_with_busy_scope_waits_in_the_queue_with_its_analysis(env: Env) -> None:
    sid, sent = await _post_photo_while_busy(env)
    await env.wait_for()

    row = await env.file(sent["adjuntos"][0]["file_id"])
    # El análisis corre igual (el turno vivo lo necesita), pero sin tomar el slot propio.
    assert len(env.photo.calls) == 1
    assert not env.app.state.turns.working("dev", sid)
    assert env.run_agent.calls == []
    # Nadie la leyó todavía: el análisis completa la misma fila.
    assert await env.rows(sid) == [
        (
            Role.USER,
            f"@photo gato.jpg (image/jpeg) at {row.path}\n@analysis: Se ve un gato en una ventana.",
        )
    ]
    assert env.kinds() == ["message.created", "session.updated", "inflight.ack"]
    # El scope sigue siendo del turno que ya lo tenía.
    assert not await env.registry.try_mark_busy(("dev", "gateway", sid))


async def test_photo_read_before_its_analysis_gets_it_as_a_new_row(env: Env) -> None:
    process = env.photo.execute

    async def read_first(**kw: Any) -> SimpleNamespace:
        await env.history.load_user_messages_since("dev", 0, "gateway", kw["chat_id"])
        return await process(**kw)

    env.photo.execute = read_first  # type: ignore[method-assign]
    sid, sent = await _post_photo_while_busy(env)
    await env.wait_for()

    row = await env.file(sent["adjuntos"][0]["file_id"])
    # La fila nueva REFERENCIA la foto: nunca se repite el bloque completo.
    assert await env.rows(sid) == [
        (Role.USER, f"@photo gato.jpg (image/jpeg) at {row.path}"),
        (Role.USER, f"@analysis (for {row.path}): Se ve un gato en una ventana."),
    ]


async def test_photo_withdrawn_during_its_analysis_leaves_nothing_behind(env: Env) -> None:
    process = env.photo.execute

    async def withdraw_first(**kw: Any) -> SimpleNamespace:
        r = await env.http.post(
            f"/v1/sessions/{kw['chat_id']}/messages/withdraw",
            json={"client_message_ids": ["c-photo"]},
            headers=env.headers,
        )
        assert r.status_code == 200
        return await process(**kw)

    env.photo.execute = withdraw_first  # type: ignore[method-assign]
    sid, sent = await _post_photo_while_busy(env)
    await env.wait_for()

    assert await env.rows(sid) == []
    assert await env.app.state.files.get(sent["adjuntos"][0]["file_id"]) is None


async def test_photo_without_process_photo_persists_plain_block_and_runs_turn(
    env: Env,
) -> None:
    env.agent.process_photo = None
    sid = await env.create_session()

    r = await env.post(
        sid, data={"texto": "mirá"}, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))]
    )
    await env.wait_for()

    row = await env.file(r.json()["adjuntos"][0]["file_id"])
    assert env.run_agent.calls[0]["user_input"] == (
        f"@photo gato.jpg (image/jpeg) at {row.path}\n@caption: mirá"
    )
    assert env.photo.calls == []


async def test_if_analysis_fails_turn_does_not_run_and_failure_is_counted(
    env: Env,
) -> None:
    env.photo.error = RuntimeError("clave-secreta-123")
    sid = await env.create_session()
    env.events.clear()

    r = await env.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])
    await env.wait_for()

    assert r.status_code == 202
    assert env.run_agent.calls == []
    assert env.payloads("turn.failed") == [{"session_id": sid, "error_clase": "exception"}]
    assert "clave-secreta-123" not in str(env.events)
    # El scope quedó libre: el próximo mensaje corre normalmente.
    assert await env.registry.try_mark_busy(("dev", "gateway", sid))


async def test_photo_with_vision_off_leaves_block_without_turn(env: Env) -> None:
    env.photo.skip = True
    sid = await env.create_session()

    r = await env.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])
    await env.wait_for()

    assert r.status_code == 202
    assert env.run_agent.calls == []
    assert len(await env.rows(sid)) == 1


async def test_photo_album_persists_album_block_and_runs_derived_turn(
    env: Env,
) -> None:
    sid = await env.create_session()

    r = await env.post(
        sid,
        data={"texto": "mis fotos"},
        files=[
            ("files", ("a.jpg", JPEG, "image/jpeg")),
            ("files", ("b.png", b"\x89PNG-fake", "image/png")),
        ],
    )
    await env.wait_for()

    assert r.status_code == 202
    a, b = [await env.file(x["file_id"]) for x in r.json()["adjuntos"]]
    expected = (
        "@album (2 items):\n"
        f"@photo a.jpg (image/jpeg) at {a.path}\n"
        f"@photo b.png (image/png) at {b.path}\n"
        "@caption: mis fotos"
    )
    assert await env.rows(sid) == [(Role.USER, expected), (Role.ASSISTANT, "hola humano")]
    assert env.run_agent.calls[0]["user_input"] is None
    assert env.photo.calls == []  # como Telegram: los álbumes no se analizan


async def test_album_with_busy_scope_is_only_persisted(env: Env) -> None:
    sid = await env.create_session()
    assert await env.registry.try_mark_busy(("dev", "gateway", sid))
    env.events.clear()

    r = await env.post(
        sid,
        files=[
            ("files", ("a.jpg", JPEG, "image/jpeg")),
            ("files[]", ("b.jpg", JPEG, "image/jpeg")),
        ],
    )
    await env.wait_for()

    assert r.json()["estado"] == "encolado"
    assert env.run_agent.calls == []
    assert len(await env.rows(sid)) == 1
    assert env.kinds() == ["message.created", "session.updated", "inflight.ack"]


# --- otros ficheros ------------------------------------------------------------------


async def test_file_with_caption_runs_turn_with_file_block(env: Env) -> None:
    sid = await env.create_session()

    r = await env.post(
        sid,
        data={"texto": "resumime esto"},
        files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))],
    )
    await env.wait_for()

    row = await env.file(r.json()["adjuntos"][0]["file_id"])
    assert env.run_agent.calls[0]["user_input"] == (
        f"@file informe.pdf (application/pdf) at {row.path}\n@caption: resumime esto"
    )


async def test_file_without_caption_is_a_deposit_without_turn(env: Env) -> None:
    sid = await env.create_session()

    r = await env.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    await env.wait_for()

    assert r.json()["estado"] == "depositado"
    row = await env.file(r.json()["adjuntos"][0]["file_id"])
    assert await env.rows(sid) == [
        (Role.USER, f"@file informe.pdf (application/pdf) at {row.path}")
    ]
    assert env.run_agent.calls == []


async def test_video_is_a_video_block(env: Env) -> None:
    sid = await env.create_session()

    await env.post(
        sid, data={"texto": "mirá"}, files=[("files", ("clip.mp4", b"\x00\x00ftyp", "video/mp4"))]
    )
    await env.wait_for()

    assert env.run_agent.calls[0]["user_input"].startswith("@video clip.mp4 (video/mp4) at ")


# --- almacenamiento ------------------------------------------------------------------


async def test_file_is_saved_by_sha256_in_workspace_and_table(
    env: Env,
) -> None:
    sid = await env.create_session()

    r = await env.post(sid, files=[("files", ("informe.PDF", b"%PDF-1.4", "application/pdf"))])
    await env.wait_for()

    attachment = r.json()["adjuntos"][0]
    sha = hashlib.sha256(b"%PDF-1.4").hexdigest()
    row = await env.file(attachment["file_id"])
    assert row.path == str((env.workspace / "gateway" / f"{sha}.pdf").resolve())
    assert row.sha256 == sha
    assert (row.user_id, row.session_id, row.agent_id) == ("marta", sid, "dev")
    assert (row.name, row.mime, row.size) == ("informe.PDF", "application/pdf", 8)
    assert attachment == {
        "file_id": attachment["file_id"],
        "nombre": "informe.PDF",
        "mime": "application/pdf",
        "tamano": 8,
        "origen": "usuario",
    }
    assert len(attachment["file_id"]) >= 24  # impredecible, no el sha ni un contador


async def test_client_name_never_decides_path_on_disk(env: Env) -> None:
    sid = await env.create_session()

    r = await env.post(
        sid,
        data={"texto": "x"},
        files=[("files", ('../../etc/pass wd"\r\n.sh', b"data", "text/plain"))],
    )
    await env.wait_for()

    row = await env.file(r.json()["adjuntos"][0]["file_id"])
    path = Path(row.path)
    assert path.parent == (env.workspace / "gateway").resolve()
    assert path.name == f"{hashlib.sha256(b'data').hexdigest()}.sh"
    assert "/" not in row.name and "\\" not in row.name
    assert '"' not in row.name and "\r" not in row.name and "\n" not in row.name
    assert not row.name.startswith(".")


@pytest.mark.parametrize(
    ("raw", "expected"),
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
def test_safe_name(raw: str | None, expected: str) -> None:
    result = safe_name(raw)
    assert result == expected or (len(expected) == 120 and result.startswith(expected[:100]))
    assert len(result) <= 120


# --- límite de subida ----------------------------------------------------------------


async def test_content_length_over_limit_is_rejected_with_413_without_reading_body(
    env: Env,
) -> None:
    sid = await env.create_session()
    large = b"0" * (1024 * 1024 + 10)

    r = await env.post(sid, files=[("files", ("grande.bin", large, "application/octet-stream"))])

    assert r.status_code == 413
    assert r.json()["error"] == "adjunto_demasiado_grande"
    assert not (env.workspace / "gateway").exists()
    assert env.run_agent.calls == []


async def test_client_that_lies_or_does_not_declare_size_is_cut_on_read(
    env: Env,
) -> None:
    sid = await env.create_session()
    read_markers = 0
    chunk = b"\x00" * (100 * 1024)

    async def body() -> AsyncIterator[bytes]:
        nonlocal read_markers
        yield (
            b'--LIMITE\r\nContent-Disposition: form-data; name="files"; filename="a.bin"\r\n'
            b"Content-Type: application/octet-stream\r\n\r\n"
        )
        for _ in range(200):  # 20 MB si se leyera todo
            read_markers += 1
            yield chunk

    r = await env.http.post(
        f"/v1/sessions/{sid}/messages",
        content=body(),
        headers={**env.headers, "Content-Type": "multipart/form-data; boundary=LIMITE"},
    )

    assert r.status_code == 413
    assert r.json()["error"] == "adjunto_demasiado_grande"
    assert read_markers < 20  # cortó cerca del megabyte, no leyó los 20 MB
    assert env.run_agent.calls == []


async def test_huge_json_is_also_413(env: Env) -> None:
    sid = await env.create_session()

    r = await env.http.post(
        f"/v1/sessions/{sid}/messages",
        content=b'{"texto": "' + b"a" * (2 * 1024 * 1024) + b'"}',
        headers={**env.headers, "Content-Type": "application/json"},
    )

    assert r.status_code == 413


# --- descarga ------------------------------------------------------------------------


async def test_owner_downloads_own_file(env: Env) -> None:
    sid = await env.create_session()
    r = await env.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    file_id = r.json()["adjuntos"][0]["file_id"]

    d = await env.http.get(f"/v1/files/{file_id}", headers=env.headers)

    assert d.status_code == 200
    assert d.content == b"%PDF-1.4"
    assert d.headers["content-type"].startswith("application/pdf")
    assert d.headers["content-disposition"].startswith("attachment")
    assert "informe.pdf" in d.headers["content-disposition"]
    assert d.headers["x-content-type-options"] == "nosniff"


async def test_images_are_served_inline(env: Env) -> None:
    sid = await env.create_session()
    r = await env.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])

    d = await env.http.get(f"/v1/files/{r.json()['adjuntos'][0]['file_id']}", headers=env.headers)

    assert d.headers["content-disposition"].startswith("inline")


async def test_other_user_file_or_nonexistent_is_404(env: Env) -> None:
    sid = await env.create_session()
    r = await env.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    file_id = r.json()["adjuntos"][0]["file_id"]

    for target, header in (
        (file_id, env.h_luis),
        ("no-existe", env.headers),
    ):
        d = await env.http.get(f"/v1/files/{target}", headers=header)
        assert d.status_code == 404
        assert d.json()["error"] == "fichero_no_encontrado"


async def test_download_requires_bearer(env: Env) -> None:
    sid = await env.create_session()
    r = await env.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])

    d = await env.http.get(f"/v1/files/{r.json()['adjuntos'][0]['file_id']}")

    assert d.status_code == 401


async def test_if_file_is_no_longer_on_disk_is_404(env: Env) -> None:
    sid = await env.create_session()
    r = await env.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    row = await env.file(r.json()["adjuntos"][0]["file_id"])
    Path(row.path).unlink()

    d = await env.http.get(f"/v1/files/{row.file_id}", headers=env.headers)

    assert d.status_code == 404


# --- historial ----------------------------------------------------------------------


async def test_history_exposes_attachments_of_each_row(env: Env) -> None:
    sid = await env.create_session()
    # Sin caption es un depósito: la fila queda en el historial (el run_agent falso no persiste).
    r = await env.post(sid, files=[("files", ("informe.pdf", b"%PDF-1.4", "application/pdf"))])
    await env.wait_for()
    attachment = r.json()["adjuntos"][0]

    h = await env.http.get(f"/v1/sessions/{sid}/messages", headers=env.headers)

    messages = h.json()["mensajes"]
    with_ = [m for m in messages if m.get("adjuntos")]
    assert [m["adjuntos"] for m in with_] == [[attachment]]
    assert with_[0]["role"] == "user"
    assert "@file informe.pdf" in with_[0]["content"]  # el contenido crudo sigue ahí
    without = [m for m in messages if not m.get("adjuntos")]
    assert all("adjuntos" not in m for m in without)


# --- hallazgos del verificador de T13 ---------------------------------------------


async def test_malformed_multipart_is_422_with_stable_error(env: Env) -> None:
    """``python-multipart`` lanza su propio ``MultipartParseError``, que no es el
    ``MultiPartException`` de starlette: sin capturarlo salía un 500 genérico."""
    sid = await env.create_session()

    r = await env.http.post(
        f"/v1/sessions/{sid}/messages",
        content=b"garbage-not-multipart",
        headers={**env.headers, "Content-Type": "multipart/form-data; boundary=xyz"},
    )

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"


async def test_svg_is_not_served_inline(env: Env) -> None:
    """Un SVG puede llevar script: si la app lo abre en un WebView, inline es XSS."""
    sid = await env.create_session()
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'
    r = await env.post(
        sid, data={"texto": "mirá"}, files=[("files", ("p.svg", svg, "image/svg+xml"))]
    )

    d = await env.http.get(f"/v1/files/{r.json()['adjuntos'][0]['file_id']}", headers=env.headers)

    assert d.headers["content-disposition"].startswith("attachment")
    assert "sandbox" in d.headers["content-security-policy"]


async def test_the_library_marks_a_voice_note_but_not_an_audio_file(env: Env) -> None:
    sid = await env.create_session()

    voice = await env.post(sid, files=[("voz", ("nota.ogg", OGG, "audio/ogg"))])
    await env.wait_for()
    song = await env.post(sid, files=[("files", ("tema.ogg", OGG, "audio/ogg"))])
    await env.wait_for()

    listing = await env.http.get(f"/v1/files?session_id={sid}", headers=env.headers)
    flags = {f["file_id"]: f["voz"] for f in listing.json()["ficheros"]}
    assert flags == {
        voice.json()["adjuntos"][0]["file_id"]: True,
        song.json()["adjuntos"][0]["file_id"]: False,
    }


async def test_a_photo_sent_again_with_its_client_message_id_is_analyzed_once(env: Env) -> None:
    sid = await env.create_session()
    photo = [("files", ("gato.jpg", JPEG, "image/jpeg"))]

    first = (await env.post(sid, data={"client_message_id": "foto-1"}, files=photo)).json()
    await env.wait_for()
    again = (await env.post(sid, data={"client_message_id": "foto-1"}, files=photo)).json()
    await env.wait_for()

    assert (first["estado"], again["estado"]) == ("iniciado", "duplicado")
    assert first["mensaje_id"] == again["mensaje_id"] == env.photo.calls[0]["history_id"]
    assert len(env.photo.calls) == 1
