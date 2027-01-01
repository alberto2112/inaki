"""Rutas de los dispositivos: qué declara y otorga cada uno, sus respuestas a las llamadas, la
lista de los del usuario y cuáles usa cada chat.

``PUT /v1/device/toolset`` es el anuncio: la definición de las tools y a qué agentes se otorgan,
en una sola foto completa. Los dos anteriores (``/v1/device/agent-tools``, con nombres que el
servidor conocía de antemano, y ``/v1/device/tools``, para TODOS los agentes) se retiraron:
contestan ``410`` y borran lo que ese dispositivo había otorgado, para que una app vieja nunca
deje tools abiertas.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from inaki.channels.gateway.auth import CHANNEL, Authenticated, UnauthenticatedError
from inaki.channels.gateway.device_tools import seen_description
from inaki.channels.gateway.devices import (
    AnnouncedDevice,
    CallResolvedError,
    DeviceHub,
    DeviceResponse,
    NotACaptureError,
    UnknownCallError,
    iso,
)
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.service import SessionNotFoundError, SessionService
from inaki.channels.gateway.sessions import Session
from inaki.channels.gateway.store import Device, SqliteDevices
from inaki.channels.gateway.toolsets import (
    MAX_TOOLS,
    AgentGrant,
    ToolDeclaration,
    Toolset,
    encodable,
    parse_tools,
)
from inaki.channels.gateway.turn_devices import MAX_CHOSEN_DEVICES, SqliteChatDevices
from inaki.kernel.domain.identity import ResolvedUser, UserRole
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.kernel.ports.tool_port import compose_routing_text

logger = logging.getLogger(__name__)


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

    tools: list[str] = Field(max_length=MAX_TOOLS)
    shared_with_operators: bool = False


class ToolsetRequest(BaseModel):
    """Cada tool se valida por separado (``toolsets``): una mala no cuesta las demás."""

    model_config = ConfigDict(extra="forbid")

    platform: str = Field(min_length=1, max_length=32, pattern=r"^[a-z0-9_-]+$")
    name: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
        | None
    ) = None
    """Cómo se llama ahora el dispositivo; sin él conserva el nombre que tenía."""
    tools: list[Any] = Field(max_length=MAX_TOOLS)
    agents: dict[str, AgentGrantRequest]


class ChatDevicesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_ids: list[str] = Field(max_length=MAX_CHOSEN_DEVICES)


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
    store: SqliteDevices,
    identity_gate: IIdentityGate,
    service: SessionService,
    chat_devices: SqliteChatDevices,
) -> None:
    warming: set[asyncio.Task[None]] = set()

    async def _owns(user_id: str, device_id: str) -> bool:
        owner = await identity_gate.resolver(CHANNEL, device_id)
        return owner is not None and owner.user_id == user_id

    async def _own(user_id: str) -> dict[str, Device]:
        """Los que siguen vinculados a este usuario, por ``device_id``."""
        return {d.device_id: d for d in await store.list_all() if await _owns(user_id, d.device_id)}

    async def _shared_with(
        user: ResolvedUser, agent_id: str
    ) -> dict[str, tuple[AnnouncedDevice, set[str], ResolvedUser]]:
        """Los que otros operadores comparten con ese agente, si ``user`` también lo es."""
        found: dict[str, tuple[AnnouncedDevice, set[str], ResolvedUser]] = {}
        if user.role is not UserRole.OPERATOR:
            return found
        for device, tools in central.shared_devices(user.user_id, agent_id):
            owner = await identity_gate.resolver(CHANNEL, device.device_id)
            if (
                owner is not None
                and owner.user_id == device.user_id
                and owner.role is UserRole.OPERATOR
            ):
                found[device.device_id] = (device, tools, owner)
        return found

    def _reserved(agent_id: str, tool: str) -> bool:
        tools = agents[agent_id].tools
        return tools is not None and tools.reserves(tool)

    async def _warm(toolset: Toolset) -> None:
        """Los embeddings de lo declarado, ya: si no, los paga el primer turno."""
        for agent_id, grant in toolset.grants.items():
            tools = agents[agent_id].tools
            if tools is None:
                continue
            try:
                await tools.warm(_routing_text(toolset.tools[name]) for name in sorted(grant.tools))
            except Exception as exc:  # noqa: BLE001 — el turno los calcula si acá no se pudo
                logger.warning(
                    "Gateway: no se pudieron preparar las tools de '%s' (%s)",
                    agent_id,
                    type(exc).__name__,
                )

    @app.put("/v1/device/toolset")
    async def announce(
        body: ToolsetRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        declared, ignored = parse_tools(body.tools)
        grants: dict[str, AgentGrant] = {}
        ignored_grants: dict[str, list[dict[str, str]]] = {}
        for agent_id, asked in body.agents.items():
            # El mismo filtro que ``/v1/me``: el agente tiene el canal activo y el usuario lo tiene.
            if agent_id not in agents or not auth.user.allows(agent_id):
                continue
            accepted: set[str] = set()
            for name in sorted(set(asked.tools)):
                if name not in declared:
                    reason = "not_declared"
                elif _reserved(agent_id, name):
                    reason = "reserved_name"
                else:
                    accepted.add(name)
                    continue
                ignored_grants.setdefault(agent_id, []).append(
                    {"name": encodable(name), "reason": reason}
                )
            if accepted:
                grants[agent_id] = AgentGrant(frozenset(accepted), asked.shared_with_operators)
        toolset = Toolset(body.platform, declared, grants)
        kept = await central.announce(
            AnnouncedDevice(
                auth.device.device_id, auth.user.user_id, body.name or auth.device.name, toolset
            )
        )
        if not kept:
            raise UnauthenticatedError("El dispositivo ya no está vinculado a un usuario.")
        task = asyncio.create_task(_warm(toolset), name="gateway-tools-embeddings")
        warming.add(task)
        task.add_done_callback(warming.discard)
        return {
            "tools": sorted(declared),
            "agents": toolset.to_json()["agents"],
            "ignored": {
                "tools": ignored,
                "agents": sorted(
                    encodable(a) for a in body.agents if a not in agents or not auth.user.allows(a)
                ),
                "grants": dict(sorted(ignored_grants.items())),
            },
        }

    @app.put("/v1/device/agent-tools")
    @app.put("/v1/device/tools")
    async def legacy_announce(auth: Authenticated = Depends(authenticated)) -> Response:
        await central.clear(auth.device.device_id)
        raise ErrorApi(
            410,
            "anuncio_retirado",
            "Cada dispositivo declara sus propias herramientas: actualizá la app "
            "(PUT /v1/device/toolset). Se borró lo que este dispositivo había otorgado.",
        )

    @app.get("/v1/devices")
    async def devices(
        agent_id: str | None = Query(default=None, min_length=1, max_length=100),
        auth: Authenticated = Depends(authenticated),
    ) -> dict[str, Any]:
        """Los dispositivos del usuario y, si se pregunta por un agente, qué le otorga cada uno.

        Lo que comparten otros operadores va aparte (``shared_devices``): una app que no conoce
        esa clave no los confunde con los propios.
        """
        if agent_id is not None and (agent_id not in agents or not auth.user.allows(agent_id)):
            raise ErrorApi(404, "agente_no_disponible", "El agente no está disponible.")
        own = await _own(auth.user.user_id)
        connected = set(central.connected(auth.user.user_id))
        output = []
        for device_id, device in own.items():
            announced = central.announced(device_id)
            grant = announced.toolset.grants.get(agent_id) if announced and agent_id else None
            output.append(
                {
                    "id": device_id,
                    "name": device.name,
                    "platform": announced.toolset.platform if announced else None,
                    "connected": device_id in connected,
                    "last_used": iso(device.last_used) if device.last_used else None,
                    "current": device_id == auth.device.device_id,
                    "tools": sorted(grant.tools) if grant else [],
                }
            )
        output.sort(key=lambda listed: not listed["current"])
        shared = await _shared_with(auth.user, agent_id) if agent_id else {}
        return {
            "devices": output,
            "shared_devices": [
                {
                    "id": device.device_id,
                    "name": device.name,
                    "platform": device.toolset.platform,
                    "connected": device.device_id in central.connected(device.user_id),
                    "tools": sorted(tools),
                    "owner": {"id": owner.user_id, "name": owner.name},
                }
                for device, tools, owner in shared.values()
            ],
        }

    @app.delete("/v1/devices/{device_id}", status_code=204)
    async def remove_device(
        device_id: str, auth: Authenticated = Depends(authenticated)
    ) -> Response:
        """Desvincula un dispositivo del usuario (también el que lo pide): su token muere ya."""
        if not await _owns(auth.user.user_id, device_id):
            raise ErrorApi(404, "dispositivo_no_encontrado", "El dispositivo no existe.")
        # Primero el vínculo: si algo falla después, el token ya no autentica. La fila va
        # última: si queda, se purga en cuanto alguien use ese token.
        await identity_gate.unlink(CHANNEL, device_id)
        await central.remove(auth.user.user_id, device_id)
        await store.delete(device_id)
        logger.info("Gateway: se quitó el dispositivo %s.", device_id)
        return Response(status_code=204)

    async def _require_session(auth: Authenticated, session_id: str) -> Session:
        try:
            return await service.get(auth.user.user_id, session_id)
        except SessionNotFoundError:
            raise ErrorApi(404, "sesion_no_encontrada", "La sesión no existe.") from None

    async def _usable(auth: Authenticated, session: Session) -> set[str]:
        """Los que se pueden elegir en ese chat."""
        own = await _own(auth.user.user_id)
        return own.keys() | (await _shared_with(auth.user, session.agent_id)).keys()

    @app.get("/v1/sessions/{session_id}/devices")
    async def session_devices(
        session_id: str, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        """Los elegidos en este chat que siguen siendo del usuario o compartidos con él."""
        session = await _require_session(auth, session_id)
        chosen = (await chat_devices.get(session_id)).chosen
        usable = await _usable(auth, session) if chosen else set()
        return {"device_ids": [d for d in chosen if d in usable]}

    @app.put("/v1/sessions/{session_id}/devices")
    async def choose_devices(
        session_id: str, body: ChatDevicesRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        """Los dispositivos que este chat usa además del que escribe (``[]`` = ninguno)."""
        session = await _require_session(auth, session_id)
        chosen = list(dict.fromkeys(body.device_ids))
        if set(chosen) - await _usable(auth, session):
            raise ErrorApi(
                404, "dispositivo_no_encontrado", "Alguno de los dispositivos no existe."
            )
        await chat_devices.choose(session_id, chosen)
        return {"device_ids": chosen}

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
        """La respuesta correcta de una tool de imagen: el JPEG crudo como cuerpo."""
        device_id = auth.device.device_id
        with _call_errors():
            central.expects_image(device_id, call_id)
        image = await _read_capture(request)
        if not image.startswith(_JPEG_MAGIC):
            raise ErrorApi(422, "imagen_invalida", "El cuerpo no es un JPEG.")
        with _call_errors():
            central.resolver(device_id, call_id, DeviceResponse(ok=True, result={}, image=image))
        return Response(status_code=204)


def _routing_text(declared: ToolDeclaration) -> str:
    return compose_routing_text(seen_description(declared), declared.routing_keywords)
