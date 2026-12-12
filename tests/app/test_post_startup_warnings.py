"""El hook de avisos: manda por el outbound del agente lo que ``config_set`` dejó pendiente.

Corre una vez por arranque, con el runtime NUEVO, y entrega cada aviso al chat que pidió
el cambio. Un fallo de envío es un WARNING: el cambio ya está aplicado, el aviso es
cortesía.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.app.bootstrap import post_startup_warnings
from inaki.config.runtime_overrides import PendingWarning, OverrideEntry, RuntimeOverrides
from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.shared.errors import AgentNotFoundError


def _outbound(name: str = "telegram") -> MagicMock:
    outbound = MagicMock()
    outbound.channel_name = name
    outbound.capabilities.return_value = {OutboundKind.TEXT}
    outbound.send = AsyncMock()
    return outbound


def _runtime(**outbounds_per_agent: MagicMock) -> MagicMock:
    agents = {}
    for agent_id, outbound in outbounds_per_agent.items():
        registry = ChannelOutboundRegistry()
        registry.register(outbound)
        agents[agent_id] = MagicMock(channel_outbound_registry=registry)
    runtime = MagicMock()

    def get_agent(agent_id: str):
        if agent_id not in agents:
            raise AgentNotFoundError(agent_id)
        return agents[agent_id]

    runtime.get_agent.side_effect = get_agent
    return runtime


def _warning(agent_id="a", channel="telegram", chat_id="123", text="volví") -> PendingWarning:
    return PendingWarning(agent_id=agent_id, channel=channel, chat_id=chat_id, text=text)


def _store(*warnings: PendingWarning) -> RuntimeOverrides:
    store = RuntimeOverrides()
    for i, warning in enumerate(warnings):
        store.add(OverrideEntry.for_target(warning.agent_id, "llm.model", f"modelo-{i}"), warning)
    return store


async def test_each_notice_exits_per_outbound_its_agent_chat_origin():
    tg_a, tg_b = _outbound(), _outbound()
    store = _store(
        _warning("a", chat_id="123", text="uno"), _warning("b", chat_id="-100", text="dos")
    )

    await post_startup_warnings(store)(_runtime(a=tg_a, b=tg_b))

    tg_a.send.assert_awaited_once_with(
        chat_id="123", kind=OutboundKind.TEXT, text="uno", record_history=False
    )
    tg_b.send.assert_awaited_once_with(
        chat_id="-100", kind=OutboundKind.TEXT, text="dos", record_history=False
    )


async def test_two_notices_same_chat_go_out_in_order():
    tg = _outbound()
    store = _store(_warning(text="primero"), _warning(text="segundo"))

    await post_startup_warnings(store)(_runtime(a=tg))

    assert [c.kwargs["text"] for c in tg.send.await_args_list] == ["primero", "segundo"]


async def test_notices_delivered_single_time():
    tg = _outbound()
    store = _store(_warning())
    hook = post_startup_warnings(store)

    await hook(_runtime(a=tg))
    await hook(_runtime(a=tg))

    assert tg.send.await_count == 1


async def test_without_notices_sends_nothing():
    tg = _outbound()

    await post_startup_warnings(RuntimeOverrides())(_runtime(a=tg))

    tg.send.assert_not_awaited()


async def test_send_that_raises_is_warning_and_does_not_cut_rest(caplog):
    broken, healthy = _outbound(), _outbound()
    broken.send.side_effect = RuntimeError("telegram caído")
    store = _store(_warning("a", text="uno"), _warning("b", text="dos"))

    with caplog.at_level(logging.WARNING):
        await post_startup_warnings(store)(_runtime(a=broken, b=healthy))

    healthy.send.assert_awaited_once()
    assert any(
        r.levelno == logging.WARNING and "telegram caído" in r.getMessage() + str(r.exc_info)
        for r in caplog.records
    )


@pytest.mark.parametrize(
    "warning, reason",
    [
        (_warning(agent_id="fantasma"), "fantasma"),  # el agente ya no existe
        (_warning(channel="slack"), "slack"),  # el agente no tiene ese canal
    ],
)
async def test_target_nonexistent_is_warning_that_names_target(warning, reason, caplog):
    tg = _outbound()
    store = _store(warning, _warning(text="el sano"))

    with caplog.at_level(logging.WARNING):
        await post_startup_warnings(store)(_runtime(a=tg))

    tg.send.assert_awaited_once_with(
        chat_id="123", kind=OutboundKind.TEXT, text="el sano", record_history=False
    )
    assert reason in caplog.text
