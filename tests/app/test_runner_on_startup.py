"""``run_daemon(al_arrancar=)``: el hook corre tras ``_start_channels`` en CADA iteración.

Es lo que permite mandar el aviso "volví con el cambio aplicado" cuando los bots ya
están inicializados. El hook nunca corta el arranque: el aviso es un cortesía, el
daemon sano es lo que importa.
"""

from __future__ import annotations

import asyncio
import os
import signal
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.app.reloader import DaemonReloader


def _container(name: str, events: list[str]) -> MagicMock:
    container = MagicMock(name=name)
    container.reloader = DaemonReloader()

    async def startup() -> None:
        events.append(f"{name}:startup")

    container.startup = startup
    container.shutdown = AsyncMock()
    return container


async def _eternal_channel() -> None:
    await asyncio.get_running_loop().create_future()


@pytest.fixture
def fake_runner(monkeypatch: pytest.MonkeyPatch):
    """Sustituye canales y tareas: lo único que el runner necesita es poder cancelarlas."""
    from inaki.app import runner

    events: list[str] = []

    async def _start_channels(app_container):
        events.append(f"{app_container._mock_name}:canales_arriba")
        return []

    def _tasks(app_container, _registry):
        return [
            asyncio.create_task(_eternal_channel(), name=f"canal:{app_container._mock_name}")
        ], []

    monkeypatch.setattr(runner, "_start_channels", _start_channels)
    monkeypatch.setattr(runner, "_build_channel_tasks", _tasks)
    return runner, events


async def _reload_once_and_shut_down(initial: MagicMock, reloaded: MagicMock, events: list[str]):
    while f"{initial._mock_name}:canales_arriba" not in events:
        await asyncio.sleep(0.01)
    initial.reloader.request_reload()
    while f"{reloaded._mock_name}:canales_arriba" not in events:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)  # deja correr el hook de la segunda iteración
    os.kill(os.getpid(), signal.SIGTERM)


async def test_hook_runs_after_starting_channels_in_each_iteration(fake_runner):
    runner, events = fake_runner
    initial, reloaded = _container("inicial", events), _container("recargado", events)

    async def on_startup(app_container) -> None:
        events.append(f"{app_container._mock_name}:hook")

    operator = asyncio.create_task(_reload_once_and_shut_down(initial, reloaded, events))
    await asyncio.wait_for(
        runner.run_daemon(
            MagicMock(return_value=(reloaded, MagicMock())),
            initial=(initial, MagicMock()),
            on_startup=on_startup,
        ),
        timeout=5,
    )
    await operator

    assert events == [
        "inicial:startup",
        "inicial:canales_arriba",
        "inicial:hook",
        "recargado:startup",
        "recargado:canales_arriba",
        "recargado:hook",
    ]


async def test_hook_that_raises_does_not_cut_startup_nor_loop(fake_runner, caplog):
    runner, events = fake_runner
    initial, reloaded = _container("inicial", events), _container("recargado", events)
    calls: list[str] = []

    async def on_startup(app_container) -> None:
        calls.append(app_container._mock_name)
        raise RuntimeError("el aviso reventó")

    operator = asyncio.create_task(_reload_once_and_shut_down(initial, reloaded, events))
    with caplog.at_level("ERROR"):
        await asyncio.wait_for(
            runner.run_daemon(
                MagicMock(return_value=(reloaded, MagicMock())),
                initial=(initial, MagicMock()),
                on_startup=on_startup,
            ),
            timeout=5,
        )
    await operator

    # Falló en las dos iteraciones y el daemon siguió: la segunda arrancó y apagó limpio.
    assert calls == ["inicial", "recargado"]
    reloaded.shutdown.assert_awaited_once()
    assert "el aviso reventó" in caplog.text


async def test_without_hook_runner_behaves_as_before(fake_runner):
    runner, events = fake_runner
    initial, reloaded = _container("inicial", events), _container("recargado", events)

    operator = asyncio.create_task(_reload_once_and_shut_down(initial, reloaded, events))
    await asyncio.wait_for(
        runner.run_daemon(
            MagicMock(return_value=(reloaded, MagicMock())), initial=(initial, MagicMock())
        ),
        timeout=5,
    )
    await operator

    assert events == [
        "inicial:startup",
        "inicial:canales_arriba",
        "recargado:startup",
        "recargado:canales_arriba",
    ]
