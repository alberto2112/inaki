"""``AndroidChannelOutbound``: el egress del canal Android para UN agente.

Se registra en el ``ChannelOutboundRegistry`` del agente al ensamblar (pasada 3), cuando el
canal global todavía no existe: por eso recibe un ``get_entrega`` de enlace tardío que
resuelve la entrega real recién al enviar. Es un adaptador fino: el destino, la sesión y el
historial los decide ``EntregaProactiva``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from inaki.channels.android.entrega import EntregaProactiva
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.channel_port import IChannelOutbound
from inaki.kernel.ports.history_port import IHistoryStore


class AndroidChannelOutbound(IChannelOutbound):
    channel_name = "android"
    shows_thinking = False
    """El razonamiento va por SSE (``turn.thinking``), no como un mensaje "Thinking..."."""

    def __init__(
        self,
        get_entrega: Callable[[], EntregaProactiva | None],
        history: IHistoryStore,
        agent_id: str,
    ) -> None:
        self._get_entrega = get_entrega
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
    ) -> None:
        if kind not in self.capabilities():
            raise ValueError(
                f"El canal 'android' no soporta kind={kind.value!r}. "
                f"Kinds soportados: {[k.value for k in self.capabilities()]}"
            )
        self._validar(kind, text, sources)
        entrega = self._get_entrega()
        if entrega is None:
            raise RuntimeError(
                "El canal Android no está disponible (no se construyó en este proceso)."
            )
        await entrega.entregar(
            agent_id=self._agent_id,
            history=self._history,
            chat_id=chat_id,
            text=text,
            record_history=record_history,
            kind=kind,
            sources=sources,
            caption=caption,
        )

    @staticmethod
    def _validar(kind: OutboundKind, text: str | None, sources: list[Path] | None) -> None:
        """Las precondiciones de ``IChannelOutbound.send``, antes de tocar nada."""
        if kind is OutboundKind.TEXT:
            if not text or not text.strip():
                raise ValueError("el texto del mensaje no puede ser vacío para kind=TEXT")
            return
        fuentes = sources or []
        if not fuentes:
            raise ValueError(f"kind={kind.value!r} requiere al menos 1 source")
        if kind is not OutboundKind.ALBUM and len(fuentes) != 1:
            raise ValueError(
                f"kind={kind.value!r} requiere exactamente 1 source; se recibieron {len(fuentes)}"
            )
        for fuente in fuentes:
            if not fuente.is_file():
                raise FileNotFoundError(f"El fichero no existe: {fuente}")
