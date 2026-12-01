"""La compuerta corre ANTES de persistir, transcribir, descargar o disparar un turno.

Un remitente privado sin vínculo (CI-2) recibe "No te conozco" y NADA más: cero filas en
``history.db``, cero llamadas al transcriptor / visión / repo de ficheros / downloader, y el
camino ocupado (mensaje durante un turno) tampoco lo persiste. Un vinculado sí corre el turno,
con la identidad ``("user", id)``.
"""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock, patch

from inaki.shared.identity import IdentityScope
from tests.channels.telegram.conftest import ANA

NO_CONOZCO = "No te conozco. Mandame tu token de registro."


def _update(**mensaje: object) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = 7
    update.effective_user.username = "ana"
    update.effective_chat.id = 7
    update.effective_chat.type = "private"
    update.effective_chat.send_message = AsyncMock()
    update.message.chat.type = "private"
    update.message.text = None
    update.message.caption = None
    update.message.media_group_id = None
    for atributo in ("voice", "audio", "video_note", "video", "document", "photo"):
        setattr(update.message, atributo, None)
    update.message.reply_text = AsyncMock()
    update.message.set_reaction = AsyncMock()
    for clave, valor in mensaje.items():
        setattr(update.message, clave, valor)
    return update


def _ports_con_adaptadores(ports: MagicMock) -> None:
    """Todo lo que un media NO vinculado jamás debe tocar."""
    ports.transcribe_audio = MagicMock()
    ports.transcribe_audio.execute = AsyncMock()
    ports.process_photo = MagicMock()
    ports.process_photo.execute = AsyncMock()
    ports.telegram_file_repo = MagicMock()
    ports.telegram_file_repo.save = AsyncMock()
    ports.telegram_file_downloader = MagicMock()
    ports.telegram_file_downloader.download = AsyncMock()
    ports.history = MagicMock()


def _nada_se_toco(ports: MagicMock, update: MagicMock) -> None:
    assert ports.history.method_calls == [], "no debe escribirse history.db"
    assert ports.transcribe_audio.execute.await_count == 0
    assert ports.process_photo.execute.await_count == 0
    assert ports.telegram_file_repo.method_calls == []
    assert ports.telegram_file_downloader.method_calls == []
    assert ports.run_agent.execute.await_count == 0
    assert ports.scope_registry.try_mark_busy.await_count == 0
    update.effective_chat.send_message.assert_awaited_once_with(NO_CONOZCO)


async def test_voz_no_vinculado_no_transcribe_ni_guarda(make_bot) -> None:
    bot, ports = make_bot(voice_enabled=True)
    _ports_con_adaptadores(ports)
    voz = MagicMock(file_id="f1", file_unique_id="u1", file_size=100, mime_type="audio/ogg")
    update = _update(voice=voz)

    await bot._media.handle_voice(update, MagicMock())

    _nada_se_toco(ports, update)


async def test_foto_no_vinculado_no_toca_history_ni_file_repo(make_bot) -> None:
    bot, ports = make_bot()
    _ports_con_adaptadores(ports)
    foto = MagicMock(file_id="f1", file_unique_id="u1", file_size=100)
    update = _update(photo=[foto], caption="mirá")

    await bot._media.handle_photo(update, MagicMock())

    _nada_se_toco(ports, update)


async def test_album_no_vinculado_no_abre_buffer_ni_guarda(make_bot) -> None:
    bot, ports = make_bot()
    _ports_con_adaptadores(ports)
    foto = MagicMock(file_id="f1", file_unique_id="u1", file_size=100)
    update = _update(photo=[foto], media_group_id="g1")

    await bot._media.handle_photo(update, MagicMock())

    _nada_se_toco(ports, update)
    assert bot._media.album_buffers == {}


async def test_fichero_no_vinculado_igual(make_bot) -> None:
    bot, ports = make_bot()
    _ports_con_adaptadores(ports)
    documento = MagicMock(
        file_id="f1", file_unique_id="u1", file_name="a.pdf", mime_type="application/pdf"
    )
    update = _update(document=documento, caption="leé esto")

    await bot._media.handle_silent_media(update, MagicMock())

    _nada_se_toco(ports, update)


async def test_audio_disfrazado_de_documento_no_vinculado_igual(make_bot) -> None:
    bot, ports = make_bot()
    _ports_con_adaptadores(ports)
    documento = MagicMock(
        file_id="f1", file_unique_id="u1", file_name="a.mp3", mime_type="audio/mpeg"
    )
    update = _update(document=documento)

    await bot._media.handle_silent_media(update, MagicMock())

    _nada_se_toco(ports, update)


async def test_texto_no_vinculado_cero_filas(make_bot) -> None:
    bot, ports = make_bot()
    _ports_con_adaptadores(ports)
    update = _update(text="hola, ¿estás?")

    with patch("inaki.channels.telegram.bot.telegram_update_to_input", return_value="hola"):
        await bot._handle_message(update, MagicMock())

    _nada_se_toco(ports, update)


async def test_busy_path_no_persiste_no_vinculado(make_bot, fake_identity_gate) -> None:
    """Con un turno en curso el mensaje de un vinculado se persiste (in-flight); el de un
    no vinculado, nunca."""
    bot, ports = make_bot()
    ports.scope_registry.try_mark_busy = AsyncMock(return_value=False)

    desconocido = _update(text="meté esto en tu contexto")
    with patch("inaki.channels.telegram.bot.telegram_update_to_input", return_value="x"):
        await bot._handle_message(desconocido, MagicMock())
    ports.history.record_user_message.assert_not_awaited()
    ports.scope_registry.try_mark_busy.assert_not_awaited()

    fake_identity_gate.registrar("telegram", "7", ANA)
    conocido = _update(text="sí, este")
    with patch("inaki.channels.telegram.bot.telegram_update_to_input", return_value="sí, este"):
        await bot._handle_message(conocido, MagicMock())
    ports.history.record_user_message.assert_awaited_once()


async def test_vinculado_turno_con_identidad_user(
    make_bot: Callable[..., tuple], fake_identity_gate
) -> None:
    fake_identity_gate.registrar("telegram", "7", ANA)
    bot, ports = make_bot()
    update = _update(text="hola")

    with patch("inaki.channels.telegram.bot.telegram_update_to_input", return_value="hola"):
        await bot._handle_message(update, MagicMock())

    kwargs = ports.run_agent.execute.await_args.kwargs
    assert kwargs["identidad"] == IdentityScope("user", "ana")
    assert kwargs["es_operador"] is False
    update.effective_chat.send_message.assert_not_awaited()


async def test_vinculado_sin_agente_no_persiste_ni_corre(make_bot, fake_identity_gate) -> None:
    from inaki.kernel.domain.identity import Rol, UsuarioResuelto

    fake_identity_gate.registrar(
        "telegram",
        "7",
        UsuarioResuelto(usuario_id="ana", nombre="Ana", rol=Rol.INVITADO, agentes=("otro",)),
    )
    bot, ports = make_bot()
    update = _update(text="hola")

    with patch("inaki.channels.telegram.bot.telegram_update_to_input", return_value="hola"):
        await bot._handle_message(update, MagicMock())

    ports.run_agent.execute.assert_not_awaited()
    ports.history.record_user_message.assert_not_awaited()
    update.effective_chat.send_message.assert_awaited_once_with(
        "Este agente no está habilitado para tu usuario."
    )
