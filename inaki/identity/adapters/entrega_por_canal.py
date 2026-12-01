"""Adaptador de ``IEntregaDeMensajes`` sobre el ``IChannelSender`` del kernel."""

from __future__ import annotations

from inaki.kernel.ports.channel_port import IChannelSender


class EntregaPorCanal:
    """Entrega el aviso de vínculo nuevo por el outbound del agente (el router).

    ``record_history=False``: el aviso es del sistema, no una réplica del agente; no
    debe quedar en su historial (invariante ``outbound-send-single-owner``).

    El aviso es la alarma ante un token robado: si el router lo resolvió a OTRO destino
    (la cascada de fallback, p. ej. un ``file://``), no llegó a la puerta y se levanta
    para que el llamador lo loguee en vez de darlo por entregado.
    """

    def __init__(self, sender: IChannelSender) -> None:
        self._sender = sender

    async def enviar(self, destino: str, texto: str, *, agent_id: str) -> None:
        resultado = await self._sender.send_message(
            destino, texto, agent_id=agent_id, record_history=False
        )
        if resultado.resolved_target != destino:
            raise RuntimeError(
                f"el aviso para {destino} no llegó: el router lo resolvió a "
                f"{resultado.resolved_target}"
            )
