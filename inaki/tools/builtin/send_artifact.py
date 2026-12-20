"""SendArtifactTool — el LLM empaqueta una página web del workspace y la manda al chat.

Un artifact (lienzo) es una carpeta con ``index.html`` en la raíz y sus assets con rutas
relativas. La tool la empaqueta en un ``.iart`` (ZIP, ver ``artifact_packager``) junto a la
carpeta y lo entrega como un ``OutboundKind.FILE`` más, por el MISMO núcleo de entrega que
``send_file`` (:class:`~inaki.tools.builtin.file_delivery.FileDelivery`): mismo destino,
mismos topes por canal, mismo dueño único del rastro. La app lo detecta por el mime y lo
muestra; Telegram lo recibe como un documento.

El destino se resuelve ANTES de empaquetar: un turno efímero o un canal que no lleva
ficheros falla sin escribir nada en el workspace.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.channel_context import ChannelContext, TurnScope
from inaki.tools.builtin.artifact_packager import ArtifactError, pack_artifact
from inaki.tools.builtin.file_delivery import DeliveryFailure, FileDelivery, failure_result

_LABEL = "file"
"""Lo que el canal tiene que saber llevar: un artifact viaja como un fichero."""


class SendArtifactTool(ITool):
    name = "send_artifact"
    description = (
        "Send an ARTIFACT (an interactive web page: chart, dashboard, mini app, rich "
        "document) to the user in the CURRENT conversation. Build it first as a folder "
        "under the workspace, e.g. 'artifacts/<name>/', with 'index.html' at the folder "
        "root and every other file (JS, CSS, images, data) referenced by RELATIVE paths "
        "('assets/app.js', never '/assets/app.js' nor 'file://'). Network access works "
        "(a CDN is fine), but prefer bundling libraries under 'assets/' so the page works "
        "offline. This tool packs the folder into '<name>.iart' next to it (overwritten on "
        "every send; keep the folder to edit and resend) and delivers it: the mobile app "
        "renders it inline, other channels get it as a file. "
        "Required: 'path' (the folder). Optional: 'caption'. "
        "It fails (nothing is sent) when 'index.html' is missing, the folder contains "
        "symlinks or too many files, the package exceeds the channel's size limit, or in "
        "a temporary (ephemeral) conversation."
    )
    routing_keywords = (
        "hazme un artifact, como artifact, en un lienzo, hazlo en un lienzo, página "
        "interactiva, mándame una página web, gráfico interactivo, panel interactivo, "
        "dashboard, mini app, visualización, canvas. "
        "make an artifact, as an artifact, canvas, interactive page, web page, "
        "interactive chart, dashboard, mini app, visualization, send me the page. "
        "fais un artifact, en canevas, page interactive, page web, graphique "
        "interactif, tableau de bord, mini application, visualisation"
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": (
                    "The artifact folder under the workspace (e.g. 'artifacts/chart'), "
                    "with 'index.html' at its root. Not the workspace root itself."
                ),
            },
            "caption": {
                "type": "string",
                "description": "Optional caption shown with the artifact.",
            },
        },
        "required": ["path"],
    }

    def __init__(
        self,
        registry: ChannelOutboundRegistry,
        workspace: Path,
        get_channel_context: Callable[[], ChannelContext | None],
        get_turn_scope: Callable[[], TurnScope | None] | None = None,
        tool_calls_persisted: bool = False,
        max_bytes_by_channel: Mapping[str, int] | None = None,
    ) -> None:
        self._workspace = workspace
        self._delivery = FileDelivery(
            registry,
            get_channel_context,
            get_turn_scope=get_turn_scope,
            tool_calls_persisted=tool_calls_persisted,
            max_bytes_by_channel=max_bytes_by_channel,
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        caption = kwargs.get("caption")
        if caption is not None:
            caption = str(caption).strip() or None

        target = self._delivery.open(self.name, OutboundKind.FILE, _LABEL)
        if isinstance(target, DeliveryFailure):
            return self._fail(target.message, retryable=target.retryable)

        try:
            packed = await asyncio.to_thread(
                pack_artifact, str(kwargs.get("path") or ""), self._workspace
            )
        except ArtifactError as exc:
            return self._fail(str(exc), retryable=False)

        failure = await self._delivery.send(
            target,
            tool_name=self.name,
            kind=OutboundKind.FILE,
            label=_LABEL,
            paths=[packed.path],
            caption=caption,
        )
        if failure is not None:
            return self._fail(failure.message, retryable=failure.retryable)

        payload = {
            "sent": True,
            "path": str(packed.path),
            "files": packed.files,
            "channel": target.channel,
        }
        return ToolResult(
            tool_name=self.name,
            output=json.dumps(payload, ensure_ascii=False),
            success=True,
        )

    def _fail(self, message: str, *, retryable: bool) -> ToolResult:
        return failure_result(self.name, message, retryable=retryable)
