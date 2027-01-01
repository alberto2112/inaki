"""Rutas ``/v1/sessions*`` y ``/v1/events`` (SSE). Todas con bearer de dispositivo."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from inaki.channels.gateway.auth import CHANNEL, Authenticated
from inaki.channels.gateway.deletion import DeletionService
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import File, SqliteFiles
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.instructions import SessionInstructions
from inaki.channels.gateway.media import MediaService, Result
from inaki.channels.gateway.resends import ResendGuard
from inaki.channels.gateway.rewind import RewindService
from inaki.channels.gateway.messages import message_json, references_of
from inaki.channels.gateway.ports import PaginableHistory, ReachableAgent
from inaki.channels.gateway.service import (
    MAX_TITLE_CHARS,
    InboxNotRenamableError,
    SessionNotFoundError,
    SessionService,
    clean_title,
    session_to_json,
)
from inaki.channels.gateway.sessions import Session
from inaki.channels.gateway.turn_devices import SqliteChatDevices
from inaki.channels.gateway.turns import Receipt, TurnManager
from inaki.channels.gateway.uploads import CLIENT_MESSAGE_ID, read_input
from inaki.channels.gateway.withdraw import WithdrawService
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.conversation_instructions import MAX_INSTRUCTIONS_CHARS
from inaki.shared.message import Message

STATUS_DUPLICATE = "duplicado"
"""El mensaje ya estaba guardado (mismo ``client_message_id``): el reenvío no hizo nada."""
MAX_LIMIT = 100
DEFAULT_LIMIT = 50
"""Tope y default de ``GET /v1/sessions/{id}/messages``: un ``limit`` mayor se acota."""


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=100)


class RenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    titulo: str = Field(max_length=MAX_TITLE_CHARS)

    @field_validator("titulo")
    @classmethod
    def _clean(cls, value: str) -> str:
        return clean_title(value)


class InstructionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instrucciones: str = Field(max_length=MAX_INSTRUCTIONS_CHARS)

    @field_validator("instrucciones")
    @classmethod
    def _trim(cls, value: str) -> str:
        return value.strip()


MAX_WITHDRAWN = 100
"""Tope de mensajes que se retiran de la cola en una petición."""


class WithdrawRequest(BaseModel):
    """El primero es el que se edita; los demás, los que le siguen en la cola."""

    model_config = ConfigDict(extra="forbid")

    client_message_ids: list[str] = Field(min_length=1, max_length=MAX_WITHDRAWN)

    @field_validator("client_message_ids")
    @classmethod
    def _valid_ids(cls, value: list[str]) -> list[str]:
        if not all(CLIENT_MESSAGE_ID.fullmatch(cmid) for cmid in value):
            raise ValueError("cada id lleva de 1 a 64 letras, números, guiones o guiones bajos")
        return value


class UnreadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    no_leida: bool


class ReadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seq: int = Field(ge=0)


def _last_event_id(header: str | None) -> tuple[int | None, bool]:
    """``(id, invalido)``: ausente → ``(None, False)``; no numérico o negativo → resync."""
    if header is None:
        return None, False
    try:
        value = int(header.strip())
    except ValueError:
        return None, True
    return (value, False) if value >= 0 else (None, True)


_Page = list[tuple[int, Message]]


async def _anchored_page(
    history: PaginableHistory,
    scope: tuple[str, str, str],
    around: int | None,
    after: int | None,
    limit: int,
) -> tuple[_Page, bool, bool]:
    """``(página, hay_más_viejas, hay_más_nuevas)`` de un ``around`` o un ``after``.

    La página sale del más nuevo al más viejo. Cada lado pide UNA fila de más: que sobre es lo
    que dice que hay otra página, sin adivinarlo por el conteo (que miente en un ajuste exacto o
    cuando un lado se acaba antes).

    Raises:
        ErrorApi: 404 ``mensaje_no_encontrado`` si ``around`` no es una fila de la sesión.
    """
    if around is not None:
        # Las filas con id <= around, de la más nueva: la primera tiene que ser el ancla.
        older_count = limit // 2
        head = await history.load_page(*scope, around + 1, older_count + 2)
        if not head or head[0][0] != around:
            raise ErrorApi(404, "mensaje_no_encontrado", "El mensaje no existe en la sesión.")
        anchor, older = head[0], head[1 : 1 + older_count]
        has_older = len(head) > 1 + older_count
        # Lo que no ocupan los más viejos (porque se acabaron) lo toman los más nuevos.
        newer_count = limit - 1 - len(older)
        newer = await history.load_page_after(*scope, around, newer_count + 1)
        has_newer = len(newer) > newer_count
        newer = newer[1:] if has_newer else newer
        return [*newer, anchor, *older], has_older, has_newer
    assert after is not None
    newer = await history.load_page_after(*scope, after, limit + 1)
    has_newer = len(newer) > limit
    newer = newer[1:] if has_newer else newer
    # Las más viejas que la página son el ancla y todo lo anterior: se mira si queda algo.
    has_older = bool(newer) and bool(await history.load_page(*scope, newer[-1][0], 1))
    return newer, has_older, has_newer


def register_session_routes(
    app: FastAPI,
    *,
    authenticated: Callable[[Request], Awaitable[Authenticated]],
    identity_gate: IIdentityGate,
    agents: Mapping[str, ReachableAgent],
    service: SessionService,
    instructions: SessionInstructions,
    turns: TurnManager,
    hub: EventHub,
    sse_heartbeat_seconds: float,
    media: MediaService,
    files: SqliteFiles,
    max_upload_mb: int,
    deletion: DeletionService,
    rewind: RewindService,
    withdraw: WithdrawService,
    chat_devices: SqliteChatDevices,
) -> None:
    resends = ResendGuard(agents)

    def _allowed(auth: Authenticated) -> list[str]:
        return [a for a in agents if auth.user.allows(a)]

    def _not_found() -> ErrorApi:
        return ErrorApi(404, "sesion_no_encontrada", "La sesión no existe.")

    @app.get("/v1/sessions")
    async def list_items(auth: Authenticated = Depends(authenticated)) -> dict[str, Any]:
        rows = await service.list_items(auth.user.user_id, _allowed(auth))
        return {
            "sesiones": [
                {**session_to_json(s, n), "trabajando": turns.working(s.agent_id, s.session_id)}
                for s, n in rows
            ]
        }

    @app.post("/v1/sessions", status_code=201)
    async def create(
        body: CreateSessionRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        if body.agent_id not in agents or not auth.user.allows(body.agent_id):
            raise ErrorApi(404, "agente_no_disponible", "El agente no está disponible.")
        session = await service.create(auth.user.user_id, body.agent_id)
        return {"sesion": session_to_json(session)}

    @app.patch("/v1/sessions/{session_id}")
    async def rename(
        session_id: str, body: RenameRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        try:
            session = await service.rename(auth.user.user_id, session_id, body.titulo)
        except SessionNotFoundError:
            raise _not_found() from None
        except InboxNotRenamableError:
            raise ErrorApi(
                409, "bandeja_no_renombrable", "La Bandeja tiene un título fijo."
            ) from None
        return {"sesion": session_to_json(session)}

    @app.get("/v1/sessions/{session_id}/messages")
    async def messages(
        session_id: str,
        before: int | None = Query(default=None, ge=1),
        around: int | None = Query(default=None, ge=1),
        after: int | None = Query(default=None, ge=1),
        limit: int = Query(default=DEFAULT_LIMIT, ge=1),
        auth: Authenticated = Depends(authenticated),
    ) -> dict[str, Any]:
        """Una página del historial de la sesión, del mensaje más nuevo al más viejo.

        Sin ``around``/``after``: ``before`` (ids estrictamente menores) o el final.
        ``around=<id>``: ese mensaje con hasta ``limit // 2`` más viejos y el resto más nuevos.
        ``after=<id>``: los ``limit`` mensajes justo después de ese. Los tres son excluyentes.
        ``siguiente`` es el cursor (``before``) de la página más vieja o ``null``; ``recientes``,
        el ``after`` de la página más nueva o ``null`` (siempre ``null`` sin ``around``/``after``).
        """
        if sum(value is not None for value in (before, around, after)) > 1:
            raise ErrorApi(
                422, "solicitud_invalida", "before, around y after son excluyentes entre sí"
            )
        try:
            session = await service.get(auth.user.user_id, session_id)
        except SessionNotFoundError:
            raise _not_found() from None
        agent = agents.get(session.agent_id)
        if agent is None or not auth.user.allows(session.agent_id):
            raise _not_found()
        capped_limit = min(limit, MAX_LIMIT)
        scope = (session.agent_id, CHANNEL, session.session_id)
        next_cursor: int | None
        newer_cursor: int | None = None
        if around is not None or after is not None:
            page, has_older, has_newer = await _anchored_page(
                agent.history_store, scope, around, after, capped_limit
            )
            next_cursor = page[-1][0] if page and has_older else None
            newer_cursor = page[0][0] if page and has_newer else None
        else:
            page = await agent.history_store.load_page(*scope, before, capped_limit)
            next_cursor = page[-1][0] if len(page) == capped_limit else None
        # Los cursores se calculan sobre la página COMPLETA: filtrar antes los correría.
        # Un ``user`` que no escribió la persona (prompt de una tarea del scheduler,
        # resultado ``[bg-N]``) sigue en el historial como contexto del agente, pero la
        # app no lo muestra: no debe aparecer como si lo hubiera escrito el usuario.
        page = [(i, m) for i, m in page if m.origin is None]
        # Los adjuntos de cada fila salen de la asociación guardada al escribir el mensaje
        # (``ficheros.mensaje_id``). Los ficheros sin asociación conocida (el mensaje no se
        # encontró en ``history.db``, o son anteriores a la columna) se reparten por ruta:
        # el más viejo de cada ruta va al mensaje MÁS VIEJO de la página que la nombra.
        # El contenido crudo no se toca, salvo las rutas del servidor, que salen como
        # ``file:<file_id>`` (el del propio mensaje).
        from_session = await files.list_by_session(auth.user.user_id, session.session_id)
        session_refs = references_of(from_session)
        own: dict[int, list[File]] = {}
        for f in from_session:
            if f.message_id is not None:
                own.setdefault(f.message_id, []).append(f)
        loose = [f for f in from_session if f.message_id is None]
        for i, m in sorted(page, key=lambda par: par[0]):
            if i in own:
                continue
            views: set[str] = set()
            for f in list(loose):
                if f.path in (m.content or "") and f.path not in views:
                    views.add(f.path)
                    own.setdefault(i, []).append(f)
                    loose.remove(f)
        return {
            "mensajes": [
                message_json(
                    i,
                    m,
                    [f.a_json() for f in own.get(i, [])],
                    {**session_refs, **references_of(own.get(i, []))},
                )
                for i, m in page
            ],
            # Cursor de la página siguiente: el id más viejo de esta. ``None`` = no hay más.
            "siguiente": next_cursor,
            # Cursor (``after``) de la página más nueva: ``None`` = llega al último mensaje.
            "recientes": newer_cursor,
        }

    async def _turn_session(auth: Authenticated, session_id: str) -> Session:
        """La sesión del usuario cuyo agente sigue alcanzable y permitido; si no, 404."""
        try:
            session = await service.get(auth.user.user_id, session_id)
        except SessionNotFoundError:
            raise _not_found() from None
        if session.agent_id not in agents or not auth.user.allows(session.agent_id):
            raise ErrorApi(404, "agente_no_disponible", "El agente no está disponible.")
        return session

    @app.post("/v1/sessions/{session_id}/messages", status_code=202)
    async def send(
        session_id: str, request: Request, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        """Un mensaje: JSON ``{texto}`` o ``multipart/form-data`` (``texto``, ``files[]``, ``voz``).

        ``rebobinar_desde`` (opcional, JSON o campo multipart): id de un mensaje del usuario;
        borra ese mensaje y todo lo posterior de la conversación y lanza el turno nuevo.

        ``client_message_id`` (opcional, ídem): el id que la app le puso al mensaje. Vuelve en
        la respuesta con ``mensaje_id`` (su fila); un reenvío responde ``duplicado`` sin
        guardar, borrar ni correr nada.
        """
        session = await _turn_session(auth, session_id)
        entry = await read_input(request, max_upload_mb)
        async with resends.claim(session, entry.client_message_id) as existing:
            if existing is not None:
                result = Result(Receipt(STATUS_DUPLICATE, existing))
            else:
                if entry.rewind_from is not None:
                    # Con el cuerpo ya leído y validado: un rechazo no borra nada.
                    await rewind.rewind(session, entry.rewind_from)
                # Antes del turno: qué tools de dispositivo ve depende de quién escribió.
                await chat_devices.wrote(session.session_id, auth.device.device_id)
                result = await media.receive(auth.user, session, entry)
        output = result.a_json()
        if existing is not None:
            # Al que reenvía le falta saber si su mensaje sigue en la cola.
            history = agents[session.agent_id].history_store
            page = await history.load_page(session.agent_id, CHANNEL, session_id, existing + 1, 1)
            if page and page[0][0] == existing and page[0][1].delivery is not None:
                output["entrega"] = page[0][1].delivery.value
        if entry.client_message_id is not None:
            output["mensaje_id"] = result.receipt.row_id
            output["client_message_id"] = entry.client_message_id
        return output

    @app.post("/v1/sessions/{session_id}/messages/withdraw")
    async def withdraw_messages(
        session_id: str, body: WithdrawRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        """Saca de la cola mensajes que el agente todavía no leyó, para editarlos en la app.

        ``200 {retirados}`` con los pedidos que ya no están en la sesión (uno que no existía
        cuenta: reintentar es seguro); ``409 mensaje_entregado``, sin retirar nada, si el agente
        ya leyó el primero.
        """
        session = await _turn_session(auth, session_id)
        ids = list(dict.fromkeys(body.client_message_ids))
        # Un envío del mismo mensaje que sigue en marcha termina de guardarse antes.
        async with resends.claim(session, ids[0]):
            return {"retirados": await withdraw.withdraw(session, ids)}

    @app.delete("/v1/sessions/{session_id}")
    async def delete(
        session_id: str,
        consolidate: Literal["si", "no"] | None = Query(default=None, alias="consolidar"),
        auth: Authenticated = Depends(authenticated),
    ) -> dict[str, Any]:
        """Borra la sesión y todo lo suyo; responde ``200 {session_id, consolidado}``.

        Sin ``consolidar`` y con datos sin consolidar: ``409 sin_consolidar`` (+ ``pendientes``).
        ``consolidar=si`` aprende antes de borrar; ``no`` borra sin aprender. Un turno vivo se
        cancela y se espera (``409 turno_en_curso`` si no termina). La sesión es del usuario o
        es 404.
        """
        session = await _turn_session(auth, session_id)
        consolidated = await deletion.delete(
            session, None if consolidate is None else consolidate == "si"
        )
        return {"session_id": session_id, "consolidado": consolidated}

    @app.post("/v1/sessions/{session_id}/cancel")
    async def cancel(
        session_id: str, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        session = await _turn_session(auth, session_id)
        return {"cancelado": await turns.cancel(session)}

    @app.post("/v1/sessions/{session_id}/read")
    async def read_mark(
        session_id: str, body: ReadRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        try:
            unread_items = await service.mark_read(auth.user.user_id, session_id, body.seq)
        except SessionNotFoundError:
            raise _not_found() from None
        return {"session_id": session_id, "no_leidos": unread_items}

    @app.put("/v1/sessions/{session_id}/unread")
    async def no_leida(
        session_id: str, body: UnreadRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        try:
            unread_items = await service.set_unread(auth.user.user_id, session_id, body.no_leida)
        except SessionNotFoundError:
            raise _not_found() from None
        return {"session_id": session_id, "no_leidos": unread_items}

    @app.get("/v1/sessions/{session_id}/instructions")
    async def view_instructions(
        session_id: str, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        text = await instructions.load(await _turn_session(auth, session_id))
        return {"session_id": session_id, "instrucciones": text}

    @app.put("/v1/sessions/{session_id}/instructions")
    async def set_instructions(
        session_id: str, body: InstructionsRequest, auth: Authenticated = Depends(authenticated)
    ) -> dict[str, Any]:
        """Fija las instrucciones de la sesión (``""`` las borra); valen desde el turno
        siguiente."""
        session = await _turn_session(auth, session_id)
        try:
            text = await instructions.save(session, body.instrucciones)
        except SessionNotFoundError:
            raise _not_found() from None
        return {"session_id": session_id, "instrucciones": text}

    @app.get("/v1/events")
    async def events(request: Request, auth: Authenticated = Depends(authenticated)) -> Any:
        device_id = auth.device.device_id

        async def current() -> bool:
            # ``unlink``/``revoke`` desde el CLI cortan el flujo en el siguiente latido.
            return await identity_gate.resolver(CHANNEL, device_id) is not None

        last_id, invalid = _last_event_id(request.headers.get("Last-Event-ID"))
        stream = hub.open_stream(
            auth.user.user_id,
            last_id,
            current,
            sse_heartbeat_seconds,
            resync=invalid,
            device_id=device_id,
        )
        return StreamingResponse(
            stream,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
