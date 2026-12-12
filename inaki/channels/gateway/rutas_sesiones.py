"""Rutas ``/v1/sessions*`` y ``/v1/events`` (SSE). Todas con bearer de dispositivo."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from inaki.channels.gateway.auth import CANAL, Autenticado
from inaki.channels.gateway.borrado import ServicioBorrado
from inaki.channels.gateway.errores import ErrorApi
from inaki.channels.gateway.ficheros import Fichero, SqliteFicheros
from inaki.channels.gateway.hub import HubEventos
from inaki.channels.gateway.media import ServicioMedia
from inaki.channels.gateway.mensajes import mensaje_json, referencias_de
from inaki.channels.gateway.ports import AgenteAlcanzable
from inaki.channels.gateway.servicio import (
    BandejaNoRenombrableError,
    ServicioSesiones,
    SesionNoEncontradaError,
    sesion_a_json,
)
from inaki.channels.gateway.sesiones import Sesion
from inaki.channels.gateway.subidas import leer_entrada
from inaki.channels.gateway.turnos import GestorTurnos
from inaki.kernel.ports.identity_port import IIdentityGate

LIMITE_MAXIMO = 100
LIMITE_POR_DEFECTO = 50
"""Tope y default de ``GET /v1/sessions/{id}/messages``: un ``limit`` mayor se acota."""


class CrearSesionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=100)


class RenombrarRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    titulo: str = Field(max_length=200)

    @field_validator("titulo")
    @classmethod
    def _no_vacio(cls, valor: str) -> str:
        valor = valor.strip()
        if not valor:
            raise ValueError("el título no puede estar vacío")
        return valor


MAX_INSTRUCCIONES = 4000
"""Tope de caracteres de las instrucciones de una sesión (van en cada system prompt)."""


class InstruccionesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instrucciones: str = Field(max_length=MAX_INSTRUCCIONES)

    @field_validator("instrucciones")
    @classmethod
    def _recortar(cls, valor: str) -> str:
        return valor.strip()


class NoLeidaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    no_leida: bool


class LeidoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=0)


def _last_event_id(cabecera: str | None) -> tuple[int | None, bool]:
    """``(id, invalido)``: ausente → ``(None, False)``; no numérico o negativo → resync."""
    if cabecera is None:
        return None, False
    try:
        valor = int(cabecera.strip())
    except ValueError:
        return None, True
    return (valor, False) if valor >= 0 else (None, True)


def registrar_rutas_sesiones(
    app: FastAPI,
    *,
    autenticado: Callable[[Request], Awaitable[Autenticado]],
    identity_gate: IIdentityGate,
    agentes: Mapping[str, AgenteAlcanzable],
    servicio: ServicioSesiones,
    turnos: GestorTurnos,
    hub: HubEventos,
    sse_heartbeat_seconds: float,
    media: ServicioMedia,
    ficheros: SqliteFicheros,
    max_upload_mb: int,
    borrado: ServicioBorrado,
) -> None:
    def _permitidos(auth: Autenticado) -> list[str]:
        return [a for a in agentes if auth.usuario.permite(a)]

    def _no_encontrada() -> ErrorApi:
        return ErrorApi(404, "sesion_no_encontrada", "La sesión no existe.")

    @app.get("/v1/sessions")
    async def listar(auth: Autenticado = Depends(autenticado)) -> dict[str, Any]:
        filas = await servicio.listar(auth.usuario.usuario_id, _permitidos(auth))
        return {
            "sesiones": [
                {**sesion_a_json(s, n), "trabajando": turnos.trabajando(s.agent_id, s.session_id)}
                for s, n in filas
            ]
        }

    @app.post("/v1/sessions", status_code=201)
    async def crear(
        cuerpo: CrearSesionRequest, auth: Autenticado = Depends(autenticado)
    ) -> dict[str, Any]:
        if cuerpo.agent_id not in agentes or not auth.usuario.permite(cuerpo.agent_id):
            raise ErrorApi(404, "agente_no_disponible", "El agente no está disponible.")
        sesion = await servicio.crear(auth.usuario.usuario_id, cuerpo.agent_id)
        return {"sesion": sesion_a_json(sesion)}

    @app.patch("/v1/sessions/{session_id}")
    async def renombrar(
        session_id: str, cuerpo: RenombrarRequest, auth: Autenticado = Depends(autenticado)
    ) -> dict[str, Any]:
        try:
            sesion = await servicio.renombrar(auth.usuario.usuario_id, session_id, cuerpo.titulo)
        except SesionNoEncontradaError:
            raise _no_encontrada() from None
        except BandejaNoRenombrableError:
            raise ErrorApi(
                409, "bandeja_no_renombrable", "La Bandeja tiene un título fijo."
            ) from None
        return {"sesion": sesion_a_json(sesion)}

    @app.get("/v1/sessions/{session_id}/messages")
    async def mensajes(
        session_id: str,
        before: int | None = Query(default=None, ge=1),
        limit: int = Query(default=LIMITE_POR_DEFECTO, ge=1),
        auth: Autenticado = Depends(autenticado),
    ) -> dict[str, Any]:
        try:
            sesion = await servicio.obtener(auth.usuario.usuario_id, session_id)
        except SesionNoEncontradaError:
            raise _no_encontrada() from None
        agente = agentes.get(sesion.agent_id)
        if agente is None or not auth.usuario.permite(sesion.agent_id):
            raise _no_encontrada()
        tope = min(limit, LIMITE_MAXIMO)
        pagina = await agente.history_store.load_page(
            sesion.agent_id, CANAL, sesion.session_id, before, tope
        )
        # Los adjuntos de cada fila salen de la asociación guardada al escribir el mensaje
        # (``ficheros.mensaje_id``). Los ficheros sin asociación conocida (el mensaje no se
        # encontró en ``history.db``, o son anteriores a la columna) se reparten por ruta:
        # el más viejo de cada ruta va al mensaje MÁS VIEJO de la página que la nombra.
        # El contenido crudo no se toca, salvo las rutas del servidor, que salen como
        # ``file:<file_id>`` (el del propio mensaje).
        de_sesion = await ficheros.listar_por_sesion(auth.usuario.usuario_id, sesion.session_id)
        sesion_refs = referencias_de(de_sesion)
        propios: dict[int, list[Fichero]] = {}
        for f in de_sesion:
            if f.mensaje_id is not None:
                propios.setdefault(f.mensaje_id, []).append(f)
        sueltos = [f for f in de_sesion if f.mensaje_id is None]
        for i, m in sorted(pagina, key=lambda par: par[0]):
            if i in propios:
                continue
            vistas: set[str] = set()
            for f in list(sueltos):
                if f.ruta in (m.content or "") and f.ruta not in vistas:
                    vistas.add(f.ruta)
                    propios.setdefault(i, []).append(f)
                    sueltos.remove(f)
        return {
            "mensajes": [
                mensaje_json(
                    i,
                    m,
                    [f.a_json() for f in propios.get(i, [])],
                    {**sesion_refs, **referencias_de(propios.get(i, []))},
                )
                for i, m in pagina
            ],
            # Cursor de la página siguiente: el id más viejo de esta. ``None`` = no hay más.
            "siguiente": pagina[-1][0] if len(pagina) == tope else None,
        }

    async def _sesion_del_turno(auth: Autenticado, session_id: str) -> Sesion:
        """La sesión del usuario cuyo agente sigue alcanzable y permitido; si no, 404."""
        try:
            sesion = await servicio.obtener(auth.usuario.usuario_id, session_id)
        except SesionNoEncontradaError:
            raise _no_encontrada() from None
        if sesion.agent_id not in agentes or not auth.usuario.permite(sesion.agent_id):
            raise ErrorApi(404, "agente_no_disponible", "El agente no está disponible.")
        return sesion

    @app.post("/v1/sessions/{session_id}/messages", status_code=202)
    async def enviar(
        session_id: str, request: Request, auth: Autenticado = Depends(autenticado)
    ) -> dict[str, Any]:
        """Un mensaje: JSON ``{texto}`` o ``multipart/form-data`` (``texto``, ``files[]``, ``voz``)."""
        sesion = await _sesion_del_turno(auth, session_id)
        entrada = await leer_entrada(request, max_upload_mb)
        return (await media.recibir(auth.usuario, sesion, entrada)).a_json()

    @app.delete("/v1/sessions/{session_id}")
    async def borrar(
        session_id: str,
        consolidar: Literal["si", "no"] | None = Query(default=None),
        auth: Autenticado = Depends(autenticado),
    ) -> dict[str, Any]:
        """Borra la sesión y todo lo suyo; responde ``200 {session_id, consolidado}``.

        Sin ``consolidar`` y con datos sin consolidar: ``409 sin_consolidar`` (+ ``pendientes``).
        ``consolidar=si`` aprende antes de borrar; ``no`` borra sin aprender. Un turno vivo se
        cancela y se espera (``409 turno_en_curso`` si no termina). La sesión es del usuario o
        es 404.
        """
        sesion = await _sesion_del_turno(auth, session_id)
        consolidado = await borrado.borrar(
            sesion, None if consolidar is None else consolidar == "si"
        )
        return {"session_id": session_id, "consolidado": consolidado}

    @app.post("/v1/sessions/{session_id}/cancel")
    async def cancelar(session_id: str, auth: Autenticado = Depends(autenticado)) -> dict[str, Any]:
        sesion = await _sesion_del_turno(auth, session_id)
        return {"cancelado": await turnos.cancelar(sesion)}

    @app.post("/v1/sessions/{session_id}/read")
    async def leido(
        session_id: str, cuerpo: LeidoRequest, auth: Autenticado = Depends(autenticado)
    ) -> dict[str, Any]:
        try:
            no_leidos = await servicio.marcar_leido(auth.usuario.usuario_id, session_id, cuerpo.seq)
        except SesionNoEncontradaError:
            raise _no_encontrada() from None
        return {"session_id": session_id, "no_leidos": no_leidos}

    @app.put("/v1/sessions/{session_id}/unread")
    async def no_leida(
        session_id: str, cuerpo: NoLeidaRequest, auth: Autenticado = Depends(autenticado)
    ) -> dict[str, Any]:
        try:
            no_leidos = await servicio.fijar_no_leida(
                auth.usuario.usuario_id, session_id, cuerpo.no_leida
            )
        except SesionNoEncontradaError:
            raise _no_encontrada() from None
        return {"session_id": session_id, "no_leidos": no_leidos}

    @app.get("/v1/sessions/{session_id}/instructions")
    async def ver_instrucciones(
        session_id: str, auth: Autenticado = Depends(autenticado)
    ) -> dict[str, Any]:
        try:
            texto = await servicio.obtener_instrucciones(auth.usuario.usuario_id, session_id)
        except SesionNoEncontradaError:
            raise _no_encontrada() from None
        return {"session_id": session_id, "instrucciones": texto}

    @app.put("/v1/sessions/{session_id}/instructions")
    async def fijar_instrucciones(
        session_id: str, cuerpo: InstruccionesRequest, auth: Autenticado = Depends(autenticado)
    ) -> dict[str, Any]:
        """Fija las instrucciones de la sesión (``""`` las borra); valen desde el turno
        siguiente."""
        try:
            texto = await servicio.fijar_instrucciones(
                auth.usuario.usuario_id, session_id, cuerpo.instrucciones
            )
        except SesionNoEncontradaError:
            raise _no_encontrada() from None
        return {"session_id": session_id, "instrucciones": texto}

    @app.get("/v1/events")
    async def eventos(request: Request, auth: Autenticado = Depends(autenticado)) -> Any:
        device_id = auth.dispositivo.device_id

        async def vigente() -> bool:
            # ``unlink``/``revoke`` desde el CLI cortan el flujo en el siguiente latido.
            return await identity_gate.resolver(CANAL, device_id) is not None

        ultimo_id, invalido = _last_event_id(request.headers.get("Last-Event-ID"))
        flujo = hub.abrir_flujo(
            auth.usuario.usuario_id,
            ultimo_id,
            vigente,
            sse_heartbeat_seconds,
            resync=invalido,
            device_id=device_id,
        )
        return StreamingResponse(
            flujo,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
