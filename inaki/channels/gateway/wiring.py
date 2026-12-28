"""Wiring del canal gateway: lo que el composition root engancha en ``_GLOBAL_CHANNELS``."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.channel import GatewayChannel
from inaki.channels.gateway.commands import Reloader
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.delivery import ProactiveDelivery
from inaki.channels.gateway.outbound import GatewayChannelOutbound
from inaki.channels.gateway.devices import AgentRef, DeviceHub
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.ports import PaginableHistory, ReachableAgent, UserDirectory
from inaki.channels.gateway.service import SessionService
from inaki.channels.gateway.session_admin import SessionAdmin
from inaki.channels.gateway.sessions import SqliteSessions
from inaki.channels.gateway.device_tools import DescribeImage, build_device_tools
from inaki.kernel.ports.agent_avatar_port import IAgentAvatars
from inaki.kernel.ports.channel_port import IChannel, IChannelOutbound
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.kernel.ports.tool_port import ITool
from inaki.shared.channel_context import TurnScope


def build_gateway_channel(
    listener: GatewayListenerConfig,
    agents: Mapping[str, ReachableAgent],
    identity_gate: IIdentityGate,
    reloader: Reloader | None = None,
    avatars: IAgentAvatars | None = None,
) -> IChannel:
    """Un ``GatewayChannel`` por proceso, con SOLO los agentes con el canal activo.

    ``reloader`` es el ``DaemonReloader`` del proceso: sin él, ``/reload`` lo dice.
    ``avatars`` es el port del avatar de los agentes: sin él no se montan las rutas de avatar.

    Registra en cada uno la fuente de instrucciones por sesión: así todo turno de una
    sesión del gateway (también un recordatorio o un ``[bg-N]`` que vuelve a ella) las ve.
    """
    channel = GatewayChannel(listener, agents, identity_gate, reloader=reloader, avatars=avatars)
    for agent in agents.values():
        agent.run_agent.register_channel_instructions(CHANNEL, channel.instructions)
    return channel


def build_session_admin(
    db_filename: str | Path,
    histories: Mapping[str, PaginableHistory],
    *,
    retention_hours: int,
) -> SessionAdmin:
    """La vista de operador de las sesiones, sin levantar el canal (``inaki sessions``).

    El hub no tiene suscriptores: publicar solo PERSISTE el evento durable, que la app
    recupera al reconectar con ``Last-Event-ID``.
    """
    sessions = SqliteSessions(db_filename)
    hub = EventHub(sessions, retention_hours=retention_hours)
    return SessionAdmin(sessions, SessionService(sessions, hub), histories)


def build_gateway_outbound(
    get_channel: Callable[[], object | None], history: IHistoryStore, agent_id: str
) -> IChannelOutbound:
    """El egress del gateway de UN agente, con enlace tardío al canal global.

    El outbound se registra en la pasada 3 del ensamblado y el ``GatewayChannel`` se
    construye en la 5: ``get_channel`` (que lee ``registros.enlaces["gateway"]``) se llama
    recién al enviar. Si lo que devuelve no es un ``GatewayChannel`` se trata como
    "canal no disponible".
    """

    def _delivery() -> ProactiveDelivery | None:
        channel = get_channel()
        return channel.delivery if isinstance(channel, GatewayChannel) else None

    return GatewayChannelOutbound(_delivery, history, agent_id)


def build_gateway_device_tools(
    get_channel: Callable[[], object | None],
    get_turn_scope: Callable[[], TurnScope | None],
    directory: UserDirectory | None = None,
    *,
    agent_id: str,
    agent_name: str,
    workspace: str,
    describe: DescribeImage | None = None,
) -> list[ITool]:
    """Las tools de dispositivo de UN agente, con enlace tardío al canal.

    Igual que el outbound: el canal existe recién en la pasada 5, así que la central de
    dispositivos se resuelve al ejecutar. Sin canal, las tools contestan
    ``device_unavailable``. ``directorio`` (los usuarios de ``identity``) resuelve el
    ``owner`` con el que un operador llega al teléfono de otro usuario. ``workspace`` es donde
    quedan las fotos y capturas; ``describe``, el describer de escena del agente (``None`` = sin él).
    """

    def _central() -> DeviceHub | None:
        channel = get_channel()
        return channel.devices if isinstance(channel, GatewayChannel) else None

    return build_device_tools(
        get_central=_central,
        get_turn_scope=get_turn_scope,
        get_directory=lambda: directory,
        agent=AgentRef(id=agent_id, name=agent_name),
        workspace=workspace,
        describe=describe,
    )
