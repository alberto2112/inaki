"""Adaptador de ``IMessageDelivery`` sobre el ``IChannelSender`` del kernel."""

from __future__ import annotations

from inaki.kernel.ports.channel_port import IChannelSender


class ChannelDelivery:
    """Entrega el aviso de vínculo nuevo por el outbound del agente (el router).

    ``record_history=False``: el aviso es del sistema, no una réplica del agente; no
    debe quedar en su historial (invariante ``outbound-send-single-owner``).

    El aviso es la alarma ante un token robado: si el router lo resolvió a OTRO destino
    (la cascada de fallback, p. ej. un ``file://``), no llegó a la puerta y se levanta
    para que el llamador lo loguee en vez de darlo por entregado.
    """

    def __init__(self, sender: IChannelSender) -> None:
        self._sender = sender

    async def send(self, target: str, text: str, *, agent_id: str) -> None:
        result = await self._sender.send_message(
            target, text, agent_id=agent_id, record_history=False
        )
        if result.resolved_target != target:
            raise RuntimeError(
                f"el aviso para {target} no llegó: el router lo resolvió a {result.resolved_target}"
            )
