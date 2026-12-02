"""Wiring del canal Android: lo que el composition root engancha en ``_CANALES_GLOBALES``."""

from __future__ import annotations

from collections.abc import Mapping

from inaki.channels.android.channel import AndroidChannel
from inaki.channels.android.config import AndroidListenerConfig
from inaki.channels.android.ports import AgenteAlcanzable
from inaki.kernel.ports.channel_port import IChannel
from inaki.kernel.ports.identity_port import IIdentityGate


def build_android_channel(
    listener: AndroidListenerConfig,
    agentes: Mapping[str, AgenteAlcanzable],
    identity_gate: IIdentityGate,
) -> IChannel:
    """Un ``AndroidChannel`` por proceso, con SOLO los agentes que declaran el canal."""
    return AndroidChannel(listener, agentes, identity_gate)
