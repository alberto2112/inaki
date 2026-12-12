"""Rutas ``/v1/device/*``: el anuncio de tools del dispositivo (y si las comparte con los
operadores) y las respuestas a sus llamadas."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from inaki.channels.gateway.auth import Autenticado
from inaki.channels.gateway.dispositivos import (
    CentralDeDispositivos,
    LlamadaDesconocidaError,
    LlamadaResueltaError,
    RespuestaDeDispositivo,
)
from inaki.channels.gateway.errores import ErrorApi


class AnuncioRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(max_length=50)
    shared_with_operators: bool = False


class RespuestaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    estado: Literal["ok", "error"]
    resultado: dict[str, Any] | None = None
    error: str | None = Field(default=None, min_length=1, max_length=64)
    detalle: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _coherente(self) -> RespuestaRequest:
        if self.estado == "ok" and self.resultado is None:
            raise ValueError("estado 'ok' requiere 'resultado'")
        if self.estado == "error" and self.error is None:
            raise ValueError("estado 'error' requiere 'error'")
        return self


def registrar_rutas_dispositivo(
    app: FastAPI,
    *,
    autenticado: Callable[[Request], Awaitable[Autenticado]],
    central: CentralDeDispositivos,
) -> None:
    @app.put("/v1/device/tools")
    async def anunciar(
        cuerpo: AnuncioRequest, auth: Autenticado = Depends(autenticado)
    ) -> dict[str, Any]:
        aceptadas = central.anunciar(
            auth.dispositivo.device_id, cuerpo.tools, compartido=cuerpo.shared_with_operators
        )
        return {"tools": aceptadas, "shared_with_operators": cuerpo.shared_with_operators}

    @app.post("/v1/device/tool-calls/{call_id}", status_code=204)
    async def responder(
        call_id: str, cuerpo: RespuestaRequest, auth: Autenticado = Depends(autenticado)
    ) -> Response:
        if cuerpo.estado == "ok":
            respuesta = RespuestaDeDispositivo(ok=True, resultado=cuerpo.resultado)
        else:
            respuesta = RespuestaDeDispositivo.fallo(cuerpo.error or "", cuerpo.detalle)
        try:
            central.resolver(auth.dispositivo.device_id, call_id, respuesta)
        except LlamadaDesconocidaError:
            raise ErrorApi(
                404,
                "llamada_desconocida",
                "La llamada no existe, venció o no es de este dispositivo.",
            ) from None
        except LlamadaResueltaError:
            raise ErrorApi(409, "llamada_resuelta", "La llamada ya tiene respuesta.") from None
        return Response(status_code=204)
