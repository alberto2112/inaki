"""Wiring del canal gateway: lo que el composition root engancha en ``_CANALES_GLOBALES``."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from inaki.channels.gateway.auth import CANAL
from inaki.channels.gateway.channel import GatewayChannel
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.entrega import EntregaProactiva
from inaki.channels.gateway.outbound import GatewayChannelOutbound
from inaki.channels.gateway.dispositivos import CentralDeDispositivos
from inaki.channels.gateway.ports import AgenteAlcanzable, DirectorioDeUsuarios
from inaki.channels.gateway.tools_dispositivo import construir_tools_de_dispositivo
from inaki.kernel.ports.channel_port import IChannel, IChannelOutbound
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.kernel.ports.tool_port import ITool
from inaki.shared.channel_context import TurnScope


def build_gateway_channel(
    listener: GatewayListenerConfig,
    agentes: Mapping[str, AgenteAlcanzable],
    identity_gate: IIdentityGate,
) -> IChannel:
    """Un ``GatewayChannel`` por proceso, con SOLO los agentes que declaran el canal.

    Registra en cada uno la fuente de instrucciones por sesión: así todo turno de una
    sesión del gateway (también un recordatorio o un ``[bg-N]`` que vuelve a ella) las ve.
    """
    canal = GatewayChannel(listener, agentes, identity_gate)
    for agente in agentes.values():
        agente.run_agent.registrar_instrucciones_de_canal(CANAL, canal.instrucciones)
    return canal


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


def build_gateway_device_tools(
    get_canal: Callable[[], object | None],
    get_turn_scope: Callable[[], TurnScope | None],
    directorio: DirectorioDeUsuarios | None = None,
) -> list[ITool]:
    """``notify``, ``get_location``, ``send_sms`` y ``find_contact`` de UN agente, con enlace tardío al canal.

    Igual que el outbound: el canal existe recién en la pasada 5, así que la central de
    dispositivos se resuelve al ejecutar. Sin canal, las tools contestan
    ``device_unavailable``. ``directorio`` (los usuarios de ``identity``) resuelve el
    ``owner`` con el que un operador llega al teléfono de otro usuario.
    """

    def _central() -> CentralDeDispositivos | None:
        canal = get_canal()
        return canal.dispositivos if isinstance(canal, GatewayChannel) else None

    return construir_tools_de_dispositivo(
        get_central=_central,
        get_turn_scope=get_turn_scope,
        get_directorio=lambda: directorio,
    )
