"""FileDelivery — el núcleo de entrega que comparten ``send_file`` y ``send_artifact``.

Una tool que entrega ficheros al chat del turno hace siempre lo mismo, en dos tiempos:

1. :meth:`FileDelivery.open` — ANTES de tocar ficheros: contexto del turno, rechazo de
   turnos efímeros, destino (``reply_to`` si el canal lo declara, si no ``chat_id``),
   outbound del canal en el ``ChannelOutboundRegistry`` y si el canal sabe llevar ese
   ``kind``. Un turno sin remitente (``agent_send`` del scheduler, ``[bg-N]``) corre sin
   ``ChannelContext`` pero dentro de una conversación: entrega a la de su ``TurnScope``
   (para ``agent_send``, la de su ``output_channel``). Sin ninguna de las dos, no hay
   destino y falla.
2. :meth:`FileDelivery.send` — con los paths ya resueltos: un ``stat`` por fichero (existe,
   es regular, no supera el tope del canal), el envío con ``record_history`` según el dueño
   único del rastro, y el mapeo de errores (los del fichero no se reintentan; los del
   transporte sí).

Dueño único del rastro: con ``chat_history.persist_tool_calls`` activo el tool loop ya
persiste la llamada y se manda ``record_history=False`` para que el adapter no duplique la
fila. Ver ``IChannelOutbound`` y la nota ``outbound-send-single-owner``.
"""

from __future__ import annotations

import json
import logging
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.channel_port import IChannelOutbound
from inaki.kernel.ports.tool_port import ToolResult
from inaki.shared.channel_context import ChannelContext, TurnScope

logger = logging.getLogger(__name__)

_MB = 1024 * 1024


@dataclass(frozen=True)
class DeliveryFailure:
    """Por qué no se entregó nada, y si tiene sentido que el modelo reintente."""

    message: str
    retryable: bool = False


@dataclass(frozen=True)
class DeliveryTarget:
    """A dónde va la entrega de este turno: canal, destino y su outbound."""

    channel: str
    destination: str
    adapter: IChannelOutbound


def failure_result(tool_name: str, message: str, *, retryable: bool) -> ToolResult:
    """El ``ToolResult`` de un fallo de entrega, con el mismo formato en las dos tools."""
    return ToolResult(
        tool_name=tool_name,
        output=json.dumps({"success": False, "error": message}, ensure_ascii=False),
        success=False,
        error=message,
        retryable=retryable,
    )


class FileDelivery:
    def __init__(
        self,
        registry: ChannelOutboundRegistry,
        get_channel_context: Callable[[], ChannelContext | None],
        *,
        get_turn_scope: Callable[[], TurnScope | None] | None = None,
        tool_calls_persisted: bool = False,
        max_bytes_by_channel: Mapping[str, int] | None = None,
    ) -> None:
        self._registry = registry
        self._get_channel_context = get_channel_context
        # Respaldo para los turnos sin ``ChannelContext``: la conversación del turno.
        self._get_turn_scope = get_turn_scope
        # ``chat_history.persist_tool_calls`` del agente: si está activo, el tool loop
        # ya es dueño del rastro de este envío y el adapter no debe duplicarlo.
        self._tool_calls_persisted = tool_calls_persisted
        # Tope por canal (``ctx.channel_type``) del peso de CADA fichero; un canal que
        # no figura no tiene tope propio (lo impone su transporte).
        self.max_bytes_by_channel = dict(max_bytes_by_channel or {})

    def open(
        self, tool_name: str, kind: OutboundKind, label: str
    ) -> DeliveryTarget | DeliveryFailure:
        """El destino de la entrega de este turno, o por qué no hay ninguno.

        ``label`` nombra lo que se quiere enviar en el error de un canal que no soporta
        ``kind`` (``send_file`` pasa su ``content_type``).
        """
        ctx = self._get_channel_context()
        if ctx is None:
            scope = self._get_turn_scope() if self._get_turn_scope is not None else None
            if scope is None or not scope.channel or not scope.chat_id:
                return DeliveryFailure(
                    f"{tool_name} solo funciona dentro de una conversación: este turno no "
                    "tiene ninguna a la que entregar el fichero."
                )
            # Turno sin remitente: el destino es la conversación del turno, que fijó
            # quien lo lanzó (el ``output_channel`` de la tarea), nunca el modelo.
            channel, destination = scope.channel, scope.chat_id
        else:
            if ctx.ephemeral:
                return DeliveryFailure(
                    f"{tool_name} no funciona en una conversación efímera: no hay dónde "
                    "entregar el fichero. Decíselo al usuario en el texto de la respuesta."
                )
            channel = ctx.channel_type
            destination = ctx.reply_to or ctx.chat_id or ""
            if not destination:
                return DeliveryFailure("no hay destino en el contexto del turno — no puedo enviar.")

        try:
            adapter = self._registry.get(channel)
        except KeyError as exc:
            return DeliveryFailure(str(exc))

        if kind not in adapter.capabilities():
            supported = sorted(
                k.value for k in adapter.capabilities() if k is not OutboundKind.TEXT
            )
            return DeliveryFailure(
                f"El canal '{channel}' no soporta content_type={label!r}. Soportados: {supported}"
            )
        return DeliveryTarget(channel=channel, destination=destination, adapter=adapter)

    async def send(
        self,
        target: DeliveryTarget,
        *,
        tool_name: str,
        kind: OutboundKind,
        label: str,
        paths: list[Path],
        caption: str | None,
    ) -> DeliveryFailure | None:
        """Entrega ``paths`` por ``target``; ``None`` si salió, o por qué no salió nada."""
        problem = self._check_files(target.channel, paths)
        if problem is not None:
            return DeliveryFailure(problem)

        try:
            await target.adapter.send(
                chat_id=target.destination,
                kind=kind,
                sources=paths,
                caption=caption,
                record_history=not self._tool_calls_persisted,
            )
        except (FileNotFoundError, ValueError) as exc:
            return DeliveryFailure(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "%s: error enviando %s por el canal %s", tool_name, label, target.channel
            )
            return DeliveryFailure(f"transport error: {exc}", retryable=True)
        return None

    def _check_files(self, channel: str, paths: list[Path]) -> str | None:
        """El mensaje de error del primer fichero inservible, o ``None`` si todos sirven.

        Un solo ``stat`` por path: así lo que se valida es lo que se pesa, sin carrera entre
        "existe" y "cuánto pesa". Inservible es: desaparecido, no regular (un directorio) o
        más pesado que el tope del canal.
        """
        limit = self.max_bytes_by_channel.get(channel)
        for path in paths:
            try:
                info = path.stat()
            except OSError:
                return f"archivo no encontrado: {path}"
            if not stat.S_ISREG(info.st_mode):
                return f"'{path.name}' no es un fichero (¿un directorio?): {path}"
            if limit is not None and info.st_size > limit:
                return (
                    f"'{path.name}' supera el límite de {limit / _MB:g} MB para enviar "
                    f"ficheros por el canal '{channel}'. No se envió nada."
                )
        return None
