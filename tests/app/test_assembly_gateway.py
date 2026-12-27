"""El canal gateway se engancha como canal global: solo se construye si un agente lo declara."""

from __future__ import annotations

from unittest.mock import MagicMock

from inaki.app.assembly import _GLOBAL_CHANNELS
from inaki.channels.gateway.channel import GatewayChannel
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.wiring import build_gateway_channel
from tests.channels.gateway.conftest import fake_agent
from tests.conftest import FakeIdentityGate


def test_gateway_is_in_channels_global() -> None:
    entry = {c.name: c for c in _GLOBAL_CHANNELS}["gateway"]
    assert entry.build is build_gateway_channel


def test_builder_returns_ichannel_with_name(tmp_path, monkeypatch) -> None:
    from inaki.config.home import set_inaki_home

    set_inaki_home(tmp_path)
    try:
        run_agent = MagicMock()
        channel = build_gateway_channel(
            GatewayListenerConfig(),
            {"dev": fake_agent("dev", run_agent=run_agent)},
            FakeIdentityGate(),  # type: ignore[dict-item]
        )
    finally:
        set_inaki_home(None)
    assert isinstance(channel, GatewayChannel)
    assert channel.name == "gateway"
    run_agent.register_channel_instructions.assert_called_once_with("gateway", channel.instructions)


def test_builds_only_if_agent_declares_channels_gateway(home, fake_edges) -> None:
    from inaki.config import GlobalConfig  # noqa: F401
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_generic_channels import _assemble

    without = _assemble(home, agent_cfg("a1"))
    with_ = _assemble(
        home, agent_cfg("a1"), agent_cfg("a2", channels={"gateway": {"enabled": True}})
    )

    assert not [c for c in without.channels if isinstance(c, GatewayChannel)]
    gateways = [c for c in with_.channels if isinstance(c, GatewayChannel)]
    assert len(gateways) == 1


def test_gateway_outbound_registered_only_for_whoever_declares_the_channel(
    home, fake_edges
) -> None:
    from inaki.channels.gateway.outbound import GatewayChannelOutbound
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_generic_channels import _assemble

    h = _assemble(home, agent_cfg("a1"), agent_cfg("a2", channels={"gateway": {"enabled": True}}))

    outbound = h.agents["a2"].channel_outbound_registry.get("gateway")
    assert isinstance(outbound, GatewayChannelOutbound)
    assert "gateway" not in h.agents["a1"].channel_outbound_registry.list_channels()
    # bg-N vuelve a su sesión solo si el router ve un canal conversacional vivo.
    assert h.router.is_conversational("gateway", "a2") is True
    assert h.router.is_conversational("gateway", "a1") is False


async def test_outbound_resolves_channel_global_per_link_late(home, fake_edges) -> None:
    """Se registra en la pasada 3, pero apunta al ``GatewayChannel`` que nace en la 5."""
    import pytest

    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_generic_channels import _assemble

    h = _assemble(home, agent_cfg("a2", channels={"gateway": {"enabled": True}}))
    channel = next(c for c in h.channels if isinstance(c, GatewayChannel))
    outbound = h.agents["a2"].channel_outbound_registry.get("gateway")

    # Llega a ``ProactiveDelivery`` del canal real (no un RuntimeError de "canal no disponible"):
    # el usuario no existe, y eso solo lo sabe la entrega.
    from inaki.kernel.domain.outbound_kind import OutboundKind

    assert channel.delivery is not None
    with pytest.raises(ValueError, match="fantasma"):
        await outbound.send(chat_id="fantasma", kind=OutboundKind.TEXT, text="hola")


async def test_device_tools_only_for_whoever_declares_channel_and_with_late_link(
    home, fake_edges
) -> None:
    """Las tools de dispositivo (``notify``, ``get_location``, ``send_sms``, ``find_contact``) se registran en la pasada 3 y llegan a la
    central de dispositivos del ``GatewayChannel`` que nace en la 5."""
    from inaki.shared.channel_context import (
        TurnScope,
        reset_current_turn_scope,
        set_current_turn_scope,
    )
    from inaki.shared.identity import USER_CHANNEL, IdentityScope
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_generic_channels import _assemble

    h = _assemble(home, agent_cfg("a1"), agent_cfg("a2", channels={"gateway": {"enabled": True}}))
    channel = next(c for c in h.channels if isinstance(c, GatewayChannel))
    names = {
        "notify",
        "get_location",
        "send_sms",
        "listen_sms",
        "find_contact",
        "take_photo",
        "take_screenshot",
    }

    assert all(n in h.agents["a2"].tools for n in names)
    assert not any(n in h.agents["a1"].tools for n in names)

    # Llamada real a la central del canal: sin teléfono conectado → device_unavailable,
    # y el detalle es el de la central (no el de "canal no disponible").
    token = set_current_turn_scope(TurnScope("gateway", "s", IdentityScope(USER_CHANNEL, "marta")))
    try:
        result = await h.agents["a2"].tools.execute("get_location", {}, operator=False)
    finally:
        reset_current_turn_scope(token)
    assert result.error == "device_unavailable"
    assert "not running" not in result.output
    assert channel.devices.in_flight() == 0


async def test_device_tools_call_the_phone_as_their_own_agent(home, fake_edges) -> None:
    """Cada agente registra SUS tools de dispositivo: la llamada lleva su id y nombre, que es
    con lo que la central busca lo que el teléfono le otorgó a él."""
    from inaki.channels.gateway.devices import AgentRef, DeviceResponse
    from inaki.shared.channel_context import (
        TurnScope,
        reset_current_turn_scope,
        set_current_turn_scope,
    )
    from inaki.shared.identity import USER_CHANNEL, IdentityScope
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_generic_channels import _assemble

    h = _assemble(
        home,
        agent_cfg("a2", channels={"gateway": {"enabled": True}}),
        agent_cfg("a3", channels={"gateway": {"enabled": True}}),
    )
    channel = next(c for c in h.channels if isinstance(c, GatewayChannel))
    seen: list[AgentRef] = []

    async def spy(user_id: str, agent: AgentRef, tool: str, args: dict, **_: object):
        seen.append(agent)
        return DeviceResponse.failure("not_granted")

    channel.devices.call_device = spy  # type: ignore[method-assign]
    token = set_current_turn_scope(TurnScope("telegram", "1", IdentityScope(USER_CHANNEL, "marta")))
    try:
        for agent_id in ("a2", "a3"):
            await h.agents[agent_id].tools.execute("get_location", {}, operator=False)
    finally:
        reset_current_turn_scope(token)

    assert seen == [AgentRef(id=a, name=h.agents[a].agent_config.name) for a in ("a2", "a3")]


def test_instructions_per_session_registered_only_in_whoever_declares_channel(
    home, fake_edges
) -> None:
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_generic_channels import _assemble

    h = _assemble(home, agent_cfg("a1"), agent_cfg("a2", channels={"gateway": {"enabled": True}}))

    gateway = next(c for c in h.channels if isinstance(c, GatewayChannel))
    assert h.agents["a2"].run_agent._instructions_by_channel == {"gateway": gateway.instructions}
    assert h.agents["a1"].run_agent._instructions_by_channel == {}
