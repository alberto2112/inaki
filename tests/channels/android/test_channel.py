"""Ciclo de vida del listener: arranque ruidoso, parada idempotente, aviso de bind no local."""

from __future__ import annotations

import logging
import socket
from pathlib import Path

import httpx
import pytest

from inaki.channels.android.channel import AndroidChannel
from inaki.channels.android.config import AndroidListenerConfig
from tests.channels.android.conftest import agente_falso
from tests.conftest import FakeIdentityGate


@pytest.fixture(autouse=True)
def _home(tmp_path: Path):
    from inaki.config.home import set_inaki_home

    set_inaki_home(tmp_path)
    yield
    set_inaki_home(None)


def _puerto_libre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _canal(port: int, host: str = "127.0.0.1") -> AndroidChannel:
    cfg = AndroidListenerConfig(host=host, port=port)
    return AndroidChannel(cfg, {"dev": agente_falso("dev")}, FakeIdentityGate())


async def test_arranca_sirve_y_para_idempotente() -> None:
    puerto = _puerto_libre()
    canal = _canal(puerto)

    await canal.start()
    try:
        async with httpx.AsyncClient() as c:
            r = await c.get(f"http://127.0.0.1:{puerto}/v1/me")
            assert r.status_code == 401
            r = await c.get(f"http://127.0.0.1:{puerto}/admin")
            assert r.status_code == 404
    finally:
        await canal.stop()
        await canal.stop()  # idempotente

    with pytest.raises(httpx.TransportError):
        async with httpx.AsyncClient() as c:
            await c.get(f"http://127.0.0.1:{puerto}/v1/me")


async def test_puerto_ocupado_falla_en_start() -> None:
    with socket.socket() as ocupado:
        ocupado.bind(("127.0.0.1", 0))
        ocupado.listen()
        canal = _canal(int(ocupado.getsockname()[1]))

        with pytest.raises(OSError):
            await canal.start()
    await canal.stop()  # stop tras un start fallido tampoco rompe


async def test_stop_sin_start_es_inofensivo() -> None:
    await _canal(_puerto_libre()).stop()


async def test_bind_no_loopback_avisa_de_cf_connecting_ip(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    canal = _canal(_puerto_libre(), host="0.0.0.0")  # noqa: S104
    await canal.start()
    try:
        avisos = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("CF-Connecting-IP" in r.getMessage() for r in avisos)
    finally:
        await canal.stop()


async def test_bind_loopback_no_avisa(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    canal = _canal(_puerto_libre())
    await canal.start()
    try:
        assert not any("CF-Connecting-IP" in r.getMessage() for r in caplog.records)
    finally:
        await canal.stop()
