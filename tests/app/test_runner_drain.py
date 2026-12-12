"""Contrato de drenaje: ``IChannel.stop()`` espera los turnos en vuelo y su entrega.

``config_set`` pide el reload en el acto, dentro del turno que lo pidió. Lo que
garantiza que la respuesta del turno llegue ANTES del corte no es un timer: es que el
runner detiene los canales primero y cada ``stop()`` no vuelve hasta que sus turnos
entregaron. Recién después caen ``app_container.shutdown()`` y el re-bootstrap.

Este test fija el contrato del lado del runner con un ``IChannel`` falso que lo
cumple. No acota la versión de python-telegram-bot (decisión R3): si una PTB nueva
dejara de esperar las tasks de ``concurrent_updates``, el que avisa es el test de
Telegram, no un pin.
"""

from __future__ import annotations

import asyncio
import os
import signal
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.app.reloader import DaemonReloader
from inaki.kernel.ports.channel_port import IChannel


class ChannelWithInFlightTurn(IChannel):
    """Cumple el contrato: ``stop()`` espera a que el turno en vuelo entregue su respuesta."""

    name = "falso"

    def __init__(self, events: list[str]) -> None:
        self._events = events
        self._turn: asyncio.Task | None = None

    async def start(self) -> None:
        pass

    def receive_message(self, delay_s: float) -> None:
        """Un turno que tarda ``delay_s`` en entregar (como un handler de PTB)."""

        async def turn() -> None:
            await asyncio.sleep(delay_s)
            self._events.append("turno_entregado")

        self._turn = asyncio.create_task(turn())

    async def stop(self) -> None:
        self._events.append("stop_inicio")
        if self._turn is not None:
            await self._turn
        self._events.append("stop_fin")


async def _eternal_channel() -> None:
    await asyncio.get_running_loop().create_future()


async def test_runner_does_not_cut_nor_rebootstraps_until_that_turn_delivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inaki.app import runner

    events: list[str] = []
    channel = ChannelWithInFlightTurn(events)

    initial = MagicMock(name="inicial")
    initial.channels = (channel,)
    initial.reloader = DaemonReloader()
    initial.startup = AsyncMock()

    async def shutdown() -> None:
        events.append("shutdown")

    initial.shutdown = shutdown

    reloaded = MagicMock(name="recargado")
    reloaded.channels = ()
    reloaded.reloader = DaemonReloader()
    reloaded.startup = AsyncMock()
    reloaded.shutdown = AsyncMock()

    def bootstrap_fn():
        events.append("bootstrap")
        return reloaded, MagicMock()

    monkeypatch.setattr(
        runner,
        "_build_channel_tasks",
        lambda c, _r: ([asyncio.create_task(_eternal_channel(), name="canal")], []),
    )

    async def operator() -> None:
        while initial.startup.await_count == 0:
            await asyncio.sleep(0.01)
        # El turno que pide el cambio sigue en vuelo cuando `config_set` pide el reload.
        channel.receive_message(delay_s=0.2)
        initial.reloader.request_reload_to_apply()
        while reloaded.startup.await_count == 0:
            await asyncio.sleep(0.01)
        os.kill(os.getpid(), signal.SIGTERM)

    task = asyncio.create_task(operator())
    await asyncio.wait_for(runner.run_daemon(bootstrap_fn, initial=(initial, MagicMock())), 5)
    await task

    assert events == [
        "stop_inicio",
        "turno_entregado",  # la respuesta salió ANTES de que el canal diera por detenido...
        "stop_fin",
        "shutdown",  # ...y antes de apagar el container...
        "bootstrap",  # ...y de reconstruir el daemon.
    ]
