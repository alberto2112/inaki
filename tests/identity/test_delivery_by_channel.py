"""``ChannelDelivery``: el aviso de identidad sale por el sender y no se persiste."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from inaki.identity.adapters.delivery_by_channel import ChannelDelivery
from inaki.identity.ports import IMessageDelivery
from inaki.kernel.domain.dispatch_result import DispatchResult


def _sender(resolved_value: str) -> AsyncMock:
    sender = AsyncMock()
    sender.send_message.return_value = DispatchResult(
        original_target="telegram:42", resolved_target=resolved_value
    )
    return sender


async def test_sends_without_recording_history() -> None:
    sender = _sender("telegram:42")
    delivery = ChannelDelivery(sender)

    await delivery.send("telegram:42", "aviso", agent_id="dev")

    sender.send_message.assert_awaited_once_with(
        "telegram:42", "aviso", agent_id="dev", record_history=False
    )
    assert isinstance(delivery, IMessageDelivery)


async def test_warning_falling_to_fallback_does_not_count_as_delivered() -> None:
    """Si el router resolvió a otro destino (p. ej. el ``file://`` de fallback), la
    alarma de puerta nueva NO llegó: se levanta para que el llamador lo loguee."""
    delivery = ChannelDelivery(_sender("file:///tmp/inaki-schedule-output.log"))

    with pytest.raises(RuntimeError, match="file:///tmp/inaki-schedule-output.log"):
        await delivery.send("telegram:42", "aviso", agent_id="dev")
