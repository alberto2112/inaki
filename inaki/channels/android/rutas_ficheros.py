"""``GET /v1/files/{file_id}``: la descarga autenticada de un adjunto. Solo el dueño."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse

from inaki.channels.android.auth import Autenticado
from inaki.channels.android.errores import ErrorApi
from inaki.channels.android.ficheros import SqliteFicheros

logger = logging.getLogger(__name__)

_INLINE = ("image/", "audio/", "video/")
"""Lo que la app puede mostrar en línea; el resto se baja como adjunto."""

_NUNCA_INLINE = frozenset({"image/svg+xml"})
"""Imágenes que pueden llevar script (un SVG con ``onload``): siempre como adjunto."""

_CABECERAS = {
    "X-Content-Type-Options": "nosniff",
    # Si algo igual se abre en un WebView, que no pueda ejecutar ni cargar nada.
    "Content-Security-Policy": "sandbox; default-src 'none'",
}


def _en_linea(mime: str) -> bool:
    return mime.startswith(_INLINE) and mime not in _NUNCA_INLINE


def registrar_rutas_ficheros(
    app: FastAPI,
    *,
    autenticado: Callable[[Request], Awaitable[Autenticado]],
    ficheros: SqliteFicheros,
) -> None:
    @app.get("/v1/files/{file_id}")
    async def descargar(file_id: str, auth: Autenticado = Depends(autenticado)) -> FileResponse:
        fichero = await ficheros.obtener(file_id)
        # Ajeno e inexistente son lo mismo para el cliente: un 404 que no confirma que el id existe.
        if fichero is None or fichero.usuario_id != auth.usuario.usuario_id:
            raise ErrorApi(404, "fichero_no_encontrado", "El fichero no existe.")
        ruta = Path(fichero.ruta)
        if not ruta.is_file():
            logger.warning("Android: el fichero %s ya no está en disco", fichero.file_id)
            raise ErrorApi(404, "fichero_no_encontrado", "El fichero no existe.")
        return FileResponse(
            ruta,
            media_type=fichero.mime,
            filename=fichero.nombre,
            content_disposition_type="inline" if _en_linea(fichero.mime) else "attachment",
            headers=_CABECERAS,
        )
