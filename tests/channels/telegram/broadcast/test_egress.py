"""
Test de integración: egress de broadcast en _run_pipeline del TelegramBot.

Usa mocks para las dependencias externas (Telegram, LLM) y objetos reales
para BroadcastBuffer y GroupRateLimit. Ejercita el flujo completo
de _run_pipeline para un chat de grupo.

Cubre:
- emit() es llamado DESPUÉS de reply_text() (orden de operaciones).
- Fallo en emit() no impide que reply_text() haya sido llamada.
- __SKIP__ como respuesta del LLM suprime tanto reply_text como emit.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.channels.telegram.conftest import ADMISSION_GROUP, ADMISSION_PRIVATE
from inaki.channels.telegram.bot import TelegramBot
from inaki.channels.telegram.rate_limit import GroupRateLimit
from inaki.channels.telegram.ports import TelegramChannelSettings, TelegramGroupSettings

# ---------------------------------------------------------------------------
# Helpers para construir el bot con mocks
# ---------------------------------------------------------------------------


def _make_agent_cfg(behavior: str = "mention") -> MagicMock:
    """Mock de AgentConfig con config de telegram y comportamiento de grupos."""
    cfg = MagicMock()
    cfg.id = "agente_test"
    cfg.name = "Inaki Test"
    cfg.description = "Asistente de test"
    cfg.telegram = TelegramChannelSettings(
        token="fake-token",
        reactions=False,
        allowed_chat_ids=(),
        groups=TelegramGroupSettings(
            behavior=behavior,
            bot_username="inaki_test_bot",
            rate_limiter=5,
        ),
    )
    return cfg


def _make_container(llm_response: str = "Respuesta del LLM") -> MagicMock:
    """Mock de AgentContainer con run_agent que devuelve respuesta controlada."""
    container = MagicMock()
    container.run_agent = MagicMock()
    container.run_agent.execute = AsyncMock(return_value=llm_response)
    container.run_agent.set_extra_system_sections = MagicMock()
    return container


def _make_update(chat_type: str = "supergroup", chat_id: int = -1001234) -> MagicMock:
    """Mock de telegram.Update para un mensaje de grupo."""
    update = MagicMock()
    update.effective_user.id = 12345
    update.effective_chat.id = chat_id
    update.effective_chat.type = chat_type
    update.message.chat.type = chat_type
    update.message.reply_text = AsyncMock(return_value=None)
    update.message.set_reaction = AsyncMock(return_value=None)
    return update


# ---------------------------------------------------------------------------
# Fixture principal: bot con broadcast emitter mock
# ---------------------------------------------------------------------------


@pytest.fixture
def emit_mock() -> AsyncMock:
    """Mock del BroadcastEmitter.emit — captura llamadas y permite fallos controlados."""
    return AsyncMock(return_value=None)


@pytest.fixture
def bot_fixture(emit_mock):
    """TelegramBot real con mocks inyectados. Retorna (bot, emit_mock, container)."""
    agent_cfg = _make_agent_cfg(behavior="mention")
    container = _make_container()

    rate_limit = GroupRateLimit(enabled=True, agent_id="dev", max_count=5, window_seconds=60)

    # Mock del emitter con la interface correcta
    emitter = MagicMock()
    emitter.emit = emit_mock

    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app = MagicMock()
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = mock_app

        bot = TelegramBot(
            settings=agent_cfg,
            ports=container,
            broadcast_emitter=emitter,
            broadcast_receiver=None,
            rate_limit=rate_limit,
        )

    return bot, emit_mock, container


# ---------------------------------------------------------------------------
# Test: emit llamado DESPUÉS de reply_text
# ---------------------------------------------------------------------------


async def test_emit_called_after_reply_text(bot_fixture):
    """emit() es invocado como fire-and-forget DESPUÉS de que reply_text() completa."""
    bot, emit_mock, container = bot_fixture
    update = _make_update(chat_type="supergroup")

    calls: list[str] = []

    # Capturar orden de llamadas
    async def captured_reply(text, parse_mode=None):
        calls.append("reply_text")

    async def captured_emit(msg):
        calls.append("emit")

    update.message.reply_text = AsyncMock(side_effect=captured_reply)
    emit_mock.side_effect = captured_emit

    await bot._turns.run(update, "hola bot", ADMISSION_GROUP, chat_type="supergroup")

    # Dar tiempo al ensure_future para que el emit corra
    await asyncio.sleep(0.05)

    assert "reply_text" in calls
    assert "emit" in calls
    assert calls.index("reply_text") < calls.index("emit")


# ---------------------------------------------------------------------------
# Test: fallo en emit no impide reply_text
# ---------------------------------------------------------------------------


async def test_emit_failure_does_not_prevent_reply_text(bot_fixture):
    """Si emit() lanza una excepción, reply_text() ya fue invocado (no se cancela)."""
    bot, emit_mock, container = bot_fixture
    update = _make_update(chat_type="supergroup")

    # El emitter falla
    emit_mock.side_effect = RuntimeError("Error de red simulado")

    # No debe propagar la excepción
    await bot._turns.run(update, "hola bot", ADMISSION_GROUP, chat_type="supergroup")
    await asyncio.sleep(0.05)

    # reply_text debe haber sido llamado aunque emit falle
    update.message.reply_text.assert_called_once()
    # La excepción del emit no debió propagarse al caller
    # (el test pasó sin lanzar excepción — eso es la verificación)


# ---------------------------------------------------------------------------
# Test: __SKIP__ suprime reply_text Y emit
# ---------------------------------------------------------------------------


async def test_skip_marker_suppresses_reply_and_emit(emit_mock):
    """Si el LLM responde '__SKIP__', no se llama reply_text ni emit."""
    agent_cfg = _make_agent_cfg(behavior="autonomous")
    container = _make_container(llm_response="__SKIP__")
    emitter = MagicMock()
    emitter.emit = emit_mock

    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = MagicMock()

        bot = TelegramBot(
            settings=agent_cfg,
            ports=container,
            broadcast_emitter=emitter,
            broadcast_receiver=None,
        )

    update = _make_update(chat_type="supergroup")

    await bot._turns.run(update, "mensaje de grupo", ADMISSION_GROUP, chat_type="supergroup")
    await asyncio.sleep(0.05)

    # Ni reply_text ni emit deben haber sido llamados
    update.message.reply_text.assert_not_called()
    emit_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Test: __SKIP__ con espacios también es detectado
# ---------------------------------------------------------------------------


async def test_skip_marker_with_whitespace(emit_mock):
    """'  __SKIP__  ' (con espacios) también activa el marcador."""
    agent_cfg = _make_agent_cfg(behavior="autonomous")
    container = _make_container(llm_response="  __SKIP__  ")
    emitter = MagicMock()
    emitter.emit = emit_mock

    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = MagicMock()

        bot = TelegramBot(
            settings=agent_cfg,
            ports=container,
            broadcast_emitter=emitter,
            broadcast_receiver=None,
        )

    update = _make_update(chat_type="supergroup")

    await bot._turns.run(update, "pregunta al grupo", ADMISSION_GROUP, chat_type="supergroup")
    await asyncio.sleep(0.05)

    update.message.reply_text.assert_not_called()
    emit_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Test: __SKIP__ con texto alrededor (detección tolerante)
# ---------------------------------------------------------------------------


async def test_skip_marker_with_preamble_or_postamble(emit_mock):
    """Si el LLM emite el marcador con pre/post-amble ('Ok, __SKIP__ no aporto nada'),
    también suprimimos reply_text y emit. Los LLMs no siempre siguen 'respondé
    EXACTAMENTE con __SKIP__' al pie de la letra — antes de la detección
    tolerante este caso filtraba __SKIP__ visible al grupo."""
    agent_cfg = _make_agent_cfg(behavior="autonomous")
    container = _make_container(llm_response="Ok, __SKIP__ no aporto nada relevante.")
    emitter = MagicMock()
    emitter.emit = emit_mock

    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = MagicMock()

        bot = TelegramBot(
            settings=agent_cfg,
            ports=container,
            broadcast_emitter=emitter,
            broadcast_receiver=None,
        )

    update = _make_update(chat_type="supergroup")

    await bot._turns.run(update, "pregunta al grupo", ADMISSION_GROUP, chat_type="supergroup")
    await asyncio.sleep(0.05)

    update.message.reply_text.assert_not_called()
    emit_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Test: chat privado NO emite broadcast
# ---------------------------------------------------------------------------


async def test_private_chat_does_not_emit_broadcast(bot_fixture):
    """En chats privados, emit() nunca es llamado (broadcast solo en grupos)."""
    bot, emit_mock, container = bot_fixture
    update = _make_update(chat_type="private")

    await bot._turns.run(update, "consulta privada", ADMISSION_PRIVATE, chat_type="private")
    await asyncio.sleep(0.05)

    # reply_text sí, emit no
    update.message.reply_text.assert_called_once()
    emit_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Test: broadcast emitter ausente no falla
# ---------------------------------------------------------------------------


async def test_without_broadcast_emitter_does_not_fail():
    """Si broadcast_emitter=None, el pipeline corre sin emitir (no AttributeError)."""
    agent_cfg = _make_agent_cfg(behavior="mention")
    container = _make_container(llm_response="respuesta normal")

    with patch("inaki.channels.telegram.bot.Application") as mock_app_cls:
        mock_app_cls.builder.return_value.token.return_value.concurrent_updates.return_value.connect_timeout.return_value.read_timeout.return_value.write_timeout.return_value.pool_timeout.return_value.build.return_value = MagicMock()

        bot = TelegramBot(
            settings=agent_cfg,
            ports=container,
            broadcast_emitter=None,
        )

    update = _make_update(chat_type="supergroup")

    # No debe lanzar excepción
    await bot._turns.run(update, "hola", ADMISSION_GROUP, chat_type="supergroup")
    await asyncio.sleep(0.05)

    update.message.reply_text.assert_called_once()
