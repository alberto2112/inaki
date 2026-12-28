"""``GatewayChannelOutbound``: el egress del canal gateway para UN agente.

Se registra en el ``ChannelOutboundRegistry`` del agente al ensamblar (pasada 3), cuando el
canal global todavía no existe: por eso recibe un ``get_delivery`` de enlace tardío que
resuelve la entrega real recién al enviar. Es un adaptador fino: el destino, la sesión y el
historial los decide ``ProactiveDelivery``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from inaki.channels.gateway.delivery import ProactiveDelivery
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.channel_port import IChannelOutbound
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.shared.message import Message


class GatewayChannelOutbound(IChannelOutbound):
    channel_name = "gateway"
    shows_thinking = False
    """El razonamiento va por SSE (``turn.thinking``), no como un mensaje "Thinking..."."""

    def __init__(
        self,
        get_delivery: Callable[[], ProactiveDelivery | None],
        history: IHistoryStore,
        agent_id: str,
    ) -> None:
        self._get_delivery = get_delivery
        self._history = history
        self._agent_id = agent_id

    def capabilities(self) -> set[OutboundKind]:
        return set(OutboundKind)

    async def send(
        self,
        *,
        chat_id: str,
        kind: OutboundKind,
        text: str | None = None,
        sources: list[Path] | None = None,
        caption: str | None = None,
        record_history: bool = True,
        secret: bool = False,
    ) -> None:
        if kind not in self.capabilities():
            raise ValueError(
                f"El canal 'gateway' no soporta kind={kind.value!r}. "
                f"Kinds soportados: {[k.value for k in self.capabilities()]}"
            )
        self._validate(kind, text, sources)
        delivery = self._get_delivery()
        if delivery is None:
            raise RuntimeError(
                "El canal gateway no está disponible (no se construyó en este proceso)."
            )
        if secret:
            if kind is not OutboundKind.TEXT:
                raise ValueError("Un secreto solo se entrega como texto.")
            await delivery.deliver_secret(
                agent_id=self._agent_id, history=self._history, chat_id=chat_id, text=text or ""
            )
            return
        await delivery.deliver(
            agent_id=self._agent_id,
            history=self._history,
            chat_id=chat_id,
            text=text,
            record_history=record_history,
            kind=kind,
            sources=sources,
            caption=caption,
        )

    async def messages_taken(self, *, chat_id: str, messages: Sequence[Message]) -> None:
        """Un turno de fondo (scheduler, ``bg-N``) también puede leer lo que estaba en cola."""
        delivery = self._get_delivery()
        if delivery is not None:
            await delivery.announce_taken(
                agent_id=self._agent_id, history=self._history, chat_id=chat_id, messages=messages
            )

    async def history_chat_id(self, chat_id: str) -> str:
        """La sesión donde cae una entrega a ``chat_id`` (la decide ``ProactiveDelivery``)."""
        delivery = self._get_delivery()
        if delivery is None:
            raise RuntimeError(
                "El canal gateway no está disponible (no se construyó en este proceso)."
            )
        return await delivery.history_chat_id(
            agent_id=self._agent_id, history=self._history, chat_id=chat_id
        )

    @staticmethod
    def _validate(kind: OutboundKind, text: str | None, sources: list[Path] | None) -> None:
        """Las precondiciones de ``IChannelOutbound.send``, antes de tocar nada."""
        if kind is OutboundKind.TEXT:
            if not text or not text.strip():
                raise ValueError("el texto del mensaje no puede ser vacío para kind=TEXT")
            return
        source_list = sources or []
        if not source_list:
            raise ValueError(f"kind={kind.value!r} requiere al menos 1 source")
        if kind is not OutboundKind.ALBUM and len(source_list) != 1:
            raise ValueError(
                f"kind={kind.value!r} requiere exactamente 1 source; se recibieron {len(source_list)}"
            )
        for source in source_list:
            if not source.is_file():
                raise FileNotFoundError(f"El fichero no existe: {source}")
