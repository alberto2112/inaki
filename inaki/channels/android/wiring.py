"""Wiring del canal Android: lo que el composition root engancha en ``_CANALES_GLOBALES``."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from inaki.channels.android.channel import AndroidChannel
from inaki.channels.android.config import AndroidListenerConfig
from inaki.channels.android.entrega import EntregaProactiva
from inaki.channels.android.outbound import AndroidChannelOutbound
from inaki.channels.android.ports import AgenteAlcanzable
from inaki.kernel.ports.channel_port import IChannel, IChannelOutbound
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.identity_port import IIdentityGate


def build_android_channel(
    listener: AndroidListenerConfig,
    agentes: Mapping[str, AgenteAlcanzable],
    identity_gate: IIdentityGate,
) -> IChannel:
    """Un ``AndroidChannel`` por proceso, con SOLO los agentes que declaran el canal."""
    return AndroidChannel(listener, agentes, identity_gate)


def build_android_outbound(
    get_canal: Callable[[], object | None], history: IHistoryStore, agent_id: str
) -> IChannelOutbound:
    """El egress de Android de UN agente, con enlace tardío al canal global.

    El outbound se registra en la pasada 3 del ensamblado y el ``AndroidChannel`` se
    construye en la 5: ``get_canal`` (que lee ``registros.enlaces["android"]``) se llama
    recién al enviar. Si lo que devuelve no es un ``AndroidChannel`` se trata como
    "canal no disponible".
    """

    def _entrega() -> EntregaProactiva | None:
        canal = get_canal()
        return canal.entrega if isinstance(canal, AndroidChannel) else None

    return AndroidChannelOutbound(_entrega, history, agent_id)
