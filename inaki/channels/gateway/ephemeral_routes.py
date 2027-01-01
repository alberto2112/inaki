"""Rutas del chat efímero: ``POST /v1/ephemeral/turn`` y ``DELETE /v1/ephemeral/{eph_id}``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response, StreamingResponse

from inaki.channels.gateway.ephemeral_attachments import EPH_ID
from inaki.channels.gateway.auth import Authenticated
from inaki.channels.gateway.ephemerals import (
    EphemeralManager,
    parse_data,
    validate_device_ids,
    validate_eph_id,
    validate_text,
)
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.turn_devices import ChatDevices
from inaki.channels.gateway.uploads import read_ephemeral_input


def register_ephemeral_routes(
    app: FastAPI,
    *,
    authenticated: Callable[[Request], Awaitable[Authenticated]],
    ephemerals: EphemeralManager,
    max_upload_mb: int,
) -> None:
    @app.post("/v1/ephemeral/turn")
    async def ephemeral_turn(
        request: Request, auth: Authenticated = Depends(authenticated)
    ) -> StreamingResponse:
        """Un turno efímero: ``datos`` = ``{agent_id, eph_id, historial, estado, texto, device_ids?}``.

        Multipart (``datos`` + ``files[]`` / ``voz``) o JSON puro. Responde un stream SSE.
        """
        entry = await read_ephemeral_input(request, max_upload_mb)
        assert entry.data is not None  # leer_entrada_efimera lo exige
        data = parse_data(entry.data)
        agent_id = data.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id:
            raise ErrorApi(422, "solicitud_invalida", "agent_id: debe ser una cadena")
        eph_id = validate_eph_id(data.get("eph_id"))
        stream = await ephemerals.start(
            auth.user,
            agent_id,
            eph_id,
            history=data.get("historial"),
            status=data.get("estado"),
            data_size=len(entry.data.encode("utf-8")),
            text=validate_text(data.get("texto")),
            files=entry.files,
            voice=entry.voice,
            devices=ChatDevices(auth.device.device_id, validate_device_ids(data.get("device_ids"))),
        )
        return StreamingResponse(
            stream,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.delete("/v1/ephemeral/{eph_id}", status_code=204)
    async def delete_ephemeral(
        eph_id: str, auth: Authenticated = Depends(authenticated)
    ) -> Response:
        """Borra los adjuntos temporales del chat. Ajena o desconocida: 404 (indistinguibles)."""
        deleted = EPH_ID.match(eph_id) and await ephemerals.file_store.delete(
            ephemerals.workspaces(), eph_id, auth.user.user_id
        )
        if not deleted:
            raise ErrorApi(404, "efimera_no_encontrada", "La conversación efímera no existe.")
        return Response(status_code=204)
