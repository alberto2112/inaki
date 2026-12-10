"""Wiring del canal gateway: lo que el composition root engancha en ``_CANALES_GLOBALES``."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from inaki.channels.gateway.channel import GatewayChannel
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.entrega import EntregaProactiva
from inaki.channels.gateway.outbound import GatewayChannelOutbound
from inaki.channels.gateway.ports import AgenteAlcanzable
from inaki.kernel.ports.channel_port import IChannel, IChannelOutbound
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.identity_port import IIdentityGate


def build_gateway_channel(
    listener: GatewayListenerConfig,
    agentes: Mapping[str, AgenteAlcanzable],
    identity_gate: IIdentityGate,
) -> IChannel:
    """Un ``GatewayChannel`` por proceso, con SOLO los agentes que declaran el canal."""
    return GatewayChannel(listener, agentes, identity_gate)


def build_gateway_outbound(
    get_canal: Callable[[], object | None], history: IHistoryStore, agent_id: str
) -> IChannelOutbound:
    """El egress del gateway de UN agente, con enlace tardío al canal global.

    El outbound se registra en la pasada 3 del ensamblado y el ``GatewayChannel`` se
    construye en la 5: ``get_canal`` (que lee ``registros.enlaces["gateway"]``) se llama
    recién al enviar. Si lo que devuelve no es un ``GatewayChannel`` se trata como
    "canal no disponible".
    """

    def _entrega() -> EntregaProactiva | None:
        canal = get_canal()
        return canal.entrega if isinstance(canal, GatewayChannel) else None

    return GatewayChannelOutbound(_entrega, history, agent_id)
