"""Rutas ``/v1/agents/{agent_id}/avatar``: leer (todo usuario con acceso), subir y borrar
(solo operadores) la imagen de un agente.

El canal consume el port del kernel ``IAgentAvatars``; la re-codificación y el guardado
viven en ``inaki/agents``. Un agente que el usuario no puede ver contesta 404 igual que uno
inexistente, y ese 404 gana al 403: un no-operador no sondea agentes.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping

from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response

from inaki.channels.gateway.auth import Authenticated, ensure_operator
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.file_routes import SAFE_HEADERS
from inaki.channels.gateway.ports import ReachableAgent
from inaki.kernel.ports.agent_avatar_port import IAgentAvatars
from inaki.shared.errors import AgentNotFoundError, AvatarTooLargeError, InvalidAvatarImageError

logger = logging.getLogger(__name__)

_AVATAR_HEADERS = {**SAFE_HEADERS, "Cache-Control": "private, no-cache"}


def _not_found() -> ErrorApi:
    return ErrorApi(404, "agente_no_encontrado", "El agente no existe.")


def _too_large(limit: int) -> ErrorApi:
    return ErrorApi(
        413,
        "avatar_demasiado_grande",
        f"La imagen supera el máximo permitido ({limit / (1024 * 1024):g} MB).",
    )


async def _read_bounded(request: Request, limit: int) -> bytes:
    """El cuerpo crudo, cortado con 413 en cuanto pasa de ``limit``: antes con
    ``Content-Length`` y, por si miente o va ``chunked``, también mientras se lee."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise _too_large(limit)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise _too_large(limit)
    return bytes(body)


def register_avatar_routes(
    app: FastAPI,
    *,
    authenticated: Callable[..., Awaitable[Authenticated]],
    agents: Mapping[str, ReachableAgent],
    avatars: IAgentAvatars,
) -> None:
    def _reachable(auth: Authenticated, agent_id: str) -> None:
        if agent_id not in agents or not auth.user.allows(agent_id):
            raise _not_found()

    @app.get("/v1/agents/{agent_id}/avatar")
    async def get_avatar(
        agent_id: str, request: Request, auth: Authenticated = Depends(authenticated)
    ) -> Response:
        _reachable(auth, agent_id)
        try:
            image = await asyncio.to_thread(avatars.get, agent_id)
        except AgentNotFoundError:
            raise _not_found() from None
        if image is None:
            raise ErrorApi(404, "avatar_no_encontrado", "El agente no tiene avatar.")
        data = image.data
        etag = f'"{image.version}"'
        headers = {**_AVATAR_HEADERS, "ETag": etag}
        candidates = [t.strip() for t in request.headers.get("if-none-match", "").split(",")]
        if etag in candidates or "*" in candidates:
            return Response(status_code=304, headers=headers)
        return Response(data, media_type="image/webp", headers=headers)

    @app.put("/v1/agents/{agent_id}/avatar")
    async def put_avatar(
        agent_id: str, request: Request, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, str]:
        _reachable(auth, agent_id)
        ensure_operator(auth.user)
        data = await _read_bounded(request, avatars.max_bytes)
        try:
            version = await asyncio.to_thread(avatars.set, agent_id, data)
        except AgentNotFoundError:
            raise _not_found() from None
        except AvatarTooLargeError:
            raise _too_large(avatars.max_bytes) from None
        except InvalidAvatarImageError:
            raise ErrorApi(
                400, "imagen_invalida", "El cuerpo no es una imagen que se pueda procesar."
            ) from None
        logger.info("Avatar de '%s' actualizado: %d bytes recibidos", agent_id, len(data))
        return {"avatar": version}

    @app.delete("/v1/agents/{agent_id}/avatar", status_code=204)
    async def delete_avatar(
        agent_id: str, auth: Authenticated = Depends(authenticated)
    ) -> Response:
        _reachable(auth, agent_id)
        ensure_operator(auth.user)
        try:
            removed = await asyncio.to_thread(avatars.remove, agent_id)
        except AgentNotFoundError:
            raise _not_found() from None
        logger.info("Avatar de '%s' borrado (existía: %s)", agent_id, removed)
        return Response(status_code=204)
