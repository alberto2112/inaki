"""Camino dorado 3: el loop del daemon recarga in-place y apaga limpio.

Protege ``run_daemon`` (fase 5 lo mueve a ``app/``, fase 9 lo vuelve genérico
sobre ``IChannel``): un reload cierra la iteración, re-bootstrappea y vuelve a
levantar; SIGTERM termina el loop con ``shutdown()`` ejecutado.

Los canales se sustituyen por tareas que nunca terminan (lo único que el runner
necesita de ellas es poder cancelarlas).
"""

from __future__ import annotations

import asyncio
import os
import signal
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.app.reloader import DaemonReloader


def _fake_container(name: str) -> MagicMock:
    container = MagicMock(name=name)
    container.reloader = DaemonReloader()
    container.startup = AsyncMock()
    container.shutdown = AsyncMock()
    return container


async def _eternal_channel() -> None:
    await asyncio.get_running_loop().create_future()


async def test_reload_rebootstraps_and_sigterm_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    from inaki.app import runner as daemon_runner

    initial = _fake_container("inicial")
    reloaded = _fake_container("recargado")
    registry = MagicMock()
    bootstrap_fn = MagicMock(return_value=(reloaded, registry))

    def _fake_tasks(app_container, _registry):
        task = asyncio.create_task(_eternal_channel(), name=f"canal:{app_container._mock_name}")
        return [task], []

    monkeypatch.setattr(daemon_runner, "_build_channel_tasks", _fake_tasks)

    async def _operator() -> None:
        # Espera a que la primera iteración esté arriba, pide reload, espera a
        # que la segunda arranque y entonces manda SIGTERM.
        while initial.startup.await_count == 0:
            await asyncio.sleep(0.01)
        initial.reloader.request_reload()
        while reloaded.startup.await_count == 0:
            await asyncio.sleep(0.01)
        os.kill(os.getpid(), signal.SIGTERM)

    operator = asyncio.create_task(_operator())
    await asyncio.wait_for(
        daemon_runner.run_daemon(bootstrap_fn, initial=(initial, registry)), timeout=5
    )
    await operator

    bootstrap_fn.assert_called_once()
    initial.startup.assert_awaited_once()
    initial.shutdown.assert_awaited_once()
    reloaded.startup.assert_awaited_once()
    reloaded.shutdown.assert_awaited_once()


async def test_reload_with_broken_bootstrap_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un reload cuyo ensamblado falla NO puede terminar con exit 0.

    La unidad systemd usa ``Restart=on-failure``: con exit 0 el daemon queda
    muerto en silencio después de un ``/reload``. El caso real: una config que
    pasa el loader pero que ``assemble`` rechaza (``llm.provider`` apuntando a
    un adapter inexistente).
    """
    from inaki.app import runner as daemon_runner

    initial = _fake_container("inicial")
    registry = MagicMock()
    bootstrap_fn = MagicMock(side_effect=ValueError("Proveedor LLM 'nope' no encontrado"))

    def _fake_tasks(app_container, _registry):
        task = asyncio.create_task(_eternal_channel(), name=f"canal:{app_container._mock_name}")
        return [task], []

    monkeypatch.setattr(daemon_runner, "_build_channel_tasks", _fake_tasks)

    async def _operator() -> None:
        while initial.startup.await_count == 0:
            await asyncio.sleep(0.01)
        initial.reloader.request_reload()

    operator = asyncio.create_task(_operator())
    with pytest.raises(SystemExit) as output:
        await asyncio.wait_for(
            daemon_runner.run_daemon(bootstrap_fn, initial=(initial, registry)), timeout=5
        )
    await operator

    assert output.value.code not in (0, None)
    initial.shutdown.assert_awaited_once()
