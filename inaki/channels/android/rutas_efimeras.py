"""Rutas del chat efímero: ``POST /v1/ephemeral/turn`` y ``DELETE /v1/ephemeral/{eph_id}``."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response, StreamingResponse

from inaki.channels.android.adjuntos_efimeros import EPH_ID
from inaki.channels.android.auth import Autenticado
from inaki.channels.android.efimeros import (
    GestorEfimeros,
    parsear_datos,
    validar_eph_id,
    validar_texto,
)
from inaki.channels.android.errores import ErrorApi
from inaki.channels.android.subidas import leer_entrada_efimera


def registrar_rutas_efimeras(
    app: FastAPI,
    *,
    autenticado: Callable[[Request], Awaitable[Autenticado]],
    efimeros: GestorEfimeros,
    max_upload_mb: int,
) -> None:
    @app.post("/v1/ephemeral/turn")
    async def turno_efimero(
        request: Request, auth: Autenticado = Depends(autenticado)
    ) -> StreamingResponse:
        """Un turno efímero: ``datos`` = ``{agent_id, eph_id, historial, estado, texto}``.

        Multipart (``datos`` + ``files[]`` / ``voz``) o JSON puro. Responde un stream SSE.
        """
        entrada = await leer_entrada_efimera(request, max_upload_mb)
        assert entrada.datos is not None  # leer_entrada_efimera lo exige
        datos = parsear_datos(entrada.datos)
        agent_id = datos.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id:
            raise ErrorApi(422, "solicitud_invalida", "agent_id: debe ser una cadena")
        eph_id = validar_eph_id(datos.get("eph_id"))
        flujo = await efimeros.iniciar(
            auth.usuario,
            agent_id,
            eph_id,
            historial=datos.get("historial"),
            estado=datos.get("estado"),
            tamano_datos=len(entrada.datos.encode("utf-8")),
            texto=validar_texto(datos.get("texto")),
            ficheros=entrada.ficheros,
            voz=entrada.voz,
        )
        return StreamingResponse(
            flujo,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.delete("/v1/ephemeral/{eph_id}", status_code=204)
    async def borrar_efimera(eph_id: str, auth: Autenticado = Depends(autenticado)) -> Response:
        """Borra los adjuntos temporales del chat. Ajena o desconocida: 404 (indistinguibles)."""
        borrada = EPH_ID.match(eph_id) and await efimeros.almacen.borrar(
            efimeros.workspaces(), eph_id, auth.usuario.usuario_id
        )
        if not borrada:
            raise ErrorApi(404, "efimera_no_encontrada", "La conversación efímera no existe.")
        return Response(status_code=204)
