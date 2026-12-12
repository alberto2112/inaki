"""Camino dorado 2: un mensaje de Telegram atraviesa el canal hasta el historial.

Protege lo que las fases 3 (egress único) y 4 (canal Telegram vertical) mueven:
el ``TelegramBot`` real, armado con los builders reales del composition root,
recibe un ``Update`` de chat privado, corre el turno con el agente REAL y
responde al chat; el historial queda en el scope ``(telegram, chat_id)``.

Solo se falsea la API de Telegram (``Application`` de PTB y el ``Update``).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from .conftest import AGENT_ID, LLM_RESPONSE, USER_ID, FakeLLM


def _private_update(text: str) -> MagicMock:
    update = MagicMock()
    update.effective_user.id = int(USER_ID)
    update.effective_chat.id = int(USER_ID)
    update.effective_chat.type = "private"
    update.message.chat.id = int(USER_ID)
    update.message.chat.type = "private"
    update.message.text = text
    update.message.location = None
    update.message.from_user.id = int(USER_ID)
    update.message.from_user.username = "alberto"
    update.message.from_user.first_name = "Alberto"
    update.message.from_user.last_name = None
    update.message.reply_text = AsyncMock(return_value=None)
    update.message.set_reaction = AsyncMock(return_value=None)
    return update


@pytest.fixture
def bot(app_container):
    """``TelegramBot`` real con settings y ports salidos de los builders del container."""
    from inaki.channels.telegram.bot import TelegramBot
    from inaki.channels.telegram.wiring import build_telegram_bot_ports, build_telegram_bot_settings
    from tests.channels.telegram.conftest import OpenGate

    agent = app_container.get_agent(AGENT_ID)
    with patch("inaki.channels.telegram.bot.Application"):
        return TelegramBot(
            build_telegram_bot_settings(agent.agent_config),
            build_telegram_bot_ports(agent, OpenGate()),
        )


async def test_private_message_replies_and_persists(
    home: Path, bot, external_edges: FakeLLM
) -> None:
    update = _private_update("¿qué hora es?")

    await bot._handle_message(update, context=None)

    update.message.reply_text.assert_awaited()
    sent_text = update.message.reply_text.await_args.args[0]
    assert LLM_RESPONSE in sent_text

    call = external_edges.calls[0]
    assert call["messages"][-1].content == "¿qué hora es?"
    # La identidad del remitente llega al prompt vía {{CHANNEL.*}}.
    assert "Alberto" in call["system_prompt"]

    with sqlite3.connect(home / "data" / "history.db") as conn:
        rows = conn.execute(
            "SELECT role, content, channel, chat_id FROM history ORDER BY id"
        ).fetchall()
    assert rows == [
        ("user", "¿qué hora es?", "telegram", USER_ID),
        ("assistant", LLM_RESPONSE, "telegram", USER_ID),
    ]


async def test_unlinked_user_does_not_fire_turn(bot, external_edges: FakeLLM) -> None:
    bot._ports.identity_gate.unlinked.add("999")
    update = _private_update("hola")
    update.effective_user.id = 999
    update.message.from_user.id = 999
    update.effective_chat.send_message = AsyncMock()

    await bot._handle_message(update, context=None)

    update.message.reply_text.assert_not_awaited()
    update.effective_chat.send_message.assert_awaited_once_with(
        "No te conozco. Mandame tu token de registro."
    )
    assert external_edges.calls == []
