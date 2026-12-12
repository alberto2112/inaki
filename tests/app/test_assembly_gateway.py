"""El canal gateway se engancha como canal global: solo se construye si un agente lo declara."""

from __future__ import annotations

from unittest.mock import MagicMock

from inaki.app.assembly import _CANALES_GLOBALES
from inaki.channels.gateway.channel import GatewayChannel
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.wiring import build_gateway_channel
from tests.channels.gateway.conftest import agente_falso
from tests.conftest import FakeIdentityGate


def test_gateway_esta_en_los_canales_globales() -> None:
    entrada = {c.nombre: c for c in _CANALES_GLOBALES}["gateway"]
    assert entrada.construir is build_gateway_channel


def test_el_builder_devuelve_un_ichannel_con_nombre(tmp_path, monkeypatch) -> None:
    from inaki.config.home import set_inaki_home

    set_inaki_home(tmp_path)
    try:
        run_agent = MagicMock()
        canal = build_gateway_channel(
            GatewayListenerConfig(),
            {"dev": agente_falso("dev", run_agent=run_agent)},
            FakeIdentityGate(),  # type: ignore[dict-item]
        )
    finally:
        set_inaki_home(None)
    assert isinstance(canal, GatewayChannel)
    assert canal.name == "gateway"
    run_agent.registrar_instrucciones_de_canal.assert_called_once_with(
        "gateway", canal.instrucciones
    )


def test_se_construye_solo_si_un_agente_declara_channels_gateway(home, bordes_falsos) -> None:
    from inaki.config import GlobalConfig  # noqa: F401
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_canales_genericos import _ensamblar

    sin = _ensamblar(home, agent_cfg("a1"))
    con = _ensamblar(home, agent_cfg("a1"), agent_cfg("a2", channels={"gateway": {}}))

    assert not [c for c in sin.channels if isinstance(c, GatewayChannel)]
    gateways = [c for c in con.channels if isinstance(c, GatewayChannel)]
    assert len(gateways) == 1


def test_el_outbound_de_gateway_se_registra_solo_para_quien_declara_el_canal(
    home, bordes_falsos
) -> None:
    from inaki.channels.gateway.outbound import GatewayChannelOutbound
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_canales_genericos import _ensamblar

    h = _ensamblar(home, agent_cfg("a1"), agent_cfg("a2", channels={"gateway": {}}))

    outbound = h.agents["a2"].channel_outbound_registry.get("gateway")
    assert isinstance(outbound, GatewayChannelOutbound)
    assert "gateway" not in h.agents["a1"].channel_outbound_registry.list_channels()
    # bg-N vuelve a su sesión solo si el router ve un canal conversacional vivo.
    assert h.router.is_conversational("gateway", "a2") is True
    assert h.router.is_conversational("gateway", "a1") is False


async def test_el_outbound_resuelve_el_canal_global_por_enlace_tardio(home, bordes_falsos) -> None:
    """Se registra en la pasada 3, pero apunta al ``GatewayChannel`` que nace en la 5."""
    import pytest

    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_canales_genericos import _ensamblar

    h = _ensamblar(home, agent_cfg("a2", channels={"gateway": {}}))
    canal = next(c for c in h.channels if isinstance(c, GatewayChannel))
    outbound = h.agents["a2"].channel_outbound_registry.get("gateway")

    # Llega a ``EntregaProactiva`` del canal real (no un RuntimeError de "canal no disponible"):
    # el usuario no existe, y eso solo lo sabe la entrega.
    from inaki.kernel.domain.outbound_kind import OutboundKind

    assert canal.entrega is not None
    with pytest.raises(ValueError, match="fantasma"):
        await outbound.send(chat_id="fantasma", kind=OutboundKind.TEXT, text="hola")


async def test_las_tools_de_dispositivo_solo_para_quien_declara_el_canal_y_con_enlace_tardio(
    home, bordes_falsos
) -> None:
    """Las tools de dispositivo (``notify``, ``get_location``, ``send_sms``, ``find_contact``) se registran en la pasada 3 y llegan a la
    central de dispositivos del ``GatewayChannel`` que nace en la 5."""
    from inaki.shared.channel_context import (
        TurnScope,
        reset_current_turn_scope,
        set_current_turn_scope,
    )
    from inaki.shared.identity import CANAL_USUARIO, IdentityScope
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_canales_genericos import _ensamblar

    h = _ensamblar(home, agent_cfg("a1"), agent_cfg("a2", channels={"gateway": {}}))
    canal = next(c for c in h.channels if isinstance(c, GatewayChannel))
    nombres = {"notify", "get_location", "send_sms", "find_contact"}

    assert all(n in h.agents["a2"].tools for n in nombres)
    assert not any(n in h.agents["a1"].tools for n in nombres)

    # Llamada real a la central del canal: sin teléfono conectado → device_unavailable,
    # y el detalle es el de la central (no el de "canal no disponible").
    token = set_current_turn_scope(TurnScope("gateway", "s", IdentityScope(CANAL_USUARIO, "marta")))
    try:
        resultado = await h.agents["a2"].tools.execute("get_location")
    finally:
        reset_current_turn_scope(token)
    assert resultado.error == "device_unavailable"
    assert "not running" not in resultado.output
    assert canal.dispositivos.en_vuelo() == 0


def test_las_instrucciones_por_sesion_se_registran_solo_en_quien_declara_el_canal(
    home, bordes_falsos
) -> None:
    from tests.app.conftest import agent_cfg
    from tests.app.test_assembly_canales_genericos import _ensamblar

    h = _ensamblar(home, agent_cfg("a1"), agent_cfg("a2", channels={"gateway": {}}))

    gateway = next(c for c in h.channels if isinstance(c, GatewayChannel))
    assert h.agents["a2"].run_agent._instrucciones_por_canal == {"gateway": gateway.instrucciones}
    assert h.agents["a1"].run_agent._instrucciones_por_canal == {}
