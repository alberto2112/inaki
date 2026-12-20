"""``GET /v1/files/{file_id}``: la descarga autenticada de un adjunto. Solo el dueño."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import FileResponse

from inaki.channels.gateway.auth import Authenticated
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import (
    ORIGIN_AGENT,
    ORIGIN_USER,
    FileKind,
    SqliteFiles,
    is_voice_note,
)
from inaki.channels.gateway.thumbnails import ensure_thumbnail

logger = logging.getLogger(__name__)

_INLINE = ("image/", "audio/", "video/")
"""Lo que la app puede mostrar en línea; el resto se baja como adjunto."""

_NEVER_INLINE = frozenset({"image/svg+xml"})
"""Imágenes que pueden llevar script (un SVG con ``onload``): siempre como adjunto."""

SAFE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    # Si algo igual se abre en un WebView, que no pueda ejecutar ni cargar nada.
    "Content-Security-Policy": "sandbox; default-src 'none'",
}


MAX_LIMIT = 100
DEFAULT_LIMIT = 50
"""Tope y default de ``GET /v1/files``: un ``limit`` mayor se acota, como en los mensajes."""

_MAX_CURSOR = 200
_ORIGINS = {"user": ORIGIN_USER, "agent": ORIGIN_AGENT}


def encode_cursor(created: str, rowid: int) -> str:
    """El cursor opaco de la biblioteca: la posición ``(creado, rowid)`` de la última fila."""
    raw = json.dumps([created, rowid], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, int]:
    """Inversa de :func:`encode_cursor`; un cursor que no es nuestro es un 422."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded.encode()))
        created, rowid = value
        if not isinstance(created, str) or not isinstance(rowid, int) or isinstance(rowid, bool):
            raise ValueError
        return created, rowid
    except (ValueError, TypeError, binascii.Error):
        raise ErrorApi(422, "solicitud_invalida", "before: el cursor no es válido") from None


_THUMB_HEADERS = {
    **SAFE_HEADERS,
    # Un ``file_id`` nunca cambia de contenido: la miniatura tampoco. ``private``: es del dueño.
    "Cache-Control": "private, max-age=31536000, immutable",
}


def _inline(mime: str) -> bool:
    return mime.startswith(_INLINE) and mime not in _NEVER_INLINE


def register_file_routes(
    app: FastAPI,
    *,
    authenticated: Callable[[Request], Awaitable[Authenticated]],
    files: SqliteFiles,
) -> None:
    @app.get("/v1/files")
    async def library(
        session_id: str | None = Query(default=None, min_length=1, max_length=100),
        kind: FileKind | None = None,
        origin: Literal["user", "agent"] | None = None,
        q: str | None = Query(default=None, max_length=200),
        before: str | None = Query(default=None, min_length=1, max_length=_MAX_CURSOR),
        after_file: str | None = Query(default=None, min_length=1, max_length=100),
        order: Literal["newest", "oldest"] = "newest",
        limit: int = Query(default=DEFAULT_LIMIT, ge=1),
        auth: Authenticated = Depends(authenticated),
    ) -> dict[str, Any]:
        """Los ficheros del usuario (con sesión), del más nuevo al más viejo (``order=oldest``:
        al revés).

        Filtros opcionales: ``session_id``, ``kind``, ``origin`` y ``q`` (subcadena del nombre,
        sin distinguir mayúsculas; vacío = sin filtro). ``before`` es el ``siguiente`` de la página
        anterior: un string opaco, válido en el mismo ``order``. ``after_file`` empieza justo
        después de ese fichero en el orden pedido (404 si no es del usuario); no va con ``before``.
        Cada item dice si es una nota de voz (``voz``).
        """
        if after_file is not None and before is not None:
            raise ErrorApi(422, "solicitud_invalida", "after_file y before no van juntos")
        after = decode_cursor(before) if before is not None else None
        if after_file is not None:
            after = await files.position(auth.user.user_id, after_file)
            if after is None:
                raise ErrorApi(404, "fichero_no_encontrado", "El fichero no existe.")
        capped = min(limit, MAX_LIMIT)
        rows, more = await files.list_page(
            auth.user.user_id,
            session_id=session_id,
            kind=kind,
            origin=_ORIGINS[origin] if origin is not None else None,
            query=(q or "").strip() or None,
            after=after,
            oldest_first=order == "oldest",
            limit=capped,
        )
        items = [
            {
                **f.a_json(),
                "session_id": f.session_id,
                "mensaje_id": f.message_id,
                "creado": f.created.isoformat(),
                "voz": is_voice_note(f),
            }
            for f, _ in rows
        ]
        last = rows[-1] if rows else None
        return {
            "ficheros": items,
            "siguiente": (
                encode_cursor(last[0].created.isoformat(), last[1]) if more and last else None
            ),
        }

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
            headers=SAFE_HEADERS,
        )

    @app.get("/v1/files/{file_id}/thumb")
    async def thumbnail(file_id: str, auth: Authenticated = Depends(authenticated)) -> FileResponse:
        """Miniatura JPEG (lado mayor 320 px, orientación EXIF aplicada) de una imagen.

        Mismos 404 que la descarga para un fichero ajeno, inexistente o ya no presente en disco;
        ``404 miniatura_no_disponible`` si no es una imagen que Pillow pueda abrir (vídeo, audio,
        documento, SVG, imagen corrupta). Se genera al primer pedido y queda cacheada en disco.
        """
        file = await files.get(file_id)
        if file is None or file.user_id != auth.user.user_id:
            raise ErrorApi(404, "fichero_no_encontrado", "El fichero no existe.")
        path = Path(file.path)
        if not path.is_file():
            logger.warning("Gateway: el fichero %s ya no está en disco", file.file_id)
            raise ErrorApi(404, "fichero_no_encontrado", "El fichero no existe.")
        unavailable = ErrorApi(404, "miniatura_no_disponible", "El fichero no tiene miniatura.")
        if not file.mime.startswith("image/") or file.mime in _NEVER_INLINE:
            raise unavailable
        thumb = await asyncio.to_thread(ensure_thumbnail, path, files.thumbs_dir, file.sha256)
        if thumb is None:
            raise unavailable
        return FileResponse(thumb, media_type="image/jpeg", headers=_THUMB_HEADERS)
