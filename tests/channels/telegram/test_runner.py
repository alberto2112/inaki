"""``TelegramChannel``: el ciclo de vida del bot y el broadcast bajo ``IChannel``.

El daemon NO usa ``Application.run_polling`` (no dispara ``post_init``): el canal
maneja el lifecycle a mano. Estos tests blindan el ORDEN — su ausencia dejó pasar
un bug donde el aviso 'online' nunca se ejecutaba.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from inaki.channels.telegram.channel import TelegramChannel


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
    import logging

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
