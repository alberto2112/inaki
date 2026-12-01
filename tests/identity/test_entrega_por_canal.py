"""``EntregaPorCanal``: el aviso de identidad sale por el sender y no se persiste."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from inaki.identity.adapters.entrega_por_canal import EntregaPorCanal
from inaki.identity.ports import IEntregaDeMensajes
from inaki.kernel.domain.dispatch_result import DispatchResult


def _sender(resuelto: str) -> AsyncMock:
    sender = AsyncMock()
    sender.send_message.return_value = DispatchResult(
        original_target="telegram:42", resolved_target=resuelto
    )
    return sender


async def test_envia_sin_registrar_historial() -> None:
    sender = _sender("telegram:42")
    entrega = EntregaPorCanal(sender)

    await entrega.enviar("telegram:42", "aviso", agent_id="dev")

    sender.send_message.assert_awaited_once_with(
        "telegram:42", "aviso", agent_id="dev", record_history=False
    )
    assert isinstance(entrega, IEntregaDeMensajes)


async def test_aviso_que_cae_al_fallback_no_cuenta_como_entregado() -> None:
    """Si el router resolvió a otro destino (p. ej. el ``file://`` de fallback), la
    alarma de puerta nueva NO llegó: se levanta para que el llamador lo loguee."""
    entrega = EntregaPorCanal(_sender("file:///tmp/inaki-schedule-output.log"))

    with pytest.raises(RuntimeError, match="file:///tmp/inaki-schedule-output.log"):
        await entrega.enviar("telegram:42", "aviso", agent_id="dev")
