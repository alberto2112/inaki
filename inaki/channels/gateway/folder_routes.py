"""Rutas de las carpetas: ``/v1/folders*`` y ``PUT /v1/sessions/{id}/folder``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from inaki.channels.gateway.auth import Authenticated
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.folders import (
    FolderNameTakenError,
    FolderNotFoundError,
    FolderService,
    InboxNotFilableError,
)
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.service import SessionNotFoundError

MAX_NAME_CHARS = 200
FOLDER_ID = r"^[A-Za-z0-9_-]{1,64}$"
"""El id lo pone la app (un UUID): así repetir la creación no crea otra."""
POSITION_LIMIT = 2**31 - 1
"""La app guarda la posición en un entero de 32 bits."""


def _clean_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("el nombre no puede estar vacío")
    return value


class CreateFolderRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    carpeta_id: str = Field(pattern=FOLDER_ID)
    nombre: str = Field(max_length=MAX_NAME_CHARS)
    posicion: int = Field(ge=-POSITION_LIMIT, le=POSITION_LIMIT)

    _clean = field_validator("nombre")(_clean_name)


class ChangeFolderRequest(BaseModel):
    """Lo que no viene no se toca: dos dispositivos pueden cambiar cosas distintas a la vez."""

    model_config = ConfigDict(extra="forbid")

    nombre: str = Field(default="", max_length=MAX_NAME_CHARS)
    posicion: int = Field(default=0, ge=-POSITION_LIMIT, le=POSITION_LIMIT)

    _clean = field_validator("nombre")(_clean_name)

    @model_validator(mode="after")
    def _something(self) -> ChangeFolderRequest:
        if not self.model_fields_set:
            raise ValueError("falta nombre o posicion")
        return self


class FileSessionRequest(BaseModel):
    """``carpeta_id`` es obligatorio: ``null`` saca la sesión de su carpeta."""

    model_config = ConfigDict(extra="forbid")

    carpeta_id: str | None


def register_folder_routes(
    app: FastAPI,
    *,
    authenticated: Callable[[Request], Awaitable[Authenticated]],
    agents: Mapping[str, ReachableAgent],
    service: FolderService,
) -> None:
    def _allowed(auth: Authenticated) -> list[str]:
        return [a for a in agents if auth.user.allows(a)]

    def _not_found() -> ErrorApi:
        return ErrorApi(404, "carpeta_no_encontrada", "La carpeta no existe.")

    @app.get("/v1/folders")
    async def list_folders(auth: Authenticated = Depends(authenticated)) -> dict[str, Any]:
        items = await service.list_items(auth.user.user_id, _allowed(auth))
        return {"carpetas": [f.to_json() for f in items]}

    @app.post("/v1/folders")
    async def create_folder(
        body: CreateFolderRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        """Crea la carpeta. Si el nombre ya existe responde con la que hay (su id es otro)."""
        try:
            folder = await service.create(
                auth.user.user_id, body.carpeta_id, body.nombre, body.posicion, _allowed(auth)
            )
        except FolderNotFoundError:
            raise _not_found() from None
        return {"carpeta": folder.to_json()}

    @app.patch("/v1/folders/{folder_id}")
    async def change_folder(
        folder_id: str, body: ChangeFolderRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        given = body.model_fields_set
        try:
            folder = await service.update(
                auth.user.user_id,
                folder_id,
                body.nombre if "nombre" in given else None,
                body.posicion if "posicion" in given else None,
                _allowed(auth),
            )
        except FolderNotFoundError:
            raise _not_found() from None
        except FolderNameTakenError:
            raise ErrorApi(
                409, "carpeta_existente", "Ya hay otra carpeta con ese nombre."
            ) from None
        return {"carpeta": folder.to_json()}

    @app.delete("/v1/folders/{folder_id}", status_code=204)
    async def delete_folder(folder_id: str, auth: Authenticated = Depends(authenticated)) -> None:
        """204 también si ya no estaba. Sus sesiones quedan sin carpeta."""
        await service.delete(auth.user.user_id, folder_id)

    @app.put("/v1/sessions/{session_id}/folder")
    async def file_session(
        session_id: str, body: FileSessionRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        try:
            await service.file(auth.user.user_id, session_id, body.carpeta_id)
        except SessionNotFoundError:
            raise ErrorApi(404, "sesion_no_encontrada", "La sesión no existe.") from None
        except FolderNotFoundError:
            raise _not_found() from None
        except InboxNotFilableError:
            raise ErrorApi(
                409, "bandeja_sin_carpeta", "La Bandeja no va en ninguna carpeta."
            ) from None
        return {"session_id": session_id, "carpeta_id": body.carpeta_id}
