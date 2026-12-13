"""Tests para TelegramChannelOutbound."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from telegram.constants import ParseMode
from telegram.error import BadRequest

from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.channels.telegram.outbound import TelegramChannelOutbound
from inaki.shared.message import Role

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_bot() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def fake_history() -> AsyncMock:
    return AsyncMock()


def _adapter(
    bot,
    history: AsyncMock,
    agent_id: str = "agente-x",
) -> TelegramChannelOutbound:
    return TelegramChannelOutbound(
        get_telegram_bot=lambda: bot,
        history=history,
        agent_id=agent_id,
    )


def _file(tmp_path: Path, name: str = "foto.jpg") -> Path:
    p = tmp_path / name
    p.write_bytes(b"\xff\xd8\xff")  # magic JPEG mínimo
    return p


# ---------------------------------------------------------------------------
# TEXT — happy path + persistencia
# ---------------------------------------------------------------------------


async def test_text_calls_send_message_and_persists(fake_bot, fake_history):
    adapter = _adapter(fake_bot, fake_history)

    await adapter.send(chat_id="-100", kind=OutboundKind.TEXT, text="hola che")

    fake_bot.send_message.assert_awaited_once_with(chat_id=-100, text="hola che")

    # Verifica que se persistió en historial
    fake_history.append.assert_awaited_once()
    args = fake_history.append.call_args
    assert args.args[0] == "agente-x"
    msg = args.args[1]
    assert msg.role == Role.ASSISTANT
    assert msg.content == "hola che"
    assert args.kwargs["channel"] == "telegram"
    assert args.kwargs["chat_id"] == "-100"


async def test_empty_text_raises_value_error(fake_bot, fake_history):
    adapter = _adapter(fake_bot, fake_history)

    with pytest.raises(ValueError, match="vacío"):
        await adapter.send(chat_id="42", kind=OutboundKind.TEXT, text="   ")

    fake_bot.send_message.assert_not_awaited()
    fake_history.append.assert_not_awaited()


async def test_text_none_raises_value_error(fake_bot, fake_history):
    adapter = _adapter(fake_bot, fake_history)

    with pytest.raises(ValueError, match="vacío"):
        await adapter.send(chat_id="42", kind=OutboundKind.TEXT, text=None)


# ---------------------------------------------------------------------------
# PHOTO — happy path + persistencia
# ---------------------------------------------------------------------------


async def test_photo_calls_send_photo_and_persists(fake_bot, fake_history, tmp_path):
    adapter = _adapter(fake_bot, fake_history)
    photo = _file(tmp_path)

    await adapter.send(
        chat_id="-100",
        kind=OutboundKind.PHOTO,
        sources=[photo],
        caption="linda foto",
    )

    fake_bot.send_photo.assert_awaited_once()
    kwargs = fake_bot.send_photo.call_args.kwargs
    assert kwargs["chat_id"] == -100
    assert kwargs["caption"] == "linda foto"
    # El handle debe haberse cerrado
    assert kwargs["photo"].closed is True

    # Historial con caption
    fake_history.append.assert_awaited_once()
    msg = fake_history.append.call_args.args[1]
    assert msg.content == "linda foto"


async def test_voice_calls_send_voice_and_persists(fake_bot, fake_history, tmp_path):
    adapter = _adapter(fake_bot, fake_history)
    note = tmp_path / "nota.ogg"
    note.write_bytes(b"OggS")

    await adapter.send(
        chat_id="-100",
        kind=OutboundKind.VOICE,
        sources=[note],
        caption="escuchá esto",
    )

    fake_bot.send_voice.assert_awaited_once()
    fake_bot.send_audio.assert_not_called()
    kwargs = fake_bot.send_voice.call_args.kwargs
    assert kwargs["chat_id"] == -100
    assert kwargs["caption"] == "escuchá esto"
    assert kwargs["voice"].closed is True
    msg = fake_history.append.call_args.args[1]
    assert msg.content == "escuchá esto"


async def test_audio_still_calls_send_audio(fake_bot, fake_history, tmp_path):
    adapter = _adapter(fake_bot, fake_history)
    song = tmp_path / "tema.mp3"
    song.write_bytes(b"ID3")

    await adapter.send(chat_id="-100", kind=OutboundKind.AUDIO, sources=[song])

    fake_bot.send_audio.assert_awaited_once()
    fake_bot.send_voice.assert_not_called()


async def test_photo_without_caption_persists_empty_string(fake_bot, fake_history, tmp_path):
    adapter = _adapter(fake_bot, fake_history)
    photo = _file(tmp_path)

    await adapter.send(chat_id="42", kind=OutboundKind.PHOTO, sources=[photo])

    msg = fake_history.append.call_args.args[1]
    assert msg.content == ""


async def test_photo_multiple_sources_raises_value_error(fake_bot, fake_history, tmp_path):
    adapter = _adapter(fake_bot, fake_history)
    a = _file(tmp_path, "a.jpg")
    b = _file(tmp_path, "b.jpg")

    with pytest.raises(ValueError, match="exactamente 1 source"):
        await adapter.send(chat_id="42", kind=OutboundKind.PHOTO, sources=[a, b])

    fake_bot.send_photo.assert_not_awaited()


async def test_photo_nonexistent_file_raises_file_not_found(fake_bot, fake_history, tmp_path):
    adapter = _adapter(fake_bot, fake_history)

    with pytest.raises(FileNotFoundError):
        await adapter.send(
            chat_id="42", kind=OutboundKind.PHOTO, sources=[tmp_path / "no-existe.jpg"]
        )

    fake_history.append.assert_not_awaited()


# ---------------------------------------------------------------------------
# ALBUM con 1 foto — delega a PHOTO
# ---------------------------------------------------------------------------


async def test_album_single_file_delegates_to_photo(fake_bot, fake_history, tmp_path):
    adapter = _adapter(fake_bot, fake_history)
    photo = _file(tmp_path, "una.jpg")

    await adapter.send(
        chat_id="-100",
        kind=OutboundKind.ALBUM,
        sources=[photo],
        caption="sola",
    )

    # Debe haber usado send_photo, no send_media_group
    fake_bot.send_photo.assert_awaited_once()
    fake_bot.send_media_group.assert_not_awaited()
    fake_history.append.assert_awaited_once()


# ---------------------------------------------------------------------------
# ALBUM con 3 fotos — send_media_group
# ---------------------------------------------------------------------------


async def test_album_multiples_llama_send_media_group(fake_bot, fake_history, tmp_path):
    adapter = _adapter(fake_bot, fake_history)
    photos = [_file(tmp_path, f"{i}.jpg") for i in range(3)]

    await adapter.send(
        chat_id="-100",
        kind=OutboundKind.ALBUM,
        sources=photos,
        caption="las tres",
    )

    fake_bot.send_media_group.assert_awaited_once()
    kwargs = fake_bot.send_media_group.call_args.kwargs
    assert kwargs["chat_id"] == -100
    media = kwargs["media"]
    assert len(media) == 3
    # El caption va en la primera foto
    assert media[0].caption == "las tres"
    assert getattr(media[1], "caption", None) is None

    # Historial con caption
    msg = fake_history.append.call_args.args[1]
    assert msg.content == "las tres"


async def test_empty_album_raises_value_error(fake_bot, fake_history):
    adapter = _adapter(fake_bot, fake_history)

    with pytest.raises(ValueError, match="al menos 1 source"):
        await adapter.send(chat_id="42", kind=OutboundKind.ALBUM, sources=[])

    fake_history.append.assert_not_awaited()


async def test_album_nonexistent_file_raises_file_not_found(fake_bot, fake_history, tmp_path):
    adapter = _adapter(fake_bot, fake_history)
    a = _file(tmp_path, "a.jpg")

    with pytest.raises(FileNotFoundError):
        await adapter.send(
            chat_id="42",
            kind=OutboundKind.ALBUM,
            sources=[a, tmp_path / "no-existe.jpg"],
        )

    fake_bot.send_media_group.assert_not_awaited()
    fake_history.append.assert_not_awaited()


# ---------------------------------------------------------------------------
# Validación: kind no soportado
# ---------------------------------------------------------------------------


async def test_unsupported_kind_raises_value_error(fake_bot, fake_history):
    """Verificación defensiva — OutboundKind tiene todos los values soportados,
    pero el adapter debe rechazar kinds futuros que no estén en capabilities()."""
    adapter = _adapter(fake_bot, fake_history)

    # Creamos un kind "fantasma" que no está en capabilities
    # usando un mock que simule el comportamiento
    from unittest.mock import MagicMock

    invalid_kind = MagicMock(spec=OutboundKind)
    invalid_kind.__class__ = OutboundKind

    # Workaround: parcheamos capabilities para devolver un set vacío
    original_capabilities = adapter.capabilities

    def empty_capabilities():
        return set()

    adapter.capabilities = empty_capabilities  # type: ignore[method-assign]

    with pytest.raises(ValueError, match="no soporta"):
        await adapter.send(chat_id="42", kind=OutboundKind.TEXT, text="hola")

    # Restaurar
    adapter.capabilities = original_capabilities  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# Bot None
# ---------------------------------------------------------------------------


async def test_bot_none_raises_runtime_error(fake_history, tmp_path):
    adapter = TelegramChannelOutbound(
        get_telegram_bot=lambda: None,
        history=fake_history,
        agent_id="agente-x",
    )

    with pytest.raises(RuntimeError, match="Telegram no está disponible"):
        await adapter.send(chat_id="42", kind=OutboundKind.TEXT, text="hola")

    fake_history.append.assert_not_awaited()


async def test_bot_none_in_photo_raises_runtime_error(fake_history, tmp_path):
    adapter = TelegramChannelOutbound(
        get_telegram_bot=lambda: None,
        history=fake_history,
        agent_id="agente-x",
    )
    photo = _file(tmp_path)

    with pytest.raises(RuntimeError, match="Telegram no está disponible"):
        await adapter.send(chat_id="42", kind=OutboundKind.PHOTO, sources=[photo])

    fake_history.append.assert_not_awaited()


# ---------------------------------------------------------------------------
# chat_id inválido
# ---------------------------------------------------------------------------


async def test_non_integer_chat_id_raises_value_error(fake_bot, fake_history):
    adapter = _adapter(fake_bot, fake_history)

    with pytest.raises(ValueError, match="entero"):
        await adapter.send(chat_id="no-es-entero", kind=OutboundKind.TEXT, text="hola")


# ---------------------------------------------------------------------------
# record_history — dueño único del rastro (outbound-send-single-owner)
# ---------------------------------------------------------------------------


async def test_record_history_false_sends_but_does_not_persist(fake_bot, fake_history, tmp_path):
    """El caller ya es dueño del rastro (el tool loop persiste la tool call):
    el adapter envía igual pero NO agrega su fila — duplicaría, y caería DENTRO
    del grupo protocolar del turno."""
    adapter = _adapter(fake_bot, fake_history)
    photo = _file(tmp_path)

    await adapter.send(
        chat_id="42",
        kind=OutboundKind.PHOTO,
        sources=[photo],
        caption="mirá esto",
        record_history=False,
    )

    fake_bot.send_photo.assert_awaited_once()
    fake_history.append.assert_not_awaited()


async def test_record_history_true_is_the_default(fake_bot, fake_history):
    """Fuera de un turno (scheduler, REST admin) nadie más registra: el adapter
    sigue siendo el dueño sin que el caller tenga que pedirlo."""
    adapter = _adapter(fake_bot, fake_history)

    await adapter.send(chat_id="42", kind=OutboundKind.TEXT, text="hola")

    fake_history.append.assert_awaited_once()


# ---------------------------------------------------------------------------
# capabilities
# ---------------------------------------------------------------------------


def test_capabilities_includes_all_kinds(fake_bot, fake_history):
    adapter = _adapter(fake_bot, fake_history)
    caps = adapter.capabilities()

    for kind in OutboundKind:
        assert kind in caps, f"Se esperaba {kind} en capabilities()"


# ---------------------------------------------------------------------------
# ALBUM — formateo del caption (el único que no pasa por bot.send_photo)
# ---------------------------------------------------------------------------


async def test_album_renders_caption_to_html(fake_bot, fake_history, tmp_path):
    """El caption del álbum viaja en el primer InputMediaPhoto, no como kwarg.

    Por eso este camino repite el renderizado en vez de heredarlo de
    ``TelegramBot.send_photo``: si no, el álbum sería el único que sigue
    mostrando los asteriscos crudos.
    """
    adapter = _adapter(fake_bot, fake_history)
    photos = [_file(tmp_path, f"{i}.jpg") for i in range(3)]

    await adapter.send(
        chat_id="-100",
        kind=OutboundKind.ALBUM,
        sources=photos,
        caption="las **tres** fotos",
    )

    media = fake_bot.send_media_group.call_args.kwargs["media"]
    assert media[0].caption == "las <b>tres</b> fotos"
    assert media[0].parse_mode == ParseMode.HTML
    assert getattr(media[1], "caption", None) is None, "Solo la primera lleva caption"

    # El historial guarda el caption CRUDO: es el texto del dominio, no HTML de transporte.
    msg = fake_history.append.call_args.args[1]
    assert msg.content == "las **tres** fotos"


async def test_album_fallback_rewinds_all_handles(fake_bot, fake_history, tmp_path):
    """Si Telegram rechaza el caption HTML, el reintento va crudo y con los ficheros enteros.

    ``InputMediaPhoto`` lee el handle al CONSTRUIRSE (lo envuelve en un
    ``InputFile``), no al enviarse. Sin el ``seek(0)`` previo, el álbum del
    reintento se armaría con tres ficheros VACÍOS: el usuario recibiría el
    caption bien formateado y las fotos rotas.
    """
    adapter = _adapter(fake_bot, fake_history)
    photos = [_file(tmp_path, f"{i}.jpg") for i in range(3)]
    uploaded: list[list[bytes]] = []

    async def reject_once(*, chat_id, media):
        uploaded.append([m.media.input_file_content for m in media])
        if len(uploaded) == 1:
            raise BadRequest("Can't parse entities: unsupported start tag")

    fake_bot.send_media_group = AsyncMock(side_effect=reject_once)

    await adapter.send(
        chat_id="-100",
        kind=OutboundKind.ALBUM,
        sources=photos,
        caption="roto **abierto",
    )

    assert fake_bot.send_media_group.await_count == 2
    media = fake_bot.send_media_group.call_args.kwargs["media"]
    assert media[0].caption == "roto **abierto", "El reintento manda el caption crudo"
    assert media[0].parse_mode is None
    assert uploaded[1] == uploaded[0], "El reintento debe subir los mismos bytes"
    assert all(b for b in uploaded[1]), "Ningún fichero puede subirse vacío"


async def test_album_badrequest_unrelated_to_parsing_propagates(fake_bot, fake_history, tmp_path):
    """Un chat inexistente no se disfraza de problema de formato."""
    adapter = _adapter(fake_bot, fake_history)
    photos = [_file(tmp_path, f"{i}.jpg") for i in range(3)]
    fake_bot.send_media_group = AsyncMock(side_effect=BadRequest("Chat not found"))

    with pytest.raises(BadRequest, match="Chat not found"):
        await adapter.send(
            chat_id="-100",
            kind=OutboundKind.ALBUM,
            sources=photos,
            caption="las **tres**",
        )

    assert fake_bot.send_media_group.await_count == 1, "No debe reintentar"
    fake_history.append.assert_not_awaited(), "Un envío fallido no se persiste"
