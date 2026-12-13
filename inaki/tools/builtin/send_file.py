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

Dueño único del rastro: igual que ``send_to_telegram``, con
``chat_history.persist_tool_calls`` activo el tool loop ya persiste la llamada y la tool
manda ``record_history=False`` para que el adapter no duplique la fila. Ver
``IChannelOutbound`` y la nota ``outbound-send-single-owner``.
"""

from __future__ import annotations

import json
import logging
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.channel_context import ChannelContext
from inaki.shared.path_resolution import (
    ContainmentMode,
    WorkspaceEscapeError,
    resolve_attachment_paths,
)

logger = logging.getLogger(__name__)

_CONTENT_TYPE_MAP: dict[str, OutboundKind] = {
    "photo": OutboundKind.PHOTO,
    "audio": OutboundKind.AUDIO,
    "voice": OutboundKind.VOICE,
    "video": OutboundKind.VIDEO,
    "file": OutboundKind.FILE,
    "album": OutboundKind.ALBUM,
}

_VALID_TYPES = tuple(_CONTENT_TYPE_MAP.keys())

_MB = 1024 * 1024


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
        "conversation."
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
        tool_calls_persisted: bool = False,
        max_bytes_by_channel: Mapping[str, int] | None = None,
    ) -> None:
        self._registry = registry
        self._workspace = workspace
        self._containment = containment
        self._get_channel_context = get_channel_context
        # ``chat_history.persist_tool_calls`` del agente: si está activo, el tool loop
        # ya es dueño del rastro de este envío y el adapter no debe duplicarlo.
        self._tool_calls_persisted = tool_calls_persisted
        # Tope por canal (``ctx.channel_type``) del peso de CADA fichero; un canal que
        # no figura no tiene tope propio (lo impone su transporte).
        self._max_bytes_by_channel = dict(max_bytes_by_channel or {})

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

        ctx = self._get_channel_context()
        if ctx is None:
            return self._fail(
                "send_file solo funciona dentro de una conversación activa.", retryable=False
            )
        if ctx.ephemeral:
            return self._fail(
                "send_file no funciona en una conversación efímera: no hay dónde entregar "
                "el fichero. Decíselo al usuario en el texto de la respuesta.",
                retryable=False,
            )
        destination = ctx.reply_to or ctx.chat_id
        if not destination:
            return self._fail(
                "no hay destino en el contexto del turno — no puedo enviar.", retryable=False
            )

        try:
            adapter = self._registry.get(ctx.channel_type)
        except KeyError as exc:
            return self._fail(str(exc), retryable=False)

        kind = _CONTENT_TYPE_MAP[content_type]
        if kind not in adapter.capabilities():
            supported = sorted(
                k.value for k in adapter.capabilities() if k is not OutboundKind.TEXT
            )
            return self._fail(
                f"El canal '{ctx.channel_type}' no soporta content_type={content_type!r}. "
                f"Soportados: {supported}",
                retryable=False,
            )

        try:
            paths = resolve_attachment_paths(
                kwargs.get("filename"), content_type, self._workspace, self._containment
            )
        except (ValueError, WorkspaceEscapeError, FileNotFoundError) as exc:
            return self._fail(str(exc), retryable=False)

        problem = self._check_files(ctx.channel_type, paths)
        if problem is not None:
            return self._fail(problem, retryable=False)

        try:
            await adapter.send(
                chat_id=destination,
                kind=kind,
                sources=paths,
                caption=caption,
                record_history=not self._tool_calls_persisted,
            )
        except (FileNotFoundError, ValueError) as exc:
            return self._fail(str(exc), retryable=False)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "send_file: error enviando %s por el canal %s", content_type, ctx.channel_type
            )
            return self._fail(f"transport error: {exc}", retryable=True)

        payload = {
            "sent": True,
            "content_type": content_type,
            "count": len(paths),
            "channel": ctx.channel_type,
        }
        return ToolResult(
            tool_name=self.name,
            output=json.dumps(payload, ensure_ascii=False),
            success=True,
        )

    def _check_files(self, channel: str, paths: list[Path]) -> str | None:
        """El mensaje de error del primer fichero inservible, o ``None`` si todos sirven.

        Un solo ``stat`` por path: así lo que se valida es lo que se pesa, sin carrera entre
        "existe" y "cuánto pesa". Inservible es: desaparecido, no regular (un directorio) o
        más pesado que el tope del canal.
        """
        limit = self._max_bytes_by_channel.get(channel)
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

    def _fail(self, message: str, *, retryable: bool) -> ToolResult:
        return ToolResult(
            tool_name=self.name,
            output=json.dumps({"success": False, "error": message}, ensure_ascii=False),
            success=False,
            error=message,
            retryable=retryable,
        )
