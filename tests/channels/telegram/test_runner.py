"""``TelegramChannel``: el ciclo de vida del bot y el broadcast bajo ``IChannel``.

El daemon NO usa ``Application.run_polling`` (no dispara ``post_init``): el canal
maneja el lifecycle a mano. Estos tests blindan el ORDEN — su ausencia dejó pasar
un bug donde el aviso 'online' nunca se ejecutaba.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import BadRequest, InvalidToken, NetworkError

from inaki.channels.telegram import channel as channel_module
from inaki.channels.telegram.channel import TelegramChannel
from inaki.kernel.ports.channel_port import ChannelState


def _make_mock_bot() -> tuple[MagicMock, MagicMock, list[str]]:
    """Bot mockeado con un Application y un updater que registran el orden real."""
    order: list[str] = []
    updater = MagicMock()
    updater.running = True
    updater.start_polling = AsyncMock(side_effect=lambda **_k: order.append("polling"))
    updater.stop = AsyncMock(side_effect=lambda: order.append("updater.stop"))

    app = MagicMock()
    app.running = True
    app.initialize = AsyncMock(side_effect=lambda: order.append("initialize"))
    app.start = AsyncMock(side_effect=lambda: order.append("start"))
    app.stop = AsyncMock(side_effect=lambda: order.append("stop"))
    app.shutdown = AsyncMock(side_effect=lambda: order.append("shutdown"))
    app.updater = updater

    bot = MagicMock()
    bot.application = app
    bot.announce_back_online = AsyncMock(side_effect=lambda: order.append("announce"))
    bot.setup_commands = AsyncMock(side_effect=lambda: order.append("commands"))
    bot.verify_bot_username = AsyncMock(side_effect=lambda: order.append("username"))
    bot.subscribe_broadcast_trigger = AsyncMock(side_effect=lambda: order.append("trigger"))
    return bot, updater, order


async def test_start_respects_order_and_warning_precedes_polling() -> None:
    bot, updater, order = _make_mock_bot()

    await TelegramChannel("a", bot).start()

    assert order == [
        "initialize",
        "start",
        "commands",
        "username",
        "trigger",
        "announce",
        "polling",
    ]
    # El aviso ya drenó el backlog: el polling NO lo descarta.
    assert updater.start_polling.await_args.kwargs["drop_pending_updates"] is False


async def test_stop_shuts_down_updater_app_and_shutdown() -> None:
    bot, _updater, order = _make_mock_bot()
    channel = TelegramChannel("a", bot)
    await channel.start()
    order.clear()

    await channel.stop()

    assert order == ["updater.stop", "stop", "shutdown"]


async def test_stop_without_start_is_noop() -> None:
    bot, _updater, order = _make_mock_bot()

    await TelegramChannel("a", bot).stop()

    assert order == []


async def test_broadcast_starts_before_bot_and_stops_after() -> None:
    bot, _updater, order = _make_mock_bot()
    broadcast = MagicMock()
    broadcast.role, broadcast.host, broadcast.port = "server", "0.0.0.0", 6499
    broadcast.start = AsyncMock(side_effect=lambda: order.append("broadcast.start"))
    broadcast.stop = AsyncMock(side_effect=lambda: order.append("broadcast.stop"))
    channel = TelegramChannel("a", bot, broadcast)

    await channel.start()
    assert order[0] == "broadcast.start" and order[-1] == "polling"
    order.clear()

    await channel.stop()
    assert order[-1] == "broadcast.stop"


async def test_failed_broadcast_bind_does_not_block_bot(caplog) -> None:
    """``broadcast-arranque-observable``: el error se ve como startup.resource, el bot arranca."""
    bot, _updater, order = _make_mock_bot()
    broadcast = MagicMock()
    broadcast.start = AsyncMock(side_effect=OSError("address already in use"))
    broadcast.stop = AsyncMock()

    with caplog.at_level(logging.ERROR):
        await TelegramChannel("a", bot, broadcast).start()

    assert "polling" in order
    errors = [r for r in caplog.records if getattr(r, "resource", None) == "broadcast"]
    assert errors and errors[0].status == "error"
    assert "address already in use" in errors[0].reason


# --- arranque sin red (``telegram-arranque-sin-red``) ---


async def _wait_until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0)


def _fail_first(mock: AsyncMock, *errors: Exception) -> None:
    """Hace fallar las primeras llamadas del mock y deja pasar las siguientes."""
    pending = list(errors)
    succeed = mock.side_effect

    def effect(**kwargs):
        if pending:
            raise pending.pop(0)
        return succeed(**kwargs)

    mock.side_effect = effect


@pytest.fixture
def retry_delays(monkeypatch) -> list[float]:
    """Anula la espera entre intentos y registra cuánto habría durado cada una."""
    delays: list[float] = []

    async def no_wait(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr(channel_module, "_wait_before_retry", no_wait)
    return delays


async def test_start_without_network_retries_until_polling(retry_delays, caplog) -> None:
    bot, _updater, order = _make_mock_bot()
    _fail_first(bot.application.initialize, *[NetworkError("sin DNS")] * 6)
    channel = TelegramChannel("a", bot)

    with caplog.at_level(logging.INFO):
        await channel.start()  # no levanta: el resto del daemon sigue arrancando
        await _wait_until(lambda: "polling" in order)
        await asyncio.sleep(0)

    assert order == [
        "initialize",
        "start",
        "commands",
        "username",
        "trigger",
        "announce",
        "polling",
    ]
    assert retry_delays == [5, 10, 20, 40, 60, 60]
    events = [r for r in caplog.records if getattr(r, "resource", None) == "telegram_bot"]
    assert [e.status for e in events] == ["error", "ok"]
    assert "sin DNS" in events[0].reason

    order.clear()
    await channel.stop()
    assert order == ["updater.stop", "stop", "shutdown"]


async def test_network_lost_before_polling_does_not_repeat_previous_steps(retry_delays) -> None:
    """La red puede caer a mitad: ``Application.start`` y la suscripción van UNA vez."""
    bot, updater, order = _make_mock_bot()
    _fail_first(updater.start_polling, NetworkError("sin red"))

    await TelegramChannel("a", bot).start()
    await _wait_until(lambda: "polling" in order)

    assert order.count("start") == 1
    assert order.count("trigger") == 1


async def test_stop_cancels_pending_retry_and_releases_broadcast() -> None:
    bot, _updater, order = _make_mock_bot()
    bot.application.initialize = AsyncMock(side_effect=NetworkError("sin DNS"))
    broadcast = MagicMock(start=AsyncMock(), stop=AsyncMock())
    channel = TelegramChannel("a", bot, broadcast)
    await channel.start()

    async with asyncio.timeout(2):
        await channel.stop()

    broadcast.stop.assert_awaited_once()
    assert "polling" not in order
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("telegram-connect")]


@pytest.mark.parametrize("error", [InvalidToken("rechazado"), BadRequest("malformado")])
async def test_non_network_failure_propagates_and_releases_broadcast(error, retry_delays) -> None:
    """Esperar no arregla un token malo: falla en el acto y no deja el puerto tomado."""
    bot, _updater, _order = _make_mock_bot()
    bot.application.initialize = AsyncMock(side_effect=error)
    broadcast = MagicMock(start=AsyncMock(), stop=AsyncMock())

    with pytest.raises(type(error)):
        await TelegramChannel("a", bot, broadcast).start()

    assert retry_delays == []
    broadcast.stop.assert_awaited_once()


async def test_invalid_token_found_while_retrying_stops_and_is_logged(retry_delays, caplog) -> None:
    bot, _updater, _order = _make_mock_bot()
    bot.application.initialize = AsyncMock(
        side_effect=[NetworkError("sin DNS"), InvalidToken("rechazado")]
    )

    def error_reasons() -> list[str]:
        return [r.reason for r in caplog.records if getattr(r, "status", None) == "error"]

    with caplog.at_level(logging.ERROR):
        await TelegramChannel("a", bot).start()
        await _wait_until(lambda: len(error_reasons()) == 2)

    assert "rechazado" in error_reasons()[1]
    assert bot.application.initialize.await_count == 2


# ---------------------------------------------------------------------------
# status(): what the bot is doing now, never the exception text (it can carry the token)
# ---------------------------------------------------------------------------


async def test_status_before_start_is_stopped() -> None:
    bot, _updater, _order = _make_mock_bot()

    status = await TelegramChannel("a", bot).status()

    assert (status.name, status.agents, status.state) == ("telegram", ("a",), ChannelState.STOPPED)


async def test_status_ok_asks_telegram() -> None:
    bot, _updater, _order = _make_mock_bot()
    bot.application.bot.get_me = AsyncMock()
    channel = TelegramChannel("a", bot)
    await channel.start()

    assert (await channel.status()).state is ChannelState.OK
    bot.application.bot.get_me.assert_awaited_once()


async def test_status_without_network_while_polling() -> None:
    """Having started well does not prove it is still connected."""
    bot, _updater, _order = _make_mock_bot()
    bot.application.bot.get_me = AsyncMock(side_effect=NetworkError("bot123:SECRET unreachable"))
    channel = TelegramChannel("a", bot)
    await channel.start()

    status = await channel.status()

    assert status.state is ChannelState.RETRYING
    assert status.detail == "sin red con Telegram (NetworkError)"


async def test_status_does_not_wait_forever(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(channel_module, "_STATUS_TIMEOUT_SECONDS", 0.01)
    bot, _updater, _order = _make_mock_bot()
    bot.application.bot.get_me = AsyncMock(side_effect=asyncio.Event().wait)
    channel = TelegramChannel("a", bot)
    await channel.start()

    assert (await channel.status()).state is ChannelState.RETRYING


async def test_status_with_a_rejected_token() -> None:
    bot, _updater, _order = _make_mock_bot()
    bot.application.bot.get_me = AsyncMock(side_effect=InvalidToken("SECRET rejected"))
    channel = TelegramChannel("a", bot)
    await channel.start()

    status = await channel.status()

    assert status.state is ChannelState.ERROR
    assert "SECRET" not in (status.detail or "")


async def test_status_while_the_start_is_being_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        channel_module, "_wait_before_retry", AsyncMock(side_effect=asyncio.Event().wait)
    )
    bot, _updater, _order = _make_mock_bot()
    bot.application.initialize = AsyncMock(side_effect=NetworkError("SECRET"))
    channel = TelegramChannel("a", bot)
    await channel.start()

    status = await channel.status()
    await channel.stop()

    assert (status.state, status.detail) == (
        ChannelState.RETRYING,
        "sin red con Telegram (NetworkError)",
    )


async def test_status_after_a_failed_start() -> None:
    bot, _updater, _order = _make_mock_bot()
    bot.application.initialize = AsyncMock(side_effect=InvalidToken("SECRET"))
    channel = TelegramChannel("a", bot)
    with pytest.raises(InvalidToken):
        await channel.start()

    status = await channel.status()

    assert (status.state, status.detail) == (ChannelState.ERROR, "no arrancó (InvalidToken)")


async def test_status_after_a_retry_that_gave_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(channel_module, "_wait_before_retry", AsyncMock())
    bot, _updater, _order = _make_mock_bot()
    bot.application.initialize = AsyncMock(side_effect=[NetworkError("x"), InvalidToken("SECRET")])
    channel = TelegramChannel("a", bot)
    await channel.start()
    assert channel._retry_task is not None
    await channel._retry_task

    status = await channel.status()

    assert (status.state, status.detail) == (ChannelState.ERROR, "no arrancó (InvalidToken)")


async def test_status_after_stop_is_stopped() -> None:
    bot, _updater, _order = _make_mock_bot()
    channel = TelegramChannel("a", bot)
    await channel.start()
    await channel.stop()

    assert (await channel.status()).state is ChannelState.STOPPED
