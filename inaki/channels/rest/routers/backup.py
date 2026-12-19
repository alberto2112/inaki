"""``/admin/backup`` — lo que la tool ``backup`` no puede llevar: contraseñas y binarios.

  POST /admin/backup/exports                 — lanza una exportación (con o sin datos sensibles)
  GET  /admin/backup/exports/{job_id}/download — el ZIP de una exportación terminada

Catálogo, estado y cancelación son la tool ``backup`` por ``POST /admin/tool/invoke``
(canal THIN: una capacidad, una implementación). Requieren ``X-Admin-Key``.

La contraseña del nivel sensible viaja SOLO en el cuerpo de este POST: el cuerpo se lee
a mano (no con un modelo de pydantic) para que ningún error de validación la devuelva en
un 422, y no llega a ningún log ni al registro del job.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from inaki.channels.rest.routers.deps import check_admin_auth
from inaki.shared.errors import BackupError, BackupInProgressError

if TYPE_CHECKING:
    from inaki.channels.rest.ports import AdminBackup

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/backup", tags=["backup"], dependencies=[Depends(check_admin_auth)]
)

_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "sandbox; default-src 'none'",
}


def _backup(request: Request) -> AdminBackup:
    backup = getattr(request.app.state, "backup", None)
    if backup is None:
        raise HTTPException(status_code=503, detail="Las copias de seguridad no están montadas.")
    return backup


@router.post("/exports", status_code=202)
async def start_export(request: Request) -> dict[str, object]:
    """Cuerpo: los campos de la selección (``agents``, ``sub_agents``, ``databases``,
    ``extensions``, ``config``, ``workspace``, ``include_caches``) y, para incluir las
    credenciales cifradas, ``password`` (mínimo 8 caracteres). Devuelve el job, en cola."""
    backup = _backup(request)
    try:
        body = json.loads(await request.body() or b"{}")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="El cuerpo no es JSON válido.") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="El cuerpo es un objeto JSON.")
    password = body.pop("password", None)
    if password is not None and not isinstance(password, str):
        raise HTTPException(status_code=400, detail="'password' es un texto.")
    try:
        return await backup.export(body, password=password)
    except BackupInProgressError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except BackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/exports/{job_id}/download")
async def download(job_id: str, request: Request) -> FileResponse:
    path = _backup(request).download(job_id)
    # Inexistente, en curso, fallida o caducada: lo mismo para el cliente.
    if path is None:
        raise HTTPException(status_code=404, detail="La copia no existe o ya no está disponible.")
    logger.info("Backup: descarga de %s (%d bytes)", job_id, path.stat().st_size)
    return FileResponse(
        path,
        media_type="application/zip",
        filename=path.name,
        content_disposition_type="attachment",
        headers=_HEADERS,
    )
