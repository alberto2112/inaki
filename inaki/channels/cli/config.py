"""Config del canal CLI (chat interactivo vía REST): sección ``channels.cli`` y su registro."""

from __future__ import annotations

from inaki.config.channels import register_channel
from inaki.config.schema._base import _ConfigBaseModel


class CliChannelConfig(_ConfigBaseModel):
    """
    Config tipada del canal CLI/REST.

    Es el bloque ``channels.cli`` que consume el admin server al armar el
    ``ChannelContext`` de un turno conversacional sin canal de mensajería.
    """

    user: str | None = None
    """Slug del usuario registrado que habla por el CLI (``inaki users``).

    El turno del CLI lleva su identidad, la misma que en Telegram y en el gateway:
    el agente lo reconoce sea cual sea el canal, con su memoria caliente y su digest
    en ``agents/main/<id>/people/<slug>/`` y los mismos recuerdos. También puebla
    ``{{CHANNEL.USERNAME}}``. Si el slug no es de un usuario registrado, el arranque
    lo avisa con un ERROR. ``None`` → el CLI no tiene identidad: sus recuerdos no se
    unen a los de ninguna persona y no hay memoria caliente ni digest."""


def register() -> None:
    """Registra la sección ``channels.cli`` en el módulo de config."""
    register_channel("cli", CliChannelConfig)
