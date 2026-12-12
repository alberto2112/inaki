"""``GET /v1/files/{file_id}``: la descarga autenticada de un adjunto. Solo el dueño."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse

from inaki.channels.gateway.auth import Authenticated
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import SqliteFiles

logger = logging.getLogger(__name__)

_INLINE = ("image/", "audio/", "video/")
"""Lo que la app puede mostrar en línea; el resto se baja como adjunto."""

_NEVER_INLINE = frozenset({"image/svg+xml"})
"""Imágenes que pueden llevar script (un SVG con ``onload``): siempre como adjunto."""

_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    # Si algo igual se abre en un WebView, que no pueda ejecutar ni cargar nada.
    "Content-Security-Policy": "sandbox; default-src 'none'",
}


def _inline(mime: str) -> bool:
    return mime.startswith(_INLINE) and mime not in _NEVER_INLINE


def register_file_routes(
    app: FastAPI,
    *,
    authenticated: Callable[[Request], Awaitable[Authenticated]],
    files: SqliteFiles,
) -> None:
    @app.get("/v1/files/{file_id}")
    async def download(file_id: str, auth: Authenticated = Depends(authenticated)) -> FileResponse:
        file = await files.get(file_id)
        # Ajeno e inexistente son lo mismo para el cliente: un 404 que no confirma que el id existe.
        if file is None or file.user_id != auth.user.user_id:
            raise ErrorApi(404, "fichero_no_encontrado", "El fichero no existe.")
        path = Path(file.path)
        if not path.is_file():
            logger.warning("Gateway: el fichero %s ya no está en disco", file.file_id)
            raise ErrorApi(404, "fichero_no_encontrado", "El fichero no existe.")
        return FileResponse(
            path,
            media_type=file.mime,
            filename=file.name,
            content_disposition_type="inline" if _inline(file.mime) else "attachment",
            headers=_HEADERS,
        )
