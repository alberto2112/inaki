"""
Tests del arranque del rol **server** del broadcast: el bind tiene que ser
observable.

Caso real: el operador configura la Pi como server, el daemon arranca sin un
solo ERROR, y el puerto nunca se abre — ningún cliente puede conectarse. La
causa era que ``asyncio.start_server`` vivía DENTRO de la tarea de fondo:
``start()`` retornaba OK siempre, el container logueaba "broadcast adapter
iniciado" y el ``OSError`` del bind moría en una tarea que nadie awaitea.

Se verifica que:
- Un bind exitoso deja ``_server_obj`` disponible apenas retorna ``start()``.
- Un bind fallido (puerto ocupado) PROPAGA el ``OSError`` al caller.
- Tras un bind fallido el adapter queda sin iniciar (reintentable, y ``stop()``
  no explota).
- Si la tarea principal muere después del arranque, queda un ERROR en el log.
"""

from __future__ import annotations

import asyncio
import logging
import socket

import pytest

from inaki.channels.telegram.broadcast.buffer import BroadcastBuffer
from inaki.channels.telegram.broadcast.tcp import TcpBroadcastAdapter

AUTH = "secreto_compartido_tests"
HOST = "127.0.0.1"


def _make_server(port: int, agent_id: str = "inaki") -> TcpBroadcastAdapter:
    return TcpBroadcastAdapter(
        agent_id=agent_id,
        role="server",
        host=HOST,
        port=port,
        auth=AUTH,
        buffer=BroadcastBuffer(),
    )


async def test_start_server_binds_before_returning():
    """Tras ``await start()`` el socket YA está escuchando — sin ceder al loop."""
    adapter = _make_server(port=0)
    try:
        await adapter.start()

        assert adapter._server_obj is not None, (
            "start() debe haber bindeado el socket antes de retornar; si el bind "
            "vuelve a la tarea de fondo, el fallo se vuelve invisible"
        )
        assert adapter._server_obj.sockets, "el server debe tener un socket escuchando"
    finally:
        await adapter.stop()


async def test_start_server_propagates_bind_error():
    """Puerto ocupado ⇒ ``start()`` LANZA. El caller no puede loguear éxito."""
    occupier = socket.socket()
    occupier.bind((HOST, 0))
    occupier.listen(1)
    port = occupier.getsockname()[1]

    adapter = _make_server(port=port)
    try:
        with pytest.raises(OSError):
            await adapter.start()
    finally:
        await adapter.stop()
        occupier.close()


async def test_failed_bind_leaves_adapter_retryable():
    """Tras el fallo el adapter no queda "iniciado": liberar el puerto y reintentar funciona."""
    occupier = socket.socket()
    occupier.bind((HOST, 0))
    occupier.listen(1)
    port = occupier.getsockname()[1]

    adapter = _make_server(port=port)
    with pytest.raises(OSError):
        await adapter.start()

    assert adapter._started is False
    assert adapter._server_obj is None
    await adapter.stop()  # no-op, no debe explotar

    # Liberado el puerto, el mismo adapter arranca.
    occupier.close()
    try:
        await adapter.start()
        assert adapter._server_obj is not None
    finally:
        await adapter.stop()


async def test_main_task_death_is_logged(caplog):
    """Si el transporte muere después del arranque, hay un ERROR — no silencio."""
    caplog.set_level(logging.ERROR, logger="inaki.channels.telegram.broadcast.tcp")

    adapter = _make_server(port=0)
    await adapter.start()

    # Simula que serve_forever() revienta: cerrar el server hace que
    # serve_forever() lance, exactamente como un fallo de red del transporte.
    assert adapter._server_obj is not None
    adapter._server_obj.close()
    # El done-callback se agenda con call_soon: hay que ceder al loop DESPUÉS de
    # que la tarea termine para que llegue a correr.
    for _ in range(20):
        await asyncio.sleep(0)

    assert adapter._main_task is not None and adapter._main_task.done()
    assert "murió" in caplog.text, (
        f"se esperaba un ERROR reportando la muerte del transporte; hubo: {caplog.text!r}"
    )

    await adapter.stop()
