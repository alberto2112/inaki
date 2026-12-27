"""Rutas ``/v1/device/*``: lo que el dispositivo otorga a cada agente (y si lo comparte con
los operadores) y las respuestas a sus llamadas.

``PUT /v1/device/tools``, el anuncio plano de antes (un conjunto para TODOS los agentes), se
retiró: contesta ``410`` y borra lo que ese dispositivo había otorgado, para que una app
vieja nunca deje tools abiertas a cualquier agente.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Literal

from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from inaki.channels.gateway.auth import Authenticated
from inaki.channels.gateway.devices import (
    AgentGrant,
    CallResolvedError,
    DeviceHub,
    DeviceResponse,
    NotACaptureError,
    UnknownCallError,
)
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.ports import ReachableAgent


MAX_CAPTURE_BYTES = 10 * 1024 * 1024
"""Tope de la imagen de una captura. La app la reduce antes de subirla: queda muy por debajo."""

_JPEG_MAGIC = b"\xff\xd8\xff"


async def _read_capture(request: Request) -> bytes:
    """El cuerpo crudo, cortado con 413 al pasar del tope (``Content-Length`` puede mentir)."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_CAPTURE_BYTES:
            raise ErrorApi(
                413,
                "imagen_demasiado_grande",
                f"La imagen supera el máximo permitido ({MAX_CAPTURE_BYTES // (1024 * 1024)} MB).",
            )
    return bytes(body)


@contextmanager
def _call_errors() -> Iterator[None]:
    """Los errores de la central como respuestas de la API."""
    try:
        yield
    except UnknownCallError:
        raise ErrorApi(
            404,
            "llamada_desconocida",
            "La llamada no existe, venció o no es de este dispositivo.",
        ) from None
    except CallResolvedError:
        raise ErrorApi(409, "llamada_resuelta", "La llamada ya tiene respuesta.") from None
    except NotACaptureError:
        raise ErrorApi(
            422, "llamada_sin_imagen", "Esta llamada no se contesta con una imagen."
        ) from None


class AgentGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(max_length=50)
    shared_with_operators: bool = False


class AgentToolsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agents: dict[str, AgentGrantRequest]


class ResponseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "error"]
    result: dict[str, Any] | None = None
    error: str | None = Field(default=None, min_length=1, max_length=64)
    detail: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _consistent(self) -> ResponseRequest:
        if self.status == "ok" and self.result is None:
            raise ValueError("status 'ok' requires 'result'")
        if self.status == "error" and self.error is None:
            raise ValueError("status 'error' requires 'error'")
        return self


def register_device_routes(
    app: FastAPI,
    *,
    authenticated: Callable[[Request], Awaitable[Authenticated]],
    central: DeviceHub,
    agents: Mapping[str, ReachableAgent],
) -> None:
    @app.put("/v1/device/agent-tools")
    async def announce(
        body: AgentToolsRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        # El mismo filtro que ``/v1/me``: el agente tiene el canal activo y el usuario lo tiene.
        reachable = {
            agent_id: AgentGrant(frozenset(grant.tools), grant.shared_with_operators)
            for agent_id, grant in body.agents.items()
            if agent_id in agents and auth.user.allows(agent_id)
        }
        result = central.announce(auth.device.device_id, reachable)
        return {
            "agents": {
                agent_id: {
                    "tools": sorted(grant.tools),
                    "shared_with_operators": grant.shared,
                }
                for agent_id, grant in sorted(result.accepted.items())
            },
            "ignored": {
                "agents": sorted(set(body.agents) - set(reachable)),
                "tools": dict(sorted(result.ignored_tools.items())),
            },
        }

    @app.put("/v1/device/tools")
    async def legacy_announce(auth: Authenticated = Depends(authenticated)) -> Response:
        central.clear(auth.device.device_id)
        raise ErrorApi(
            410,
            "anuncio_retirado",
            "Las tools del dispositivo se otorgan por agente: actualizá la app "
            "(PUT /v1/device/agent-tools). Se borró lo que este dispositivo había otorgado.",
        )

    @app.post("/v1/device/tool-calls/{call_id}", status_code=204)
    async def answer(
        call_id: str, body: ResponseRequest, auth: Authenticated = Depends(authenticated)
    ) -> Response:
        if body.status == "ok":
            response = DeviceResponse(ok=True, result=body.result)
        else:
            response = DeviceResponse.failure(body.error or "", body.detail)
        with _call_errors():
            central.resolver(auth.device.device_id, call_id, response)
        return Response(status_code=204)

    @app.post("/v1/device/tool-calls/{call_id}/image", status_code=204)
    async def answer_image(
        call_id: str, request: Request, auth: Authenticated = Depends(authenticated)
    ) -> Response:
        """La respuesta correcta de una captura: el JPEG crudo como cuerpo."""
        device_id = auth.device.device_id
        with _call_errors():
            central.expects_image(device_id, call_id)
        image = await _read_capture(request)
        if not image.startswith(_JPEG_MAGIC):
            raise ErrorApi(422, "imagen_invalida", "El cuerpo no es un JPEG.")
        with _call_errors():
            central.resolver(device_id, call_id, DeviceResponse(ok=True, result={}, image=image))
        return Response(status_code=204)
