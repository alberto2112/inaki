"""``/reload`` de Telegram pide el reload manual y avisa qué descarta (config-set-efimero).

Extiende un slash existente (panel del OPERADOR, determinista, sin LLM). Pide el reload
ANTES de responder para poder informar los descartados; el drenaje de ``IChannel.stop()``
espera a este handler en vuelo, así que la respuesta llega igual.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.channels.telegram.bot import TelegramBot
from inaki.channels.telegram.ports import TelegramChannelSettings
from tests.channels.telegram.conftest import OpenGate


def _ports() -> MagicMock:
    ports = MagicMock()
    ports.identity_gate = OpenGate(operators=("12345",), unlinked=("99999", "999"))
    return ports


def _bot(reloader) -> TelegramBot:
    cfg = MagicMock()
    cfg.id = "dev"
    cfg.telegram = TelegramChannelSettings(token="dummy-token", reactions=False)
    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        return TelegramBot(settings=cfg, ports=_ports(), reloader=reloader)


def _update(user_id: int = 12345) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = user_id
    update.message.reply_text = AsyncMock()
    return update


@pytest.fixture
def reloader() -> MagicMock:
    r = MagicMock()
    r.request_reload.return_value = []
    return r


async def test_reload_replies_with_the_discarded(reloader):
    reloader.request_reload.return_value = ["dev: llm.model = 'x'", "dev: llm.temperature = 0.3"]
    update = _update()

    await _bot(reloader)._commands.cmd_reload(update, MagicMock())

    reloader.request_reload.assert_called_once_with()
    update.message.reply_text.assert_awaited_once()
    text = update.message.reply_text.await_args.args[0]
    assert text.startswith("Reiniciando daemon...")
    assert "Se descartan los cambios de runtime" in text
    assert "dev: llm.model = 'x'" in text
    assert "dev: llm.temperature = 0.3" in text


async def test_reload_without_discarded_replies_the_usual_message(reloader):
    update = _update()

    await _bot(reloader)._commands.cmd_reload(update, MagicMock())

    reloader.request_reload.assert_called_once_with()
    update.message.reply_text.assert_awaited_once_with("Reiniciando daemon...")


async def test_reload_from_unlisted_user_does_nothing(reloader):
    update = _update(user_id=999)

    await _bot(reloader)._commands.cmd_reload(update, MagicMock())

    reloader.request_reload.assert_not_called()
    update.message.reply_text.assert_not_awaited()


async def test_reload_without_reloader_warns_unavailable():
    update = _update()

    await _bot(None)._commands.cmd_reload(update, MagicMock())

    text = update.message.reply_text.await_args.args[0]
    assert "Reload no disponible" in text
