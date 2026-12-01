"""Tests del handler de fotos de TelegramBot (task 5.3).

Cubre:
- Usuario no autorizado → drop silencioso.
- Album (media_group_id) → debounce + turno coalescido @album, sin procesarlo como foto individual.
- Feature disabled (process_photo=None) → reply de aviso, no use case.
- Happy path private: reacción 👁, use case ejecutado, pipeline corrido.
- Resultado con imagen anotada → reply_photo llamado.
- should_skip_run_agent=True → reply de aviso, pipeline NO corrido.
- Error en use case → reply de error, reacción ❌.
- Handler registrado para filters.PHOTO antes del handler de texto.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.channels.telegram.conftest import GateAbierto
from inaki.channels.telegram.ports import (
    TelegramChannelSettings,
    TelegramEmitFlags,
    TelegramGroupSettings,
)
from inaki.perception.domain.face import ProcessPhotoResult

# ---------------------------------------------------------------------------
# Helpers de construcción
# ---------------------------------------------------------------------------


def _mk_agent_cfg() -> MagicMock:
    cfg = MagicMock()
    cfg.id = "dev"
    cfg.name = "Inaki"
    cfg.description = "Asistente"
    tg = TelegramChannelSettings(
        token="dummy-token",
        # 99 = chat_id default de _mk_update — autoriza los tests de grupo
        # (en grupos la auth es por allowed_chat_ids).
        allowed_chat_ids=("99",),
        reactions=True,
        voice_enabled=False,  # deshabilitar voz para simplificar
    )
    cfg.telegram = tg
    cfg.transcription = None
    # Workspace real bajo /tmp: _save_bytes_to_workspace escribe los bytes acá.
    cfg.workspace_path = "/tmp/inaki-test-ws-photo"
    cfg.delegation = MagicMock()
    cfg.delegation.enabled = False
    return cfg


@pytest.fixture
def agent_cfg() -> MagicMock:
    return _mk_agent_cfg()


@pytest.fixture
def mock_process_photo() -> AsyncMock:
    uc = AsyncMock()
    uc.execute.return_value = ProcessPhotoResult(
        text_context="Descripción de la escena:\nuna foto de prueba.",
        annotated_image=None,
        should_skip_run_agent=False,
    )
    return uc


@pytest.fixture
def mock_container(mock_process_photo) -> MagicMock:
    container = MagicMock()
    container.identity_gate = GateAbierto()
    container.run_agent = MagicMock()
    container.run_agent.execute = AsyncMock(return_value="Respuesta del agente")
    container.history.record_photo_message = AsyncMock(return_value=42)
    container.history.record_user_message = AsyncMock()
    container.history.record_assistant_message = AsyncMock()
    container.history.update_message_content = AsyncMock(return_value=True)
    container.run_agent.set_extra_system_sections = MagicMock()
    agent_info = MagicMock()
    agent_info.id = "dev"
    container.run_agent.get_agent_info = MagicMock(return_value=agent_info)
    container.process_photo = mock_process_photo
    # Scope registry para in-flight protection. Por default el slot está libre
    # (try_mark_busy=True) → flujo normal; tests específicos lo cambian a False.
    container.scope_registry = MagicMock()
    container.scope_registry.try_mark_busy = AsyncMock(return_value=True)
    container.scope_registry.mark_idle = AsyncMock()
    # Sin repo ni downloader: la persistencia de file_id es no-op.
    container.telegram_file_repo = None
    container.telegram_file_downloader = None
    return container


def _build_bot(agent_cfg, mock_container):
    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        from inaki.channels.telegram.bot import TelegramBot

        return TelegramBot(settings=agent_cfg, ports=mock_container)


def _mk_photo_size(*, bytes_result: bytes = b"jpeg-data", file_size: int = 9999):
    ps = MagicMock()
    ps.file_id = "FOTO-1"
    ps.file_unique_id = "FOTO-uniq"
    ps.file_size = file_size
    f = MagicMock()
    f.download_as_bytearray = AsyncMock(return_value=bytearray(bytes_result))
    ps.get_file = AsyncMock(return_value=f)
    return ps


def _mk_update(
    *,
    user_id: int = 12345,
    chat_id: int = 99,
    chat_type: str = "private",
    photos: list | None = None,
    media_group_id: str | None = None,
    caption: str | None = None,
):
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.id = chat_id
    update.effective_chat.type = chat_type

    msg = MagicMock()
    msg.photo = photos or [_mk_photo_size()]
    # Stubs explícitos: MagicMock auto-genera atributos truthy y
    # _extract_file_metadata clasificaría mal el mensaje.
    msg.voice = None
    msg.audio = None
    msg.video = None
    msg.video_note = None
    msg.document = None
    msg.media_group_id = media_group_id
    msg.caption = caption
    msg.reply_text = AsyncMock()
    msg.reply_photo = AsyncMock()
    msg.set_reaction = AsyncMock()
    update.message = msg
    return update


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_user_no_autorizado_drop_silencioso(agent_cfg, mock_container) -> None:
    mock_container.identity_gate = GateAbierto(desvinculados=("999",))
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(user_id=999)
    update.effective_chat.send_message = AsyncMock()
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    mock_container.process_photo.execute.assert_not_called()
    update.message.reply_text.assert_not_called()
    update.message.reply_photo.assert_not_called()


async def test_album_dispara_pipeline_sin_procesar_como_foto(
    agent_cfg, mock_container, monkeypatch
) -> None:
    """Un álbum (media_group_id) NO se procesa como foto individual (sin
    process_photo ni record_photo_message). Con el slot tomado, el flush
    persiste el @album vía record_user_message y corre un turno history-derived
    (``_run_pipeline(update, None)``) — aunque no traiga caption."""
    import inaki.channels.telegram.media as media_mod

    monkeypatch.setattr(media_mod, "ALBUM_DEBOUNCE_SEC", 0.0)

    bot = _build_bot(agent_cfg, mock_container)
    bot._turns.run = AsyncMock()
    bot._reactions.react = AsyncMock()
    update = _mk_update(media_group_id="abc-123")
    context = MagicMock()

    await bot._media.handle_photo(update, context)
    # El handler solo agenda el flush (debounce) — esperarlo explícitamente.
    await bot._media.album_buffers["abc-123"].task

    mock_container.process_photo.execute.assert_not_called()
    mock_container.history.record_photo_message.assert_not_called()
    update.message.reply_photo.assert_not_called()
    # El álbum tomó el slot (privado) y lo liberó al terminar.
    mock_container.scope_registry.try_mark_busy.assert_awaited()
    mock_container.scope_registry.mark_idle.assert_awaited()
    # El @album se persiste como user message; el turno corre history-derived.
    mock_container.history.record_user_message.assert_awaited_once()
    persisted = mock_container.history.record_user_message.await_args.args[0]
    assert persisted.startswith("@album pending")  # sin repo → gather vacío
    bot._turns.run.assert_awaited_once()
    args, kwargs = bot._turns.run.call_args
    user_input = args[1] if len(args) > 1 else kwargs.get("user_input")
    assert user_input is None  # history-derived, no re-adquiere el slot


async def test_feature_disabled_process_photo_none(agent_cfg) -> None:
    container = MagicMock()
    container.identity_gate = GateAbierto()
    container.run_agent = MagicMock()
    container.run_agent.execute = AsyncMock(return_value="")
    container.history.record_photo_message = AsyncMock(return_value=0)
    container.run_agent.set_extra_system_sections = MagicMock()
    container.process_photo = None  # feature disabled

    bot = _build_bot(agent_cfg, container)
    update = _mk_update()
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    container.history.record_photo_message.assert_not_called()
    update.message.reply_text.assert_awaited_once()
    reply_text = update.message.reply_text.await_args.args[0]
    assert "no está habilitad" in reply_text.lower()


async def test_feature_disabled_en_grupo_silencio_total(agent_cfg) -> None:
    """En grupos sin process_photo wired: no responder, return silencioso.

    Evita que cada bot del grupo sin la feature inunde el chat con el aviso
    cada vez que llega una foto.
    """
    container = MagicMock()
    container.identity_gate = GateAbierto()
    container.run_agent = MagicMock()
    container.history.record_photo_message = AsyncMock(return_value=0)
    container.process_photo = None

    bot = _build_bot(agent_cfg, container)
    update = _mk_update(chat_type="group")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    container.history.record_photo_message.assert_not_called()
    update.message.reply_text.assert_not_called()


async def test_should_skip_run_agent_en_grupo_silencio_total(agent_cfg, mock_container) -> None:
    """En grupos con photos.enabled=False en runtime: return silencioso, sin aviso al chat."""
    mock_container.process_photo.execute.return_value = ProcessPhotoResult(
        text_context="",
        annotated_image=None,
        should_skip_run_agent=True,
    )
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(chat_type="group")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    mock_container.run_agent.execute.assert_not_called()
    update.message.reply_text.assert_not_called()


async def test_happy_path_private_chat_pipeline_corrido(agent_cfg, mock_container) -> None:
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(chat_type="private")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    mock_container.history.record_photo_message.assert_awaited_once()
    record_call = mock_container.history.record_photo_message.await_args
    assert record_call.args[0].startswith("@photo at ")
    assert "FOTO-uniq.jpg" in record_call.args[0]
    assert record_call.kwargs == {
        "channel": "telegram",
        "chat_id": str(update.effective_chat.id),
    }
    mock_container.process_photo.execute.assert_awaited_once()
    call_kwargs = mock_container.process_photo.execute.await_args.kwargs
    assert call_kwargs["history_id"] == 42
    assert call_kwargs["chat_type"] == "private"

    # El placeholder debe haberse enriquecido vía update_message_content (Opción C):
    # el @analysis enriquece el bloque @photo en el row 42, y luego el pipeline corre
    # en modo history-derived (sin user_input explícito).
    mock_container.history.update_message_content.assert_awaited_once()
    update_args = mock_container.history.update_message_content.await_args.args
    assert update_args[0] == 42  # history_id
    mock_container.run_agent.execute.assert_awaited_once()
    assert mock_container.run_agent.execute.await_args.args[0] is None

    # In-flight protection: el handler tomó el slot y lo liberó al terminar.
    scope = ("dev", "telegram", str(update.effective_chat.id))
    mock_container.scope_registry.try_mark_busy.assert_awaited_once_with(scope)
    mock_container.scope_registry.mark_idle.assert_awaited_once_with(scope)


async def test_privado_slot_ocupado_record_user_message_y_ack(agent_cfg, mock_container) -> None:
    """En privado con un turno en curso en este scope: la foto se procesa al
    margen, el análisis se persiste como user-msg NUEVO (no update_message_content,
    para que el drain del turno en curso lo capte vía `_drain_new_user_messages`),
    y se devuelve un ACK rápido sin disparar `_run_pipeline`.

    Esa fila nueva lleva SOLO el delta `@analysis (for <path>)`: el placeholder
    `@photo` que se persistió al principio ya es una fila `role=user` con
    `id > cursor`, o sea que el turno en curso YA la va a drenar. Repetir ahí el
    bloque completo le mostraba al LLM la misma foto dos veces.
    """
    mock_container.scope_registry.try_mark_busy = AsyncMock(return_value=False)

    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(chat_type="private")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    # process_photo se ejecuta igual — necesitamos la descripción para inyectar.
    mock_container.process_photo.execute.assert_awaited_once()

    # NO se enriquece el placeholder (porque el drain no detecta ediciones in-place)
    # — en su lugar persiste un user-msg nuevo con SOLO el análisis.
    mock_container.history.update_message_content.assert_not_called()
    mock_container.history.record_user_message.assert_awaited_once()
    delta = mock_container.history.record_user_message.await_args.args[0]
    assert "una foto de prueba" in delta
    assert delta.startswith("@analysis (for "), f"debía ser un delta, fue: {delta!r}"

    # El bloque @photo aparece UNA sola vez en todo el historial del turno: en el
    # placeholder. Si el delta lo repitiera, el drain devolvería las dos filas y
    # el LLM vería la misma foto dos veces (una sin análisis y otra con).
    mock_container.history.record_photo_message.assert_awaited_once()
    placeholder = mock_container.history.record_photo_message.await_args.args[0]
    assert placeholder.startswith("@photo ")
    assert "@photo" not in delta

    # NO se dispara execute() — el turno en curso va a drenar el enriched solo.
    mock_container.run_agent.execute.assert_not_called()

    # ACK rápido al usuario.
    update.message.reply_text.assert_awaited_once()
    ack = update.message.reply_text.await_args.args[0]
    assert "incorporo" in ack.lower() or "moment" in ack.lower()


async def test_privado_slot_ocupado_sin_analisis_no_persiste_segunda_fila(
    agent_cfg, mock_container
) -> None:
    """Sin análisis no hay delta que emitir: el placeholder ya lleva path y caption."""
    mock_container.scope_registry.try_mark_busy = AsyncMock(return_value=False)
    mock_container.process_photo.execute.return_value = ProcessPhotoResult(
        text_context="",
        annotated_image=None,
        should_skip_run_agent=False,
    )

    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(chat_type="private")

    await bot._media.handle_photo(update, MagicMock())

    mock_container.history.record_photo_message.assert_awaited_once()
    mock_container.history.record_user_message.assert_not_called()
    mock_container.history.update_message_content.assert_not_called()
    update.message.reply_text.assert_awaited_once()

    # El slot NO se libera (no lo adquirimos), pero `mark_idle` no debe llamarse.
    scope = ("dev", "telegram", str(update.effective_chat.id))
    mock_container.scope_registry.try_mark_busy.assert_awaited_once_with(scope)
    mock_container.scope_registry.mark_idle.assert_not_called()


async def test_grupo_no_consulta_scope_registry(agent_cfg, mock_container) -> None:
    """En grupos NO usamos try_mark_busy — el buffer-flush idempotente cubre
    la coalescencia. Verificamos que el handler no toca el scope_registry.
    """
    bot = _build_bot(agent_cfg, mock_container)
    bot._groups.schedule_flush = MagicMock()
    update = _mk_update(chat_type="group")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    mock_container.scope_registry.try_mark_busy.assert_not_called()
    mock_container.scope_registry.mark_idle.assert_not_called()


async def test_grupo_delega_al_buffer_flush_idempotente(agent_cfg, mock_container) -> None:
    """En grupos la foto delega al `_schedule_group_flush` (idempotente) en lugar
    de disparar `_run_pipeline` directo.

    Esto evita el race "foto + texto rápido" → dos `execute()` paralelos (uno
    del handler de foto, otro del flush programado por el texto previo). Con el
    fix, ambos paths se coalescen en un solo flush que lee la foto enriquecida
    + cualquier texto pendiente del trailing batch del historial.
    """
    bot = _build_bot(agent_cfg, mock_container)
    bot._groups.schedule_flush = MagicMock()
    bot._groups.dispara_turno = MagicMock(return_value=True)
    update = _mk_update(chat_type="group")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    call_kwargs = mock_container.process_photo.execute.await_args.kwargs
    assert call_kwargs["chat_type"] == "group"

    # El handler delega al buffer, NO ejecuta el agente directo.
    bot._groups.schedule_flush.assert_called_once_with(str(update.effective_chat.id), "group")
    mock_container.run_agent.execute.assert_not_called()


async def test_annotated_image_reply_photo_llamado(agent_cfg, mock_container) -> None:
    mock_container.process_photo.execute.return_value = ProcessPhotoResult(
        text_context="📷 Foto con caras.",
        annotated_image=b"\xff\xd8\xff",  # JPEG fake
        should_skip_run_agent=False,
    )
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update()
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    update.message.reply_photo.assert_awaited_once_with(b"\xff\xd8\xff")


async def test_sin_imagen_anotada_no_llama_reply_photo(agent_cfg, mock_container) -> None:
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update()
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    update.message.reply_photo.assert_not_called()


async def test_should_skip_run_agent_no_corre_pipeline(agent_cfg, mock_container) -> None:
    mock_container.process_photo.execute.return_value = ProcessPhotoResult(
        text_context="",
        annotated_image=None,
        should_skip_run_agent=True,
    )
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update()
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    mock_container.run_agent.execute.assert_not_called()
    update.message.reply_text.assert_awaited()


async def test_error_en_use_case_reply_error_y_reaccion_x(agent_cfg, mock_container) -> None:
    mock_container.process_photo.execute.side_effect = RuntimeError("vision crash")
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update()
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    update.message.reply_text.assert_awaited()
    reply = update.message.reply_text.await_args.args[0]
    assert "Error" in reply or "error" in reply
    # 👎 es la reacción negativa válida en el whitelist de Telegram (❌ no lo era).
    reactions_sent = [c.args[0] for c in update.message.set_reaction.await_args_list]
    assert "👎" in reactions_sent


async def test_sin_vision_local_avisa_por_el_canal_y_no_tumba_el_bot(
    agent_cfg, mock_container
) -> None:
    """Escenario: inferencia remota, sin ONNX/InsightFace en el host.

    Requisito del operador: mientras no crashee y se le avise al usuario POR EL
    CANAL QUE LO PIDIÓ, está bien que el análisis no ande. Este test fija ese
    contrato — el ``except`` de ``_handle_photo_message`` es lo único que lo
    sostiene, y sin este guard alguien podría "limpiarlo" sin enterarse.

    Es distinto del error genérico de arriba en dos cosas: usa el ``VisionError``
    real que produce la falta de la librería, y exige que el aviso mencione la
    causa (no un "algo falló" mudo).
    """
    from inaki.shared.errors import VisionError

    mock_container.process_photo.execute.side_effect = VisionError(
        "Error en detección facial (modelo 'buffalo_sc'): No module named 'insightface.app'"
    )
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update()

    # No debe propagar: si esto levanta, el handler tumba el turno del usuario.
    await bot._media.handle_photo(update, MagicMock())

    update.message.reply_text.assert_awaited()
    aviso = update.message.reply_text.await_args.args[0]
    assert "foto" in aviso.lower(), f"el aviso debe hablar de la foto; dijo: {aviso!r}"
    assert "insightface" in aviso.lower(), (
        f"el aviso debe arrastrar la causa para que el operador sepa qué falta; dijo: {aviso!r}"
    )


def test_bot_registra_handler_photo(agent_cfg, mock_container) -> None:
    """El __init__ del bot debe registrar un MessageHandler para filters.PHOTO."""
    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        from inaki.channels.telegram.bot import TelegramBot

        bot = TelegramBot(settings=agent_cfg, ports=mock_container)

    registered = [c.args[0] for c in mock_app.add_handler.call_args_list]
    photo_callbacks = [
        h.callback
        for h in registered
        if hasattr(h, "callback") and h.callback == bot._media.handle_photo
    ]
    assert len(photo_callbacks) == 1, (
        f"Se esperaba 1 handler para _handle_photo_message, encontrado {len(photo_callbacks)}"
    )


async def test_caption_se_adjunta_al_contexto_del_llm(agent_cfg, mock_container) -> None:
    """Si la foto viene con caption, éste debe aparecer en el contenido enriquecido del placeholder."""
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(caption="ese es mi gato durmiendo")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    # El contenido enriquecido se persiste vía update_message_content (segundo arg posicional).
    mock_container.history.update_message_content.assert_awaited_once()
    enriched_content = mock_container.history.update_message_content.await_args.args[1]
    assert "@caption: ese es mi gato durmiendo" in enriched_content


async def test_sin_caption_no_agrega_linea_caption(agent_cfg, mock_container) -> None:
    """Sin caption el bloque enriquecido no lleva línea @caption."""
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(caption=None)
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    mock_container.history.update_message_content.assert_awaited_once()
    enriched_content = mock_container.history.update_message_content.await_args.args[1]
    assert "@caption:" not in enriched_content
    assert "@analysis:" in enriched_content


async def test_privado_no_antepone_prefijo_sender(agent_cfg, mock_container) -> None:
    """En chat privado el contenido enriquecido NO lleva prefijo `{sender} (foto): `."""
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(chat_type="private")
    update.message.from_user = MagicMock(username="alberto", first_name="Alberto")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    enriched_content = mock_container.history.update_message_content.await_args.args[1]
    assert "(foto):" not in enriched_content
    assert not enriched_content.startswith("@alberto")


async def test_grupo_antepone_prefijo_sender_foto(agent_cfg, mock_container) -> None:
    """En grupo el contenido enriquecido arranca con `{sender} (foto):` (mismo patrón que audio)."""
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(chat_type="group")
    update.message.from_user = MagicMock(username="alberto", first_name="Alberto")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    enriched_content = mock_container.history.update_message_content.await_args.args[1]
    assert enriched_content.startswith("@alberto (Alberto) (foto):")
    # El text_context del use case sigue formando el cuerpo (línea @analysis).
    assert "una foto de prueba" in enriched_content


async def test_grupo_con_caption_prefijo_envuelve_caption(agent_cfg, mock_container) -> None:
    """En grupo con caption, el prefijo `{sender} (foto):` encabeza el bloque completo."""
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(chat_type="group", caption="ese es mi gato")
    update.message.from_user = MagicMock(username="alberto", first_name="Alberto")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    enriched_content = mock_container.history.update_message_content.await_args.args[1]
    assert enriched_content.startswith("@alberto (Alberto) (foto):")
    assert "@caption: ese es mi gato" in enriched_content


async def test_caption_incluido_en_historial(agent_cfg, mock_container) -> None:
    """El caption debe quedar registrado en el historial junto con '[foto recibida]'."""
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(caption="paisaje montañoso")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    mock_container.history.record_photo_message.assert_awaited_once()
    call_args = mock_container.history.record_photo_message.await_args.args
    assert "paisaje montañoso" in call_args[0]


async def test_bang_envia_directo_al_chat_sin_pipeline(agent_cfg, mock_container) -> None:
    """Caption con '!' → resultado del descriptor directo al chat vía
    send_html_or_plain (parte + fallback HTML: una descripción larga superaría
    los 4096 chars y reply_text crudo reventaba), pipeline NO invocado."""
    mock_container.process_photo.execute.return_value = ProcessPhotoResult(
        text_context="Texto extraído de la imagen.",
        annotated_image=None,
        should_skip_run_agent=False,
    )
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(caption="!transcribí este documento")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    mock_container.run_agent.execute.assert_not_awaited()
    # send_html_or_plain renderiza a HTML y pasa parse_mode; el texto llega íntegro.
    update.message.reply_text.assert_awaited_once()
    call = update.message.reply_text.await_args
    assert "Texto extraído de la imagen." in call.args[0]


async def test_bang_texto_largo_se_parte_en_fragmentos(agent_cfg, mock_container) -> None:
    """Una descripción '! como fotógrafo profesional' > 4096 chars debe partirse
    en varios reply_text en vez de reventar con BadRequest (bug real reportado)."""
    descripcion_larga = "Una foto espectacular. " * 300  # ~6900 chars
    mock_container.process_photo.execute.return_value = ProcessPhotoResult(
        text_context=descripcion_larga,
        annotated_image=None,
        should_skip_run_agent=False,
    )
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(caption="!describí como un fotógrafo profesional")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    # Más de un reply_text (se partió) y ningún fragmento supera el límite de Telegram.
    assert update.message.reply_text.await_count >= 2
    for call in update.message.reply_text.await_args_list:
        assert len(call.args[0]) <= 4096


async def test_bang_guarda_respuesta_en_historial(agent_cfg, mock_container) -> None:
    """Con '!', el texto se persiste con prefijo 'photo_transcription:' y el user con el bloque @photo."""
    mock_container.process_photo.execute.return_value = ProcessPhotoResult(
        text_context="Transcripción: hola mundo.",
        annotated_image=None,
        should_skip_run_agent=False,
    )
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(caption="!extraé el texto")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    # Mensaje de usuario: bloque @photo con el prompt "!" verbatim en @caption.
    user_content = mock_container.history.record_photo_message.await_args.args[0]
    assert user_content.startswith("@photo")
    assert "@caption: !extraé el texto" in user_content

    # Mensaje de asistente tiene prefijo photo_transcription:
    mock_container.history.record_assistant_message.assert_awaited_once()
    assistant_content = mock_container.history.record_assistant_message.await_args.args[0]
    assert assistant_content.startswith("photo_transcription: ")
    assert "Transcripción: hola mundo." in assistant_content


async def test_bang_pasa_scene_prompt_al_use_case(agent_cfg, mock_container) -> None:
    """Con '!texto', 'texto' llega como scene_prompt al use case."""
    bot = _build_bot(agent_cfg, mock_container)
    update = _mk_update(caption="!transcribí este recibo")
    context = MagicMock()

    await bot._media.handle_photo(update, context)

    call_kwargs = mock_container.process_photo.execute.await_args.kwargs
    assert call_kwargs.get("scene_prompt") == "transcribí este recibo"
    assert call_kwargs.get("analysis_only") is False


def test_photo_handler_registrado_antes_que_texto(agent_cfg, mock_container) -> None:
    """El handler de fotos debe registrarse antes que el de texto."""
    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        from inaki.channels.telegram.bot import TelegramBot

        bot = TelegramBot(settings=agent_cfg, ports=mock_container)

    registered = [c.args[0] for c in mock_app.add_handler.call_args_list]
    text_indices = [
        i
        for i, h in enumerate(registered)
        if hasattr(h, "callback") and h.callback == bot._handle_message
    ]
    photo_indices = [
        i
        for i, h in enumerate(registered)
        if hasattr(h, "callback") and h.callback == bot._media.handle_photo
    ]
    assert photo_indices, "No se registró el handler de foto"
    assert text_indices, "No se registró el handler de texto"
    assert max(photo_indices) < min(text_indices), (
        f"Photo handler {photo_indices} debe registrarse antes que text handler {text_indices}"
    )


# ---------------------------------------------------------------------------
# Emisión de eventos broadcast desde el handler de foto (Phase 3.3)
# ---------------------------------------------------------------------------


def _mk_agent_cfg_con_emit_photo() -> MagicMock:
    """AgentConfig con telegram.broadcast.emit.user_input_photo=true."""
    cfg = MagicMock()
    cfg.id = "agente_a"
    cfg.name = "Inaki"
    cfg.description = "Asistente"
    cfg.telegram = TelegramChannelSettings(
        token="dummy-token",
        # 99 = chat_id default de _mk_update — autoriza los tests de grupo.
        allowed_chat_ids=("99",),
        reactions=True,
        voice_enabled=False,
        groups=TelegramGroupSettings(
            behavior="mention",
        ),
        emit=TelegramEmitFlags(
            assistant_response=True,
            user_input_photo=True,
            user_input_voice=False,
        ),
    )
    cfg.transcription = None
    cfg.workspace_path = "/tmp/inaki-test-ws-photo"
    cfg.delegation = MagicMock()
    cfg.delegation.enabled = False
    return cfg


async def test_handle_photo_grupo_dispara_emit_event_user_input_photo(mock_container):
    """En chat grupal con flag user_input_photo=true, el handler dispara _emit_event."""
    cfg = _mk_agent_cfg_con_emit_photo()

    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        from inaki.channels.telegram.bot import TelegramBot

        bot = TelegramBot(settings=cfg, ports=mock_container, broadcast_emitter=None)

    # Spy sobre _emit_event para verificar argumentos sin depender del emitter real
    bot._egress.emit = AsyncMock()

    update = _mk_update(chat_type="group")
    update.message.from_user = MagicMock(username="alberto", first_name="Alberto")
    context = MagicMock()

    await bot._media.handle_photo(update, context)
    # Dar chance a las tareas async pendientes (asyncio.ensure_future)
    import asyncio

    await asyncio.sleep(0)

    # Buscar la llamada con event_type="user_input_photo"
    photo_calls = [
        c
        for c in bot._egress.emit.await_args_list
        if c.kwargs.get("event_type") == "user_input_photo"
    ]
    assert len(photo_calls) == 1, (
        f"Esperaba 1 llamada user_input_photo, hubo {len(photo_calls)}: "
        f"{bot._egress.emit.await_args_list}"
    )
    photo_call = photo_calls[0]
    assert photo_call.kwargs["chat_id"] == "99"
    assert photo_call.kwargs["sender"] == "@alberto (Alberto)"
    # El content del broadcast es el text_context crudo (sin prefijo de sender):
    # los receptores aplican `_format_history_prefix` que antepone "{sender} (foto): ".
    assert "una foto de prueba" in photo_call.kwargs["content"]
    assert not photo_call.kwargs["content"].startswith("@alberto (Alberto) (foto):")


async def test_handle_photo_modo_bang_emite_user_input_photo_sin_assistant_response():
    """Modo `!`: emite user_input_photo y NO dispara pipeline (sin assistant_response)."""
    cfg = _mk_agent_cfg_con_emit_photo()

    container = MagicMock()

    container.identity_gate = GateAbierto()
    container.process_photo = AsyncMock()
    container.process_photo.execute.return_value = ProcessPhotoResult(
        text_context="texto extraído de la foto",
        annotated_image=None,
        should_skip_run_agent=False,
    )
    container.run_agent = MagicMock()
    container.run_agent.execute = AsyncMock(return_value="no debería llamarse")
    container.history.record_photo_message = AsyncMock(return_value=42)
    container.history.record_assistant_message = AsyncMock()
    container.history.update_message_content = AsyncMock()
    container.run_agent.set_extra_system_sections = MagicMock()
    container.telegram_file_repo = None
    container.telegram_file_downloader = None

    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        from inaki.channels.telegram.bot import TelegramBot

        bot = TelegramBot(settings=cfg, ports=container, broadcast_emitter=None)

    bot._egress.emit = AsyncMock()
    # El modo `!` es una orden al bot: en grupo solo aplica si el mensaje dispara turno.
    bot._groups.dispara_turno = MagicMock(return_value=True)

    update = _mk_update(chat_type="group", caption="!transcribí esto")
    update.message.from_user = MagicMock(username="alberto", first_name="Alberto")
    context = MagicMock()

    await bot._media.handle_photo(update, context)
    import asyncio

    await asyncio.sleep(0)

    # Pipeline NO se dispara en modo `!` — assistant_response NO se emite
    container.run_agent.execute.assert_not_called()
    # record_assistant_message SÍ se llama (escribe el text_context al historial)
    container.history.record_assistant_message.assert_awaited_once()

    # Solo user_input_photo emitido — no assistant_response
    photo_calls = [
        c
        for c in bot._egress.emit.await_args_list
        if c.kwargs.get("event_type") == "user_input_photo"
    ]
    assistant_calls = [
        c
        for c in bot._egress.emit.await_args_list
        if c.kwargs.get("event_type") == "assistant_response"
    ]
    assert len(photo_calls) == 1
    assert len(assistant_calls) == 0
    assert photo_calls[0].kwargs["content"] == "texto extraído de la foto"
    assert photo_calls[0].kwargs["sender"] == "@alberto (Alberto)"


async def test_grupo_sin_mencion_persiste_la_foto_sin_turno(agent_cfg, mock_container) -> None:
    """Modo ``mention`` sin mención: la foto se analiza y su bloque enriquecido
    queda en el historial como contexto, pero no hay flush ni reacción."""
    bot = _build_bot(agent_cfg, mock_container)
    bot._groups.schedule_flush = MagicMock()
    bot._groups.dispara_turno = MagicMock(return_value=False)
    update = _mk_update(chat_type="group")

    await bot._media.handle_photo(update, MagicMock())

    mock_container.history.record_photo_message.assert_awaited_once()
    mock_container.history.update_message_content.assert_awaited_once()
    bot._groups.schedule_flush.assert_not_called()
    mock_container.run_agent.execute.assert_not_called()
    update.message.set_reaction.assert_not_awaited()
