"""Tests para la persistencia de file_id y la gramática de attachments desde el TelegramBot.

Cobertura:
- Photo individual: persiste file_id con history_id.
- Album (media_group_id): debounce por miembro, flush único con @album, miembros tardíos → rastro sin re-turno.
- Album de documentos: mismo mecanismo de coalescencia que fotos.
- Voice/audio/video_note: persisten file_id y marcador @audio en salidas tempranas.
- Document/video sin caption: depósito CON rastro (@file en history), sin turno.
- Sin repo registrado: no rompe el flujo.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from tests.channels.telegram.conftest import OpenGate
from inaki.channels.telegram.bot import TelegramBot
from inaki.channels.telegram.files.model import FileContentType, TelegramFileRecord
from inaki.channels.telegram.ports import TelegramChannelSettings


def _make_bot(
    *,
    has_repo: bool = True,
    transcribe: bool = True,
    tmp_path=None,
    unlinked: tuple[str, ...] = (),
):
    agent_cfg = MagicMock()
    agent_cfg.id = "test-agent"
    agent_cfg.telegram = TelegramChannelSettings(
        token="fake-token",
    )
    agent_cfg.transcription.max_audio_mb = 10
    # workspace usado por _pre_download_media y _save_bytes_to_workspace
    agent_cfg.workspace_path = str(tmp_path) if tmp_path else "/tmp/test-ws"

    container = MagicMock()

    container.identity_gate = OpenGate(unlinked=unlinked)
    container.run_agent = MagicMock()
    container.run_agent.execute = AsyncMock(return_value="ok")
    container.run_agent.set_extra_system_sections = MagicMock()
    container.history.record_photo_message = AsyncMock(return_value=42)
    container.history.record_user_message = AsyncMock()
    container.process_photo = None  # Para que photo handler haga early return
    if not transcribe:
        container.transcribe_audio = None  # el agente no transcribe

    repo = AsyncMock() if has_repo else None
    container.telegram_file_repo = repo
    # Por defecto sin downloader → no se pre-descarga (bloques degradan a pending).
    container.telegram_file_downloader = None
    # scope_registry: los álbumes privados toman el slot al crearse (Fix del race
    # álbum-vs-texto). Por default el slot está libre (try_mark_busy=True).
    agent_info = MagicMock()
    agent_info.id = "test-agent"
    container.run_agent.get_agent_info = MagicMock(return_value=agent_info)
    container.scope_registry = MagicMock()
    container.scope_registry.try_mark_busy = AsyncMock(return_value=True)
    container.scope_registry.mark_idle = AsyncMock()

    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        bot = TelegramBot(agent_cfg, container)

    return bot, container, repo


def _photo_update(*, media_group_id: str | None = None, chat_id: int = -100):
    update = MagicMock()
    update.effective_user.id = 42
    update.effective_chat.id = chat_id
    update.effective_chat.type = "private"

    msg = MagicMock()
    msg.media_group_id = media_group_id
    photo_size = MagicMock()
    photo_size.file_id = "FOTO-123"
    photo_size.file_unique_id = "FOTO-uniq"
    photo_size.file_size = 1024
    msg.photo = [photo_size]
    msg.voice = None
    msg.audio = None
    msg.video = None
    msg.video_note = None
    msg.document = None
    msg.caption = None
    msg.date = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
    msg.reply_text = AsyncMock()
    msg.reply_photo = AsyncMock()

    update.message = msg
    return update


def _document_update(chat_id: int = -100, media_group_id: str | None = None):
    update = MagicMock()
    update.effective_user.id = 42
    update.effective_chat.id = chat_id
    update.effective_chat.type = "private"

    msg = MagicMock()
    msg.media_group_id = media_group_id
    msg.photo = []
    msg.voice = None
    msg.audio = None
    msg.video = None
    msg.video_note = None
    doc = MagicMock()
    doc.file_id = "DOC-123"
    doc.file_unique_id = "DOC-uniq"
    doc.file_name = "informe.pdf"
    doc.mime_type = "application/pdf"
    msg.document = doc
    msg.caption = "informe"
    msg.date = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)

    update.message = msg
    return update


def _album_record(
    *,
    i: int = 0,
    media_group_id: str = "mgrupo-X",
    content_type: FileContentType = "photo",
    mime: str = "image/jpeg",
    caption: str | None = None,
) -> TelegramFileRecord:
    return TelegramFileRecord(
        agent_id="test-agent",
        channel="telegram",
        chat_id="-100",
        content_type=content_type,
        file_id=f"ID-{i}",
        file_unique_id=f"uniq-{i}",
        media_group_id=media_group_id,
        caption=caption,
        mime_type=mime,
        received_at=datetime(2026, 5, 1, tzinfo=timezone.utc),
    )


async def _await_album_flush(bot: TelegramBot, media_group_id: str) -> None:
    """Espera el flush del debounce del álbum indicado (task creado por el handler)."""
    buf = bot._media.album_buffers.get(media_group_id)
    if buf is not None and buf.task is not None:
        await buf.task
    # Dar chance a cualquier continuación pendiente en el loop.
    await asyncio.sleep(0)


def _flushed_album_block(container) -> str:
    """El bloque @album que el flush persistió vía record_user_message.

    Con el álbum privado sosteniendo el slot (Fix del race álbum-vs-texto), el
    flush persiste el @album como user message y corre el turno history-derived
    (``_run_pipeline(update, None)``) en vez de pasar el @album como user_input.
    """
    return container.history.record_user_message.await_args.args[0]


# ---------------------------------------------------------------------------
# Album: debounce + flush único
# ---------------------------------------------------------------------------


async def test_album_persists_file_id_without_processing_as_photo(monkeypatch):
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.0)

    bot, container, repo = _make_bot()
    repo.query_by_media_group.return_value = []
    update = _photo_update(media_group_id="grupo-1")
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()
    ctx = MagicMock()

    await bot._media.handle_photo(update, ctx)
    await _await_album_flush(bot, "grupo-1")

    repo.save.assert_awaited_once()
    record: TelegramFileRecord = repo.save.call_args.args[0]
    assert record.content_type == "photo"
    assert record.file_id == "FOTO-123"
    assert record.media_group_id == "grupo-1"
    assert record.history_id is None
    # NO se procesa como foto individual (sin record_photo_message), pero SÍ
    # dispara el turno de álbum coalescido — history-derived con el slot tomado.
    container.history.record_photo_message.assert_not_awaited()
    container.scope_registry.try_mark_busy.assert_awaited()
    container.scope_registry.mark_idle.assert_awaited()
    bot._turns.run.assert_awaited_once()
    assert bot._turns.run.call_args.args[1] is None


async def test_album_with_caption_fires_pipeline_in_private(monkeypatch):
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.0)

    bot, container, repo = _make_bot()
    repo.query_by_media_group.return_value = []  # álbum vacío en repo → pending
    update = _photo_update(media_group_id="grupo-1")
    update.message.chat = MagicMock(type="private")
    update.message.caption = "mandá esto a juan"
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    await bot._media.handle_photo(update, MagicMock())
    await _await_album_flush(bot, "grupo-1")

    repo.save.assert_awaited_once()
    bot._turns.run.assert_awaited_once()
    block = _flushed_album_block(container)
    assert block.startswith("@album")
    assert "@caption: mandá esto a juan" in block


async def test_album_without_caption_still_fires_pipeline(monkeypatch):
    """Un álbum sin caption NO queda mudo — dispara el turno coalescido con
    @album para que el bot 'se entere' de las fotos."""
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.0)

    bot, container, repo = _make_bot()
    repo.query_by_media_group.return_value = []
    update = _photo_update(media_group_id="grupo-1")
    update.message.caption = None
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    await bot._media.handle_photo(update, MagicMock())
    await _await_album_flush(bot, "grupo-1")

    repo.save.assert_awaited_once()
    bot._turns.run.assert_awaited_once()
    assert _flushed_album_block(container).startswith("@album")


async def test_album_debounce_single_flush_for_n_members(monkeypatch):
    """Las N fotos de un álbum comparten media_group_id; cada miembro resetea
    el timer y el flush corre UNA sola vez cuando el debounce vence."""
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.05)

    bot, container, repo = _make_bot()
    repo.query_by_media_group.return_value = []
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    for _ in range(3):
        update = _photo_update(media_group_id="grupo-dedup")
        update.message.caption = None
        await bot._media.handle_photo(update, MagicMock())

    await _await_album_flush(bot, "grupo-dedup")

    # Las 3 fotos se persisten, pero solo 1 flush dispara el pipeline.
    assert repo.save.await_count == 3
    bot._turns.run.assert_awaited_once()
    # El slot se toma UNA sola vez (al crear el buffer, no por cada miembro).
    assert container.scope_registry.try_mark_busy.await_count == 1
    container.scope_registry.mark_idle.assert_awaited_once()


async def test_album_late_member_post_flush_persists_trace_without_new_turn(monkeypatch):
    """Un miembro que llega DESPUÉS del cierre del álbum (bug 7-de-8) deja su
    bloque @photo en el historial sin re-disparar el turno."""
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.0)

    bot, container, repo = _make_bot()
    repo.query_by_media_group.return_value = []
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    update = _photo_update(media_group_id="grupo-tardio")
    await bot._media.handle_photo(update, MagicMock())
    await _await_album_flush(bot, "grupo-tardio")
    bot._turns.run.assert_awaited_once()

    # El flush ya persistió el @album vía record_user_message (1ra llamada).
    assert container.history.record_user_message.await_args.args[0].startswith("@album")

    # Miembro tardío del MISMO álbum, llega tras el flush.
    late = _photo_update(media_group_id="grupo-tardio")
    await bot._media.handle_photo(late, MagicMock())

    # Se persiste el file_id (2 saves) y el rastro @photo, sin segundo turno.
    assert repo.save.await_count == 2
    bot._turns.run.assert_awaited_once()
    # La ÚLTIMA persistencia es el straggler @photo (además del @album del flush).
    marker = container.history.record_user_message.await_args.args[0]
    assert marker.startswith("@photo")


async def test_album_collects_all_members_of_repo(monkeypatch, tmp_path):
    """El flush lee TODOS los miembros del media_group_id (query dedicada del
    repo) y los pre-descarga: el bloque @album lista un path por miembro."""
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.0)

    bot, container, repo = _make_bot(tmp_path=tmp_path)
    repo.query_by_media_group.return_value = [
        _album_record(i=0, caption="mandá el álbum"),
        _album_record(i=1),
        _album_record(i=2),
    ]

    async def _fake_download(*, file_id, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"x")

    fake_dl = MagicMock()
    fake_dl.download = AsyncMock(side_effect=_fake_download)
    container.telegram_file_downloader = fake_dl

    update = _photo_update(media_group_id="mgrupo-X")
    update.message.chat = MagicMock(type="private")
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    await bot._media.handle_photo(update, MagicMock())
    await _await_album_flush(bot, "mgrupo-X")

    repo.query_by_media_group.assert_awaited_once_with(
        agent_id="test-agent",
        channel="telegram",
        chat_id="-100",
        media_group_id="mgrupo-X",
    )
    bot._turns.run.assert_awaited_once()
    block = _flushed_album_block(container)
    assert block.startswith("@album (3 items):")
    for i in range(3):
        assert f"uniq-{i}.jpg" in block
    # El caption viene del record del repo (Telegram lo pone en UNA foto).
    assert "@caption: mandá el álbum" in block


async def test_document_album_coalesces_like_photos(monkeypatch, tmp_path):
    """Documentos enviados juntos comparten media_group_id — mismo debounce y
    bloque @album, con líneas @file por miembro."""
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.0)

    bot, container, repo = _make_bot(tmp_path=tmp_path)
    repo.query_by_media_group.return_value = [
        _album_record(i=0, media_group_id="docs-1", content_type="file", mime="application/pdf"),
        _album_record(i=1, media_group_id="docs-1", content_type="file", mime="application/pdf"),
    ]

    async def _fake_download(*, file_id, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"pdf")

    fake_dl = MagicMock()
    fake_dl.download = AsyncMock(side_effect=_fake_download)
    container.telegram_file_downloader = fake_dl

    update = _document_update(media_group_id="docs-1")
    update.message.chat = MagicMock(type="private")
    update.message.caption = None
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    await bot._media.handle_silent_media(update, MagicMock())
    await _await_album_flush(bot, "docs-1")

    bot._turns.run.assert_awaited_once()
    block = _flushed_album_block(container)
    assert block.startswith("@album (2 items):")
    assert "@file (application/pdf) at" in block


class _YieldingScopeRegistry:
    """Registry que CEDE el control dentro de try_mark_busy (await sleep(0)).

    Fuerza el interleaving que un ``asyncio.Lock`` sin contención NO produce
    (fast-path sin suspensión): así el test expone de verdad la carrera del
    ``await`` entre el get y el set del buffer de álbum. Con el fix (buffer
    guardado ANTES del await), el segundo miembro ve el buffer del primero y no
    crea uno nuevo; sin el fix, ambos crean buffer y el slot queda colgado.
    """

    def __init__(self) -> None:
        self.busy: set = set()

    async def try_mark_busy(self, scope) -> bool:
        await asyncio.sleep(0)  # punto de cesión — expone races get/set
        if scope in self.busy:
            return False
        self.busy.add(scope)
        return True

    async def mark_idle(self, scope) -> None:
        await asyncio.sleep(0)
        self.busy.discard(scope)


async def test_concurrent_album_does_not_leak_the_slot(monkeypatch):
    """Dos miembros del MISMO álbum entrando concurrentemente (concurrent_updates)
    NO deben crear dos buffers ni filtrar el slot: se adquiere UNA vez y el flush
    lo libera. Con el bug (await entre get y set) el perdedor sobrescribía al
    ganador y el flush no liberaba → slot colgado → fotos de álbum posteriores
    dejaban de reaccionar. Usa un registry que cede control para forzar la carrera.
    """
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.02)

    bot, container, repo = _make_bot()
    repo.query_by_media_group.return_value = []
    registry = _YieldingScopeRegistry()
    container.scope_registry = registry
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    # Dos fotos del mismo media_group_id, concurrentes.
    u1 = _photo_update(media_group_id="grupo-conc", chat_id=-100)
    u2 = _photo_update(media_group_id="grupo-conc", chat_id=-100)
    u2.message.photo[0].file_unique_id = "FOTO-uniq-2"

    await asyncio.gather(
        bot._media.handle_photo(u1, MagicMock()),
        bot._media.handle_photo(u2, MagicMock()),
    )
    await _await_album_flush(bot, "grupo-conc")

    # Un solo buffer se creó y su flush corrió una vez.
    bot._turns.run.assert_awaited_once()
    # El slot quedó LIBRE tras el flush (no filtrado): si estuviera colgado,
    # ``busy`` retendría el scope.
    scope = ("test-agent", "telegram", "-100")
    assert scope not in registry.busy


async def test_text_during_album_does_not_start_blind_turn(monkeypatch):
    """Bug reportado: el usuario manda un álbum y enseguida 'ahí están'. Con el
    álbum sosteniendo el slot del scope, ese texto cae al camino in-flight
    (record_user_message + ACK) en vez de arrancar un turno CIEGO que responde
    'no me llegó nada' porque corre antes de que exista el bloque @album.
    """
    import inaki.channels.telegram.media as media_mod
    from inaki.agents.scope_registry import InMemoryScopeRegistryAdapter

    # Debounce largo: el álbum NO flushea durante el test — queremos observar el
    # estado con el slot AÚN tomado cuando llega el texto.
    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 30.0)

    bot, container, repo = _make_bot()
    repo.query_by_media_group.return_value = []
    # Registry REAL (no el mock que siempre devuelve True): modela busy/idle.
    container.scope_registry = InMemoryScopeRegistryAdapter()
    bot._reactions.react = AsyncMock()

    # 1) Llega el álbum → toma el slot (privado), agenda el flush (no dispara).
    album_update = _photo_update(media_group_id="grupo-race", chat_id=-100)
    await bot._media.handle_photo(album_update, MagicMock())
    assert bot._media.album_buffers["grupo-race"].slot_held is True

    # 2) Llega el texto "ahí están" sobre el MISMO chat.
    text_update = MagicMock()
    text_update.effective_user.id = 42
    text_update.effective_chat.id = -100
    text_update.effective_chat.type = "private"
    tmsg = text_update.message
    tmsg.text = "ahí están"
    tmsg.chat.type = "private"
    tmsg.chat.id = -100
    tmsg.location = None
    tmsg.reply_text = AsyncMock()
    tmsg.set_reaction = AsyncMock()

    await bot._handle_message(text_update, MagicMock())

    # El texto NO arrancó un turno (execute no se llamó) — cayó a in-flight.
    container.run_agent.execute.assert_not_awaited()
    recorded = [c.args[0] for c in container.history.record_user_message.await_args_list]
    assert "ahí están" in recorded
    # Y el usuario recibió el ACK, no una respuesta ciega.
    tmsg.reply_text.assert_awaited_once()

    # Cleanup: cancelar el flush pendiente (debounce de 30s).
    buf = bot._media.album_buffers.get("grupo-race")
    if buf is not None and buf.task is not None:
        buf.task.cancel()


# ---------------------------------------------------------------------------
# Document/video: depósito con rastro
# ---------------------------------------------------------------------------


async def test_handle_silent_media_with_caption_fires_pipeline_in_private():
    bot, container, repo = _make_bot()
    update = _document_update()
    update.message.chat = MagicMock(type="private")
    update.message.document.file_name = "informe.pdf"
    update.message.caption = "manda este fichero por email"

    ctx = MagicMock()
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    await bot._media.handle_silent_media(update, ctx)

    repo.save.assert_awaited_once()
    bot._turns.run.assert_awaited_once()
    args, kwargs = bot._turns.run.call_args
    user_input = args[1] if len(args) > 1 else kwargs.get("user_input")
    assert user_input.startswith("@file informe.pdf")
    assert "@caption: manda este fichero por email" in user_input


async def test_handle_silent_media_video_with_caption_uses_video_block():
    bot, container, repo = _make_bot()
    update = _document_update()
    update.message.document = None
    video = MagicMock()
    video.file_id = "VID"
    video.file_unique_id = "VIDu"
    video.mime_type = "video/mp4"
    video.file_name = "clip.mp4"
    update.message.video = video
    update.message.chat = MagicMock(type="private")
    update.message.caption = "qué dice acá?"

    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    await bot._media.handle_silent_media(update, MagicMock())

    args, kwargs = bot._turns.run.call_args
    user_input = args[1] if len(args) > 1 else kwargs.get("user_input")
    assert user_input.startswith("@video clip.mp4")


async def test_handle_silent_media_without_caption_persists_trace_without_turn():
    """El depósito sin caption ya NO es invisible: deja el bloque @file en el
    historial (role=user) sin disparar turno — fix del bug del 'audio viejo'."""
    bot, container, repo = _make_bot()
    update = _document_update()
    update.message.chat = MagicMock(type="private")
    update.message.document.file_name = "datos.pdf"
    update.message.caption = None
    bot._turns.run = AsyncMock()

    await bot._media.handle_silent_media(update, MagicMock())

    repo.save.assert_awaited_once()
    bot._turns.run.assert_not_awaited()
    container.history.record_user_message.assert_awaited_once()
    marker = container.history.record_user_message.await_args.args[0]
    assert marker.startswith("@file datos.pdf")
    # Sin downloader el bloque degrada a pending con el id estable.
    assert "pending (id: DOC-uniq)" in marker


async def test_handle_silent_media_persists_correct_metadata():
    bot, container, repo = _make_bot()
    update = _document_update()
    update.message.chat = MagicMock(type="private")
    update.message.caption = None  # depósito: persiste rastro, sin pipeline

    await bot._media.handle_silent_media(update, MagicMock())

    record = repo.save.call_args.args[0]
    assert record.content_type == "file"
    assert record.file_id == "DOC-123"
    assert record.mime_type == "application/pdf"


async def test_silent_media_unauthorized_user_does_not_persist():
    bot, container, repo = _make_bot(unlinked=("42",))  # 42 no está vinculado
    update = _document_update()
    update.effective_chat.send_message = AsyncMock()
    ctx = MagicMock()

    await bot._media.handle_silent_media(update, ctx)

    repo.save.assert_not_awaited()
    container.history.record_user_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# Sin repo: no rompe
# ---------------------------------------------------------------------------


async def test_album_without_repo_does_not_break(monkeypatch):
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.0)

    bot, container, repo = _make_bot(has_repo=False)
    update = _photo_update(media_group_id="grupo-1")
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()
    ctx = MagicMock()
    # No debe lanzar; con repo None el álbum igual dispara (bloque pending).
    await bot._media.handle_photo(update, ctx)
    await _await_album_flush(bot, "grupo-1")
    bot._turns.run.assert_awaited_once()


async def test_silent_media_without_repo_does_not_break():
    bot, container, repo = _make_bot(has_repo=False)
    update = _document_update()
    update.message.chat = MagicMock(type="private")
    update.message.caption = None  # depósito: rastro sin pipeline
    ctx = MagicMock()
    await bot._media.handle_silent_media(update, ctx)
    # El rastro @file se persiste igual aunque no haya repo de transporte.
    container.history.record_user_message.assert_awaited_once()


# ---------------------------------------------------------------------------
# Pre-descarga
# ---------------------------------------------------------------------------


async def test_pre_download_injects_real_path_in_user_input(tmp_path):
    """Cuando hay downloader y caption, el user_input lleva el path absoluto de la descarga."""
    bot, container, repo = _make_bot(tmp_path=tmp_path)
    update = _document_update()
    update.message.chat = MagicMock(type="private")
    update.message.document.file_name = "informe.pdf"
    update.message.caption = "manda esto por email"

    # Stub del downloader: crea el archivo en el dest pedido
    async def _fake_download(*, file_id, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"PDF")

    fake_dl = MagicMock()
    fake_dl.download = AsyncMock(side_effect=_fake_download)
    container.telegram_file_downloader = fake_dl

    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    await bot._media.handle_silent_media(update, MagicMock())

    fake_dl.download.assert_awaited_once()
    args, kwargs = bot._turns.run.call_args
    user_input = args[1] if len(args) > 1 else kwargs.get("user_input")
    # El path debe estar en el user_input
    expected_path = tmp_path / "telegram" / "DOC-uniq.pdf"
    assert f"at {expected_path}" in user_input
    assert expected_path.exists()


async def test_pre_download_cache_hit_does_not_redownload(tmp_path):
    """Si el archivo ya existe (file_unique_id estable), no re-descarga."""
    bot, container, repo = _make_bot(tmp_path=tmp_path)
    update = _document_update()
    update.message.chat = MagicMock(type="private")
    update.message.caption = "test"

    fake_dl = MagicMock()
    fake_dl.download = AsyncMock()
    container.telegram_file_downloader = fake_dl

    # Pre-creamos el archivo destino
    (tmp_path / "telegram").mkdir()
    (tmp_path / "telegram" / "DOC-uniq.pdf").write_bytes(b"existente")

    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    await bot._media.handle_silent_media(update, MagicMock())

    fake_dl.download.assert_not_awaited()


async def test_pre_download_failure_does_not_break_pipeline(tmp_path):
    """Si la descarga falla, igual triggea el pipeline con bloque pending."""
    bot, container, repo = _make_bot(tmp_path=tmp_path)
    update = _document_update()
    update.message.chat = MagicMock(type="private")
    update.message.document.file_name = "x.pdf"
    update.message.caption = "test"

    fake_dl = MagicMock()
    fake_dl.download = AsyncMock(side_effect=TimeoutError("net down"))
    container.telegram_file_downloader = fake_dl

    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()

    await bot._media.handle_silent_media(update, MagicMock())

    bot._turns.run.assert_awaited_once()
    args, kwargs = bot._turns.run.call_args
    user_input = args[1] if len(args) > 1 else kwargs.get("user_input")
    # Sin path, pero mantiene el bloque degradado y el caption
    assert "@file x.pdf" in user_input
    assert "pending (id: DOC-uniq)" in user_input
    assert "@caption: test" in user_input
    assert "/telegram/" not in user_input


async def test_voice_disabled_persists_but_does_not_transcribe():
    """Un agente sin transcripción NO debe bloquear la persistencia del file_id ni el
    rastro @audio en el historial."""
    bot, container, repo = _make_bot(transcribe=False)
    bot._ports.transcription = AsyncMock()  # no debería llamarse

    update = MagicMock()
    update.effective_user.id = 42
    update.effective_chat.id = -100
    update.effective_chat.type = "private"
    msg = MagicMock()
    msg.media_group_id = None
    msg.photo = []
    voice = MagicMock()
    voice.file_id = "VOZ"
    voice.file_unique_id = "VOZu"
    voice.file_name = None
    voice.mime_type = "audio/ogg"
    voice.file_size = 1024
    msg.voice = voice
    msg.audio = None
    msg.video = None
    msg.video_note = None
    msg.document = None
    msg.caption = None
    msg.date = datetime(2026, 5, 1, tzinfo=timezone.utc)
    msg.reply_text = AsyncMock()
    update.message = msg
    ctx = MagicMock()

    await bot._media.handle_voice(update, ctx)

    repo.save.assert_awaited_once()
    record = repo.save.call_args.args[0]
    assert record.content_type == "audio"
    assert record.file_id == "VOZ"
    # NO transcribió ni respondió, pero dejó el rastro @audio.
    bot._ports.transcription.transcribe.assert_not_awaited()
    msg.reply_text.assert_not_awaited()
    container.history.record_user_message.assert_awaited_once()
    marker = container.history.record_user_message.await_args.args[0]
    assert marker.startswith("@audio")


async def test_persist_fails_and_does_not_propagate():
    bot, container, repo = _make_bot()
    repo.save.side_effect = RuntimeError("DB caída")
    update = _document_update()
    update.message.chat = MagicMock(type="private")
    update.message.caption = None  # depósito: rastro sin pipeline
    ctx = MagicMock()
    # No debe lanzar
    await bot._media.handle_silent_media(update, ctx)


# ---------------------------------------------------------------------------
# extract_file_metadata: tipos correctos
# ---------------------------------------------------------------------------


def test_extract_metadata_photo():
    bot, _, _ = _make_bot()
    msg = _photo_update().message
    out = bot._media.extract_file_metadata(msg)
    assert out is not None
    content_type, payload, mime = out
    assert content_type == "photo"
    assert payload.file_id == "FOTO-123"
    assert mime == "image/jpeg"


def test_extract_metadata_document():
    bot, _, _ = _make_bot()
    msg = _document_update().message
    out = bot._media.extract_file_metadata(msg)
    assert out is not None
    assert out[0] == "file"
    assert out[2] == "application/pdf"


def test_extract_metadata_document_with_audio_mime_is_audio():
    """Un mp3 adjuntado 'como archivo' se clasifica como audio, no como file —
    Telegram clasifica según cómo lo mandó el cliente, no por el contenido."""
    bot, _, _ = _make_bot()
    update = _document_update()
    update.message.document.mime_type = "audio/mpeg"
    out = bot._media.extract_file_metadata(update.message)
    assert out is not None
    assert out[0] == "audio"
    assert out[2] == "audio/mpeg"


def test_extract_metadata_video():
    bot, _, _ = _make_bot()
    update = _document_update()
    update.message.document = None
    video = MagicMock()
    video.file_id = "VID"
    video.file_unique_id = "VIDu"
    video.mime_type = "video/mp4"
    update.message.video = video
    out = bot._media.extract_file_metadata(update.message)
    assert out is not None
    assert out[0] == "video"


def test_extract_metadata_voice():
    bot, _, _ = _make_bot()
    update = _document_update()
    update.message.document = None
    voice = MagicMock()
    voice.file_id = "VOICE"
    voice.file_unique_id = "Vu"
    voice.mime_type = "audio/ogg"
    update.message.voice = voice
    out = bot._media.extract_file_metadata(update.message)
    assert out is not None
    assert out[0] == "audio"
    assert out[2] == "audio/ogg"


def test_extract_metadata_returns_none_without_media():
    bot, _, _ = _make_bot()
    msg = MagicMock()
    msg.photo = []
    msg.voice = None
    msg.audio = None
    msg.video = None
    msg.video_note = None
    msg.document = None
    out = bot._media.extract_file_metadata(msg)
    assert out is None
