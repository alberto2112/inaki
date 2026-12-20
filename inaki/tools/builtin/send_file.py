"""SendFileTool — el LLM manda un fichero al chat del turno actual, sea cual sea el canal.

Es la tool agnóstica de canal: resuelve el outbound por ``ctx.channel_type`` en el
``ChannelOutboundRegistry`` del agente y le pide el ``kind`` que el canal declare en
``capabilities()``. Hoy lo sirven Telegram y el gateway (la app); un canal nuevo con
outbound registrado la hereda sin tocar esta tool. ``send_to_telegram`` sigue existiendo
con su contrato (un nombre de tool consumido no se rompe).

Destino: el chat DEL TURNO, nunca elegible por el modelo. El canal lo fija en el
``ChannelContext``: ``reply_to`` si lo declara (el gateway: ``"<usuario>/<sesion>"``; la
``session_id`` pelada no basta, sin usuario no hay dueño del fichero) y si no ``chat_id``
(Telegram). Un turno efímero (``ctx.ephemeral``) no tiene dónde entregar y se rechaza.
Un turno sin remitente (``agent_send`` del scheduler, ``[bg-N]``) no tiene ``ChannelContext``
pero sí conversación: entrega a la de su ``TurnScope`` (en ``agent_send``, la de su
``output_channel``, que por defecto es la conversación desde la que se agendó). Sin
ninguna de las dos, falla como siempre.

Dueño único del rastro: igual que ``send_to_telegram``, con
``chat_history.persist_tool_calls`` activo el tool loop ya persiste la llamada y la tool
manda ``record_history=False`` para que el adapter no duplique la fila. Ver
``IChannelOutbound`` y la nota ``outbound-send-single-owner``.

La entrega (contexto, destino, outbound, topes, rastro, errores) es
:class:`~inaki.tools.builtin.file_delivery.FileDelivery`, compartida con ``send_artifact``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.channel_context import ChannelContext, TurnScope
from inaki.shared.path_resolution import (
    ContainmentMode,
    WorkspaceEscapeError,
    resolve_attachment_paths,
)
from inaki.tools.builtin.file_delivery import DeliveryFailure, FileDelivery, failure_result

_CONTENT_TYPE_MAP: dict[str, OutboundKind] = {
    "photo": OutboundKind.PHOTO,
    "audio": OutboundKind.AUDIO,
    "voice": OutboundKind.VOICE,
    "video": OutboundKind.VIDEO,
    "file": OutboundKind.FILE,
    "album": OutboundKind.ALBUM,
}

_VALID_TYPES = tuple(_CONTENT_TYPE_MAP.keys())


class SendFileTool(ITool):
    name = "send_file"
    description = (
        "Send a file to the user in the CURRENT conversation, through the channel it is "
        "happening on (the mobile app or Telegram). "
        "Required: 'content_type' (one of 'photo', 'audio', 'voice', 'video', 'file', 'album') and "
        "'filename' (a local path under the agent's workspace). "
        "For 'album', 'filename' MUST be an array of paths to photos. "
        "Optional: 'caption' (shown with the file; for albums applied to the first "
        "photo). The destination is automatic — you cannot choose who receives the file. "
        "It fails (nothing is sent) when the file is larger than the channel's limit, "
        "when the channel cannot carry that content_type, or in a temporary (ephemeral) "
        "conversation. In a scheduled task it goes to the conversation the task reports "
        "to; with no conversation at all it fails."
    )
    routing_keywords = (
        "mandame el archivo, mándame el fichero, pásame el archivo, envíame el documento, "
        "mandame la foto, mándame el audio, mándame el video, adjunta el archivo, "
        "manda el fichero a la app, envía el archivo por aquí, súbelo al chat, "
        "mándamelo por aquí, pásamelo por la app. "
        "send me the file, send the file to the app, attach the file, send the photo, "
        "send the document, send the audio, send the video, send this file here. "
        "envoie-moi le fichier, envoyer le fichier par ici, joindre le fichier, "
        "envoyer la photo, envoyer le document"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "content_type": {
                "type": "string",
                "enum": list(_VALID_TYPES),
                "description": (
                    "'photo' | 'audio' | 'voice' | 'video' | 'file' | 'album'. "
                    "Use 'voice' for a spoken voice note (e.g. generated speech; "
                    "OGG/Opus shows as a native voice message), 'audio' for music "
                    "or other audio tracks. "
                    "Use 'album' to send several photos grouped together."
                ),
            },
            "filename": {
                "description": (
                    "Local path under the workspace, OR (for 'album') an array of paths."
                ),
                "oneOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}, "minItems": 1},
                ],
            },
            "caption": {
                "type": "string",
                "description": "Optional caption shown with the file.",
            },
        },
        "required": ["content_type", "filename"],
    }

    def __init__(
        self,
        registry: ChannelOutboundRegistry,
        workspace: Path,
        containment: ContainmentMode,
        get_channel_context: Callable[[], ChannelContext | None],
        get_turn_scope: Callable[[], TurnScope | None] | None = None,
        tool_calls_persisted: bool = False,
        max_bytes_by_channel: Mapping[str, int] | None = None,
    ) -> None:
        self._workspace = workspace
        self._containment = containment
        self._delivery = FileDelivery(
            registry,
            get_channel_context,
            get_turn_scope=get_turn_scope,
            tool_calls_persisted=tool_calls_persisted,
            max_bytes_by_channel=max_bytes_by_channel,
        )
        # Tope por canal del peso de CADA fichero (lo aplica el núcleo de entrega).
        self._max_bytes_by_channel = self._delivery.max_bytes_by_channel

    async def execute(self, **kwargs: Any) -> ToolResult:
        content_type = str(kwargs.get("content_type") or "").strip().lower()
        if content_type not in _CONTENT_TYPE_MAP:
            return self._fail(
                f"content_type inválido: {content_type!r}. Válidos: {sorted(_VALID_TYPES)}",
                retryable=False,
            )
        caption = kwargs.get("caption")
        if caption is not None:
            caption = str(caption).strip() or None

        kind = _CONTENT_TYPE_MAP[content_type]
        target = self._delivery.open(self.name, kind, content_type)
        if isinstance(target, DeliveryFailure):
            return self._fail(target.message, retryable=target.retryable)

        try:
            paths = resolve_attachment_paths(
                kwargs.get("filename"), content_type, self._workspace, self._containment
            )
        except (ValueError, WorkspaceEscapeError, FileNotFoundError) as exc:
            return self._fail(str(exc), retryable=False)

        failure = await self._delivery.send(
            target,
            tool_name=self.name,
            kind=kind,
            label=content_type,
            paths=paths,
            caption=caption,
        )
        if failure is not None:
            return self._fail(failure.message, retryable=failure.retryable)

        payload = {
            "sent": True,
            "content_type": content_type,
            "count": len(paths),
            "channel": target.channel,
        }
        return ToolResult(
            tool_name=self.name,
            output=json.dumps(payload, ensure_ascii=False),
            success=True,
        )

    def _fail(self, message: str, *, retryable: bool) -> ToolResult:
        return failure_result(self.name, message, retryable=retryable)
