"""Rutas ``/v1/device/*``: el anuncio de tools del dispositivo (y si las comparte con los
operadores) y las respuestas a sus llamadas."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from inaki.channels.gateway.auth import Authenticated
from inaki.channels.gateway.devices import (
    DeviceHub,
    UnknownCallError,
    CallResolvedError,
    DeviceResponse,
)
from inaki.channels.gateway.errors import ErrorApi


class AnnouncementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(max_length=50)
    shared_with_operators: bool = False


class ResponseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    estado: Literal["ok", "error"]
    resultado: dict[str, Any] | None = None
    error: str | None = Field(default=None, min_length=1, max_length=64)
    detalle: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _consistent(self) -> ResponseRequest:
        if self.estado == "ok" and self.resultado is None:
            raise ValueError("estado 'ok' requiere 'resultado'")
        if self.estado == "error" and self.error is None:
            raise ValueError("estado 'error' requiere 'error'")
        return self


def register_device_routes(
    app: FastAPI,
    *,
    authenticated: Callable[[Request], Awaitable[Authenticated]],
    central: DeviceHub,
) -> None:
    @app.put("/v1/device/tools")
    async def announce(
        body: AnnouncementRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        accepted = central.announce(
            auth.device.device_id, body.tools, shared=body.shared_with_operators
        )
        return {"tools": accepted, "shared_with_operators": body.shared_with_operators}

    @app.post("/v1/device/tool-calls/{call_id}", status_code=204)
    async def responder(
        call_id: str, body: ResponseRequest, auth: Authenticated = Depends(authenticated)
    ) -> Response:
        if body.estado == "ok":
            response = DeviceResponse(ok=True, result=body.resultado)
        else:
            response = DeviceResponse.failure(body.error or "", body.detalle)
        try:
            central.resolver(auth.device.device_id, call_id, response)
        except UnknownCallError:
            raise ErrorApi(
                404,
                "llamada_desconocida",
                "La llamada no existe, venció o no es de este dispositivo.",
            ) from None
        except CallResolvedError:
            raise ErrorApi(409, "llamada_resuelta", "La llamada ya tiene respuesta.") from None
        return Response(status_code=204)
