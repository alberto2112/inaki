"""El canal gateway se engancha como canal global: solo se construye si un agente lo declara."""

from __future__ import annotations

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
        channel = build_gateway_channel(
            GatewayListenerConfig(),
            {"dev": fake_agent("dev")},
            FakeIdentityGate(),  # type: ignore[dict-item]
        )
    finally:
        set_inaki_home(None)
    assert isinstance(channel, GatewayChannel)
    assert channel.name == "gateway"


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


async def test_device_tools_come_from_the_channel_and_each_agent_gets_its_own(
    home, fake_edges
) -> None:
    """La fuente de tools de dispositivo se registra en la pasada 3 y llega a la central del
    ``GatewayChannel`` que nace en la 5. Cada agente ve lo que le otorgaron a ÉL, y llama con su
    id y su nombre."""
    from inaki.channels.gateway.devices import AgentRef, DeviceResponse
    from inaki.shared.channel_context import (
        TurnScope,
        reset_current_turn_scope,
        set_current_turn_scope,
    )
    from inaki.shared.identity import USER_CHANNEL, IdentityScope
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_generic_channels import _assemble
    from tests.channels.gateway.device_kit import Phone, announce

    on = {"gateway": {"enabled": True}}
    h = _assemble(home, agent_cfg("a1"), agent_cfg("a2", channels=on), agent_cfg("a3", channels=on))
    channel = next(c for c in h.channels if isinstance(c, GatewayChannel))
    await announce(channel.devices, "movil", "fridge_temperature", agents=("a1", "a2"))
    await announce(channel.devices, "mac", "fridge_light", agents=("a3",))
    _phones = [Phone(channel.hub, "marta", d) for d in ("movil", "mac")]
    seen: list[AgentRef] = []

    async def spy(user_id: str, agent: AgentRef, tool: str, args: dict, **_: object):
        seen.append(agent)
        return DeviceResponse(True, {"celsius": 4})

    channel.devices.call_device = spy  # type: ignore[method-assign]
    offered: dict[str, set[str]] = {}
    token = set_current_turn_scope(TurnScope("telegram", "1", IdentityScope(USER_CHANNEL, "marta")))
    try:
        for agent_id in ("a1", "a2", "a3"):
            tools = h.agents[agent_id].tools
            async with tools.open_turn():
                names = {s["function"]["name"] for s in tools.get_schemas()}
                offered[agent_id] = {n for n in names if n.startswith("fridge_")}
                for name in offered[agent_id]:
                    result = await tools.execute(name, {}, operator=False)
                    assert result.output == '{"celsius": 4}'
            assert "fridge_temperature" not in tools
    finally:
        reset_current_turn_scope(token)

    assert offered == {"a1": set(), "a2": {"fridge_temperature"}, "a3": {"fridge_light"}}
    assert seen == [AgentRef(id=a, name=h.agents[a].agent_config.name) for a in ("a2", "a3")]
