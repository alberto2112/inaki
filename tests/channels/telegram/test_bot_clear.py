"""Tests para _cmd_clear del TelegramBot — verifica que usa la API pública clear_history().

Cubre tareas 7.1, 7.2:
  - _handle_clear llama history.clear_history() (API pública)
  - NO accede a run_agent._history.clear(...) (privado)
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.channels.telegram.ports import TelegramChannelSettings
from tests.channels.telegram.conftest import GateAbierto


@pytest.fixture
def mock_container() -> MagicMock:
    """Mock de AgentContainer con run_agent que expone clear_history()."""
    container = MagicMock()
    container.history.clear_history = AsyncMock(return_value=None)
    container.identity_gate = GateAbierto(operadores=("12345",), desvinculados=("99999", "999"))
    return container


@pytest.fixture
def agent_cfg() -> MagicMock:
    """Mock de AgentConfig con id y channels.telegram."""
    cfg = MagicMock()
    cfg.id = "dev"
    cfg.name = "Inaki"
    cfg.description = "Asistente"
    cfg.telegram = TelegramChannelSettings(token="dummy-token", reactions=False)
    return cfg


@pytest.fixture
def bot(agent_cfg, mock_container):
    """TelegramBot con mocks, sin conexión real a Telegram."""
    from unittest.mock import patch

    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app
        from inaki.channels.telegram.bot import TelegramBot

        return TelegramBot(settings=agent_cfg, ports=mock_container)


async def test_cmd_clear_llama_clear_history_api_publica(bot, mock_container) -> None:
    """_cmd_clear llama history.clear_history() — la API pública, no el atributo privado."""
    # Preparar update y context
    update = MagicMock()
    update.effective_user.id = 12345
    update.message.reply_text = AsyncMock()
    context = MagicMock()

    await bot._commands.cmd_clear(update, context)

    # Verificar que la API pública fue llamada
    mock_container.history.clear_history.assert_awaited_once()
    update.message.reply_text.assert_awaited_once_with("Historial de este chat limpiado.")


async def test_cmd_clear_no_accede_a_historial_privado(bot, mock_container) -> None:
    """_cmd_clear NO llama _history.clear() directamente — solo la API pública."""
    update = MagicMock()
    update.effective_user.id = 12345
    update.message.reply_text = AsyncMock()
    context = MagicMock()

    await bot._commands.cmd_clear(update, context)

    # _history NO debe tener .clear() llamado directamente
    assert not mock_container.run_agent._history.clear.called


async def test_cmd_clear_maneja_excepcion(bot, mock_container) -> None:
    """_cmd_clear captura excepciones y envía mensaje de error."""
    mock_container.history.clear_history.side_effect = RuntimeError("DB fallida")
    update = MagicMock()
    update.effective_user.id = 12345
    update.message.reply_text = AsyncMock()
    context = MagicMock()

    await bot._commands.cmd_clear(update, context)

    # Debe haber enviado un mensaje de error
    update.message.reply_text.assert_awaited()
    call_args = update.message.reply_text.call_args_list
    assert any("Error" in str(c) for c in call_args)
