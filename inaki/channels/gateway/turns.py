"""El turno persistente del canal gateway: correrlo en segundo plano y contarlo por SSE.

``POST /v1/sessions/{id}/messages`` responde ``202`` al instante: el turno corre en una
tarea que POSEE el canal (no la petición, que la app puede cortar) y todo lo que ocurre
sale por el hub como eventos. El routing "scope ocupado → persistir y avisar / libre →
ejecutar" es el compartido del kernel (``dispatch_inbound_turn``), igual que en Telegram.

Orden de los eventos de un turno que corre::

    message.created (usuario) · session.updated · turn.started
    · [turn.thinking · tool.* · turn.intermediate]*
    · message.created (asistente) · session.updated · turn.finished
                                                        (o ``turn.failed`` en vez del cierre)

Con el scope ocupado: ``message.created`` (usuario), ``session.updated`` e ``inflight.ack``.
Cada ``session.updated`` lleva la fecha y los no leídos tras ese mensaje (lista de la app).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.files import SqliteFiles
from inaki.channels.gateway.messages import (
    find_recent_id,
    message_json,
    rewrite_paths,
    references_of,
    session_references,
)
from inaki.channels.gateway.ports import ReachableAgent, PhotoProcessor
from inaki.channels.gateway.service import announce_session, session_to_json
from inaki.channels.gateway.sessions import PERSISTENT_TYPE, Session, SqliteSessions
from inaki.channels.gateway.titles import generate_title
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.kernel.ports.channel_port import IIntermediateSink
from inaki.kernel.turn_dispatch import dispatch_inbound_turn
from inaki.shared.attachment import IncomingAttachment, format_analysis_delta, format_attachment
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.identity import USER_CHANNEL, IdentityScope
from inaki.shared.message import Message, Role

logger = logging.getLogger(__name__)

ERROR_SESSION_NOT_FOUND = "sesion_no_encontrada"
ERROR_SESSION_BEING_DELETED = "sesion_borrandose"
"""Los dos rechazos de un lanzamiento sobre una sesión que se va: el llamador que ya guardó
ficheros para ese mensaje los descarta."""

STATUS_STARTED = "iniciado"
STATUS_QUEUED = "encolado"
STATUS_DEPOSITED = "depositado"
STATUS_COMMAND = "comando"
"""El mensaje quedó en el historial SIN turno (un fichero sin instrucción, una voz que no se
transcribió): la app lo ve en la sesión y el próximo turno lo lee en su contexto."""

Attachments = Sequence[Mapping[str, Any]]
PrepareMedia = Callable[[bool], Awaitable[bool]]
"""Trabajo previo al turno de un mensaje con media, ya con el slot del scope resuelto.

Recibe ``slot_taken`` y devuelve ``True`` si hay que correr el turno (derivado del historial).
Persiste el mensaje y lo anuncia; con el slot ocupado por otro turno solo lo deja para que
ese turno lo drene."""


def classify_error(exc: BaseException) -> str:
    """Clase estable de un fallo de turno: es lo único que sale al cliente (nunca ``str(exc)``)."""
    if isinstance(exc, asyncio.CancelledError):
        return "cancelado"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ToolLoopMaxIterationsError):
        return "max_iterations"
    return "exception"


class _MediaFailure(Exception):
    """El trabajo previo de un mensaje con media falló: ``clase`` es lo que se cuenta."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


class SinkSse(IIntermediateSink):
    """Lo que el turno cuenta mientras corre, como eventos transitorios de la sesión.

    El kernel AVISA y el canal decide qué mostrar (``kernel-limpio``): el gateway muestra los
    intermedios, el razonamiento y las tools. Un fallo al publicar nunca rompe el turno.
    """

    def __init__(
        self,
        hub: EventHub,
        user_id: str,
        session_id: str,
        references: Callable[[], Awaitable[Mapping[str, str]]] | None = None,
    ) -> None:
        self._hub = hub
        self._user_id = user_id
        self._session_id = session_id
        self._references = references

    async def _publish(self, kind: str, extra: dict[str, object] | None = None) -> None:
        try:
            await self._hub.publish(
                self._user_id, kind, {"session_id": self._session_id, **(extra or {})}
            )
        except Exception:  # noqa: BLE001 — un aviso perdido no vale un turno roto
            logger.warning(
                "Gateway: no se pudo publicar %s de la sesión %s", kind, self._session_id
            )

    async def emit(self, text: str) -> None:
        if self._references is not None:
            try:
                text = rewrite_paths(text, await self._references())
            except Exception:  # noqa: BLE001 — sin la tabla no se anuncia una ruta del servidor
                logger.warning(
                    "Gateway: no se pudo reescribir un intermedio de la sesión %s", self._session_id
                )
                return
        await self._publish("turn.intermediate", {"text": text})

    async def thinking(self) -> None:
        await self._publish("turn.thinking")

    async def tool_started(self, name: str) -> None:
        await self._publish("tool.started", {"name": name})

    async def tool_finished(self, name: str, ok: bool) -> None:
        await self._publish("tool.finished", {"name": name, "ok": ok})


class TurnManager:
    """Dueño de los turnos persistentes en curso: los corre, los cuenta, los cancela y los drena."""

    def __init__(
        self,
        *,
        sessions: SqliteSessions,
        hub: EventHub,
        agents: Mapping[str, ReachableAgent],
        files: SqliteFiles,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """``ficheros`` es la misma tabla que sirve las descargas: con ella se reescriben las
        rutas del servidor hacia la app y se asocia cada fichero a su mensaje."""
        self._sessions = sessions
        self._hub = hub
        self._agents = agents
        self._files = files
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._tasks: set[asyncio.Task[None]] = set()
        # (agente, sesión) -> sus tareas de TURNO (no las del título): el borrado espera a estas.
        self._by_session: dict[tuple[str, str], set[asyncio.Task[None]]] = {}
        # clave -> ficha del turno que la marcó: solo esa tarea puede desmarcarla.
        self._working: dict[tuple[str, str], object] = {}
        # clave -> cuántos borrados la tienen marcada: mientras exista, nadie lanza trabajo.
        self._being_deleted: dict[tuple[str, str], int] = {}
        self._closed = False

    # --- ficheros hacia la app ----------------------------------------------------

    async def _references(
        self, user_id: str, session_id: str, attachments: Attachments | None = None
    ) -> dict[str, str]:
        """``ruta → file:<id>`` de la sesión; los ``adjuntos`` del mensaje mandan sobre los
        demás (dos subidas de los mismos bytes comparten ruta y cada mensaje usa la suya)."""
        references = await session_references(self._files, user_id, session_id)
        for attachment in attachments or ():
            own = await self._files.get(str(attachment.get("file_id")))
            if own is not None:
                references.update(references_of([own]))
        return references

    async def _anchor(
        self,
        agent: ReachableAgent,
        user: ResolvedUser,
        sid: str,
        text: str,
        attachments: Attachments,
    ) -> None:
        """Asocia los ficheros del mensaje a su fila de ``history.db`` cuando el kernel ya la
        escribió (un turno de texto no conoce su id al anunciarlo). Nunca rompe el turno: sin
        asociación el historial cae en la ruta (ver ``session_routes``)."""
        if not attachments:
            return
        try:
            taken = await self._files.associated_messages(user.user_id, sid)
            row_id = await find_recent_id(
                agent.history_store,
                agent.agent_config.id,
                sid,
                Role.USER,
                text,
                limit=200,
                exclude=taken,
            )
            if row_id is not None:
                await self._files.associate([str(a["file_id"]) for a in attachments], row_id)
        except Exception:  # noqa: BLE001 — la asociación es una mejora del historial, no del turno
            logger.warning("Gateway: no se pudo asociar los ficheros de la sesión %s", sid)

    # --- consultas ----------------------------------------------------------------

    def working(self, agent_id: str, session_id: str) -> bool:
        """``True`` si esta sesión tiene un turno corriendo ahora (los de este canal)."""
        return (agent_id, session_id) in self._working

    def being_deleted(self, agent_id: str, session_id: str) -> bool:
        """``True`` si un borrado de esta sesión está en marcha (no admite trabajo nuevo)."""
        return (agent_id, session_id) in self._being_deleted

    def mark_being_deleted(self, session: Session) -> None:
        """Marca la sesión como "borrándose": síncrono, antes de cancelar nada."""
        key = (session.agent_id, session.session_id)
        self._being_deleted[key] = self._being_deleted.get(key, 0) + 1

    def release_being_deleted(self, session: Session) -> None:
        """Suelta UNA marca (borrados concurrentes de la misma sesión se cuentan)."""
        key = (session.agent_id, session.session_id)
        remaining = self._being_deleted.get(key, 0) - 1
        if remaining > 0:
            self._being_deleted[key] = remaining
        else:
            self._being_deleted.pop(key, None)

    def has_turns(self, session: Session) -> bool:
        """``True`` si hay tareas de turno vivas de esta sesión."""
        return bool(self._by_session.get((session.agent_id, session.session_id)))

    def _check_admission(self, session: Session) -> None:
        """Rechaza trabajo nuevo: servidor cerrándose o sesión en pleno borrado."""
        if self._closed:
            raise ErrorApi(
                503, "servidor_reiniciando", "El servidor se está reiniciando: reintentá en breve."
            )
        if self.being_deleted(session.agent_id, session.session_id):
            raise ErrorApi(409, "sesion_borrandose", "La sesión se está borrando.")

    async def _admit(self, session: Session) -> None:
        """La sesión sigue existiendo y no se está borrando; si no, 409 / 404 y nada se escribe.

        El llamador vuelve a comprobar la marca SIN ``await`` entre medias y registrar su
        tarea (``_check_admission``): el borrado nunca se cuela entre la comprobación y el
        arranque. El ``get`` cubre el caso de un borrado ya terminado (``Session`` rancia
        leída antes de un cuerpo multipart lento).
        """
        self._check_admission(session)
        if await self._sessions.get(session.user_id, session.session_id) is None:
            raise ErrorApi(404, ERROR_SESSION_NOT_FOUND, "La sesión no existe.")

    # --- entrada ------------------------------------------------------------------

    async def start(
        self,
        user: ResolvedUser,
        session: Session,
        text: str,
        attachments: Attachments | None = None,
    ) -> str:
        """Lanza el turno y devuelve ``iniciado`` o ``encolado`` apenas se sabe cuál.

        El turno sigue en una tarea del canal aunque la petición se corte. ``adjuntos`` son
        los ficheros que ya van referenciados dentro de ``texto`` (solo para anunciarlos).
        """
        return await self._launch(
            session,
            lambda estado: self._run(user, session, text, estado, attachments),
        )

    async def start_photo(
        self,
        user: ResolvedUser,
        session: Session,
        *,
        att: IncomingAttachment,
        caption: str,
        image: bytes,
        process: PhotoProcessor,
        attachments: Attachments | None = None,
    ) -> str:
        """Una foto con análisis: el slot se toma ANTES del trabajo pesado (como Telegram).

        El bloque ``@photo`` se persiste primero (da el ``history_id`` que el análisis
        necesita); con el slot propio el análisis ENRIQUECE esa misma fila y corre un turno
        derivado del historial; con el scope ocupado va como fila nueva que referencia la
        foto (``format_analysis_delta``) —el turno vivo la drena— y se avisa ``inflight.ack``.
        ``dispatch_inbound_turn`` no sirve acá: decide el camino al final, con el trabajo hecho.
        """
        agent = self._agents[session.agent_id]
        uid, sid = user.user_id, session.session_id

        async def prepare(slot: bool) -> bool:
            content = format_attachment(att, caption=caption)
            history_id = await agent.history.record_photo_message(
                content, channel=CHANNEL, chat_id=sid
            )
            await self._user_message(uid, sid, content, history_id or None, attachments)
            if slot:
                await self._hub.publish(uid, "turn.started", {"session_id": sid})
            try:
                result = await process.execute(
                    image_bytes=image,
                    history_id=history_id,
                    agent_id=session.agent_id,
                    channel=CHANNEL,
                    chat_id=sid,
                    chat_type="private",
                    analysis_only=bool(caption),
                )
            except Exception as exc:  # noqa: BLE001 — el análisis fallido no tumba el canal
                logger.error(
                    "Gateway: el análisis de la foto de la sesión %s falló (%s)",
                    sid,
                    type(exc).__name__,
                    exc_info=exc,
                )
                if slot:
                    raise _MediaFailure(classify_error(exc)) from None
                return False
            if result.should_skip_run_agent:
                return False  # visión apagada: el bloque ya quedó; no hay turno
            if not slot:
                if result.text_context:
                    await agent.history.record_user_message(
                        format_analysis_delta(att, result.text_context),
                        channel=CHANNEL,
                        chat_id=sid,
                    )
                await self._hub.publish(uid, "inflight.ack", {"session_id": sid})
                return False
            await agent.history.update_message_content(
                history_id,
                format_attachment(att, analysis=result.text_context, caption=caption),
            )
            return True

        return await self._launch(
            session, lambda estado: self._run_media(user, session, prepare, estado)
        )

    async def start_album(
        self,
        user: ResolvedUser,
        session: Session,
        block: str,
        attachments: Attachments | None = None,
    ) -> str:
        """Un álbum (varios adjuntos de un POST): un bloque ``@album`` y un turno derivado.

        Como Telegram, no se analiza. Con el scope ocupado solo se persiste: el turno vivo
        lo drena entre iteraciones.
        """
        agent = self._agents[session.agent_id]
        uid, sid = user.user_id, session.session_id

        async def prepare(slot: bool) -> bool:
            await agent.history.record_user_message(block, channel=CHANNEL, chat_id=sid)
            row_id = await find_recent_id(
                agent.history_store, session.agent_id, sid, Role.USER, block
            )
            await self._user_message(uid, sid, block, row_id, attachments)
            if slot:
                await self._hub.publish(uid, "turn.started", {"session_id": sid})
                return True
            await self._hub.publish(uid, "inflight.ack", {"session_id": sid})
            return False

        return await self._launch(
            session, lambda estado: self._run_media(user, session, prepare, estado)
        )

    async def deposit(
        self,
        user: ResolvedUser,
        session: Session,
        block: str,
        attachments: Attachments | None = None,
    ) -> str:
        """Deja ``bloque`` en el historial SIN turno (persistencia simétrica de la media).

        Un fichero sin instrucción o una voz que no se pudo transcribir dejan rastro: el
        agente se entera de que llegó, y el próximo turno del usuario lo ve en su contexto.
        """
        await self._admit(session)
        self._check_admission(session)
        agent = self._agents[session.agent_id]
        sid = session.session_id
        await agent.history.record_user_message(block, channel=CHANNEL, chat_id=sid)
        row_id = await find_recent_id(agent.history_store, session.agent_id, sid, Role.USER, block)
        await self._user_message(user.user_id, sid, block, row_id, attachments)
        return STATUS_DEPOSITED

    async def command(
        self, user: ResolvedUser, session: Session, text: str, reply: Callable[[], Awaitable[str]]
    ) -> str:
        """Un comando slash: el texto y su respuesta quedan en la sesión, sin turno ni LLM.

        La respuesta se calcula DESPUÉS de anunciar el mensaje del usuario (en la app, el
        comando aparece antes que su resultado) y se publica como cualquier respuesta.

        Corre como tarea del canal: el drenaje la espera, así la respuesta de ``/reload``
        (que dispara el reinicio antes de existir) se guarda y se publica antes de cerrar.
        """
        await self._admit(session)
        self._check_admission(session)  # sin ``await`` hasta registrar la tarea
        task = asyncio.create_task(
            self._command(user, session, text, reply), name=f"gateway-comando-{session.session_id}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        await asyncio.shield(task)
        return STATUS_COMMAND

    async def _command(
        self, user: ResolvedUser, session: Session, text: str, reply: Callable[[], Awaitable[str]]
    ) -> None:
        agent = self._agents[session.agent_id]
        uid, sid = user.user_id, session.session_id
        await agent.history.record_user_message(text, channel=CHANNEL, chat_id=sid)
        row_id = await find_recent_id(agent.history_store, session.agent_id, sid, Role.USER, text)
        await self._user_message(uid, sid, text, row_id)
        response = await reply()
        await agent.history.record_assistant_message(response, channel=CHANNEL, chat_id=sid)
        row_id = await find_recent_id(
            agent.history_store, session.agent_id, sid, Role.ASSISTANT, response
        )
        message = Message(role=Role.ASSISTANT, content=response, timestamp=self._clock())
        references = await self._references(uid, sid)
        await self._hub.publish(
            uid,
            "message.created",
            {"session_id": sid, "message": message_json(row_id, message, None, references)},
            True,
        )
        await self._touch(uid, sid)

    async def _launch(
        self, session: Session, run: Callable[[asyncio.Future[str]], Coroutine[Any, Any, None]]
    ) -> str:
        """Lanza ``correr(estado)`` como tarea del canal y espera el estado inicial."""
        await self._admit(session)
        self._check_admission(session)  # sin ``await`` hasta registrar la tarea
        status: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        # Recoge la excepción aunque nadie espere ya (petición cortada): sin esto asyncio
        # avisaría "exception was never retrieved".
        status.add_done_callback(lambda f: f.cancelled() or f.exception())
        task = asyncio.create_task(run(status), name=f"gateway-turno-{session.session_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        key = (session.agent_id, session.session_id)
        self._by_session.setdefault(key, set()).add(task)
        task.add_done_callback(lambda t: self._release_task(key, t))
        return await asyncio.shield(status)

    def _release_task(self, key: tuple[str, str], task: asyncio.Task[None]) -> None:
        tasks = self._by_session.get(key)
        if tasks is None:
            return
        tasks.discard(task)
        if not tasks:
            del self._by_session[key]

    async def cancel(self, session: Session) -> bool:
        """Kill-switch cooperativo del turno de la sesión; ``False`` si no había uno."""
        agent = self._agents[session.agent_id]
        return await agent.scope_registry.request_cancel(
            (session.agent_id, CHANNEL, session.session_id)
        )

    async def wait_for_session(self, session: Session, timeout: float) -> bool:
        """Espera a que terminen los turnos de ESTA sesión; ``False`` si pasa ``timeout`` s.

        No cancela nada (``cancel`` va antes) y no espera a las demás sesiones ni al
        título automático: es lo que necesita el borrado para no pisar un turno vivo.
        """
        tasks = set(self._by_session.get((session.agent_id, session.session_id), ()))
        if not tasks:
            return True
        _, alive = await asyncio.wait(tasks, timeout=timeout)
        return not alive

    # --- ciclo de vida ------------------------------------------------------------

    async def wait_for(self) -> None:
        """Espera a que no quede ningún turno en curso (sin cancelar nada)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def drain(self, timeout: float) -> None:
        """Deja de aceptar turnos, espera a los vivos ``timeout`` s y cancela los que queden.

        Contrato de ``IChannel.stop``: la respuesta que el canal le debe al usuario se
        entrega antes de apagar. Lo cancelado se anuncia como ``turn.failed`` ``cancelado``.
        """
        self._closed = True
        pending = set(self._tasks)
        if not pending:
            return
        _, alive = await asyncio.wait(pending, timeout=timeout)
        for task in alive:
            task.cancel()
        if alive:
            await asyncio.gather(*alive, return_exceptions=True)

    def reopen(self) -> None:
        self._closed = False

    # --- el turno -----------------------------------------------------------------

    @staticmethod
    def _pin(status: asyncio.Future[str], value: str) -> None:
        if not status.done():
            status.set_result(value)

    async def _touch(self, user_id: str, session_id: str) -> None:
        """Tras un ``message.created``: la sesión sube en la lista y avisa cómo quedó."""
        await self._sessions.touch(user_id, session_id, self._clock())
        await announce_session(self._sessions, self._hub, user_id, session_id)

    async def _user_message(
        self,
        user_id: str,
        session_id: str,
        text: str,
        row_id: int | None = None,
        attachments: Attachments | None = None,
    ) -> None:
        """``message.created`` del mensaje del usuario.

        En un turno de texto su fila aún no se conoce (el id va ``None``); la media la
        persiste el canal antes de anunciarla y pasa el suyo.
        """
        message = Message(role=Role.USER, content=text, timestamp=self._clock())
        if attachments and row_id is not None:
            await self._files.associate([str(a["file_id"]) for a in attachments], row_id)
        references = await self._references(user_id, session_id, attachments)
        await self._hub.publish(
            user_id,
            "message.created",
            {
                "session_id": session_id,
                "message": message_json(row_id, message, attachments, references),
            },
            True,
        )
        await self._touch(user_id, session_id)

    async def _publish_failure(self, user_id: str, session_id: str, kind: str) -> None:
        await self._hub.publish(
            user_id, "turn.failed", {"session_id": session_id, "error_clase": kind}, True
        )

    async def _execute_turn(
        self, user: ResolvedUser, session: Session, user_input: str | None
    ) -> tuple[str, str | None]:
        """Corre el agente y devuelve ``(respuesta, clase_fallo)``.

        ``user_input=None`` es el turno derivado del historial (la media ya persistida). Un
        fallo se clasifica y se loguea por su clase: nunca ``str(exc)``. La cancelación
        propaga.
        """
        agent = self._agents[session.agent_id]
        uid, sid = user.user_id, session.session_id
        ctx = ChannelContext(
            channel_type=CHANNEL,
            user_id=uid,
            chat_id=sid,
            sender_name=user.name or None,
            # Un recordatorio agendado desde esta sesión vuelve a ella, no a la Bandeja.
            reply_to=f"{uid}/{sid}",
        )
        try:
            response = await agent.run_agent.execute(
                user_input=user_input,
                ctx=ctx,
                channel=CHANNEL,
                chat_id=sid,
                identity=IdentityScope(USER_CHANNEL, uid),
                is_operator=user.role == UserRole.OPERATOR,
                intermediate_sink=SinkSse(self._hub, uid, sid, lambda: self._references(uid, sid)),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — se clasifica y se cuenta por turn.failed
            logger.error(
                "Gateway: el turno de la sesión %s falló (%s)",
                sid,
                type(exc).__name__,
                exc_info=exc,
            )
            return "", classify_error(exc)
        return response, None

    async def _run(
        self,
        user: ResolvedUser,
        session: Session,
        text: str,
        status: asyncio.Future[str],
        attachments: Attachments | None = None,
    ) -> None:
        agent = self._agents[session.agent_id]
        agent_id, sid, uid = session.agent_id, session.session_id, user.user_id
        key = (agent_id, sid)
        started = False
        token = object()
        failure_kind: str | None = None

        async def execute() -> str:
            nonlocal started, failure_kind
            started = True
            self._working[key] = token
            self._pin(status, STATUS_STARTED)
            await self._user_message(uid, sid, text, None, attachments)
            await self._hub.publish(uid, "turn.started", {"session_id": sid})
            response, failure_kind = await self._execute_turn(user, session, text)
            if attachments:
                await self._anchor(agent, user, sid, text, attachments)
            return response

        try:
            result = await dispatch_inbound_turn(
                scope_registry=agent.scope_registry,
                history=agent.history,
                scope=(agent_id, CHANNEL, sid),
                message=text,
                execute=execute,
            )
            if not result.executed:
                # Scope ocupado: el mensaje ya quedó en history.db para el loop vivo.
                self._pin(status, STATUS_QUEUED)
                await self._user_message(uid, sid, text, None, attachments)
                if attachments:
                    await self._anchor(agent, user, sid, text, attachments)
                await self._hub.publish(uid, "inflight.ack", {"session_id": sid})
            elif failure_kind is not None:
                await self._publish_failure(uid, sid, failure_kind)
            else:
                await self._close_turn(user, session, result.reply)
        except asyncio.CancelledError:
            if started:
                await self._publish_failure(uid, sid, "cancelado")
            raise
        except Exception as exc:  # noqa: BLE001 — nunca se pierde el turno en silencio
            logger.error(
                "Gateway: error inesperado en el turno de la sesión %s (%s)",
                sid,
                type(exc).__name__,
                exc_info=exc,
            )
            if not status.done():
                status.set_exception(exc)
            elif started:
                await self._publish_failure(uid, sid, classify_error(exc))
        finally:
            # Solo la tarea que marcó puede desmarcar: un encolado nunca marcó, y un turno
            # nuevo (scope ya libre) tiene su propia ficha aunque este aún esté cerrando.
            if self._working.get(key) is token:
                del self._working[key]
            if not status.done():
                status.set_exception(
                    ErrorApi(503, "servidor_reiniciando", "El servidor se está reiniciando.")
                )

    async def _run_media(
        self,
        user: ResolvedUser,
        session: Session,
        prepare: PrepareMedia,
        status: asyncio.Future[str],
    ) -> None:
        """El turno de un mensaje con media: el slot se toma ANTES de preparar (foto, álbum).

        Mismos eventos, misma ficha de ``trabajando`` y misma clasificación de fallos que
        ``_run``; cambia el orden: ``prepare`` (persistir, analizar) corre con el slot ya
        resuelto y decide si hay turno, que entonces se deriva del historial.
        """
        agent = self._agents[session.agent_id]
        agent_id, sid, uid = session.agent_id, session.session_id, user.user_id
        scope = (agent_id, CHANNEL, sid)
        key = (agent_id, sid)
        token = object()
        slot = False
        failure_kind: str | None = None
        response = ""
        try:
            slot = await agent.scope_registry.try_mark_busy(scope)
            if slot:
                self._working[key] = token
                self._pin(status, STATUS_STARTED)
            else:
                self._pin(status, STATUS_QUEUED)
            try:
                try:
                    run = await prepare(slot)
                except _MediaFailure as failure:
                    run, failure_kind = False, failure.kind
                if slot and run:
                    response, failure_kind = await self._execute_turn(user, session, None)
            finally:
                # Antes de cerrar: un mensaje que la app mande al ver ``turn.finished``
                # arranca otro turno, no queda encolado en uno que ya terminó.
                if slot:
                    await agent.scope_registry.mark_idle(scope)
            if slot:
                if failure_kind is not None:
                    await self._publish_failure(uid, sid, failure_kind)
                else:
                    await self._close_turn(user, session, response)
        except asyncio.CancelledError:
            if slot:
                await self._publish_failure(uid, sid, "cancelado")
            raise
        except Exception as exc:  # noqa: BLE001 — nunca se pierde el turno en silencio
            logger.error(
                "Gateway: error inesperado en el turno de media de la sesión %s (%s)",
                sid,
                type(exc).__name__,
                exc_info=exc,
            )
            if not status.done():
                status.set_exception(exc)
            elif slot:
                await self._publish_failure(uid, sid, classify_error(exc))
        finally:
            if self._working.get(key) is token:
                del self._working[key]
            if not status.done():
                status.set_exception(
                    ErrorApi(503, "servidor_reiniciando", "El servidor se está reiniciando.")
                )

    async def _close_turn(self, user: ResolvedUser, session: Session, response: str) -> None:
        """La respuesta del asistente y el cierre. Va DESPUÉS de liberar el scope: un mensaje
        que la app mande al ver ``turn.finished`` arranca otro turno, no queda encolado en
        uno que ya terminó."""
        uid, sid = user.user_id, session.session_id
        if response.strip():
            agent = self._agents[session.agent_id]
            row_id = await find_recent_id(
                agent.history_store, session.agent_id, sid, Role.ASSISTANT, response
            )
            message = Message(role=Role.ASSISTANT, content=response, timestamp=self._clock())
            references = await self._references(uid, sid)
            await self._hub.publish(
                uid,
                "message.created",
                {"session_id": sid, "message": message_json(row_id, message, None, references)},
                True,
            )
            await self._touch(uid, sid)
        await self._hub.publish(uid, "turn.finished", {"session_id": sid}, True)
        if response.strip() and session.kind == PERSISTENT_TYPE and session.title is None:
            self._launch_title(user, session, response)

    # --- título automático --------------------------------------------------------

    def _launch_title(self, user: ResolvedUser, session: Session, response: str) -> None:
        """Titula en segundo plano: ``turn.finished`` ya salió y no espera al LLM.

        La tarea cuenta para el drenaje (``wait_for``/``drain``) pero NO como turno de la
        sesión: borrar la sesión no la espera, y su escritura condicional no la resucita.
        """
        if self._closed:
            return
        task = asyncio.create_task(
            self._headline(user, session, response), name=f"gateway-titulo-{session.session_id}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _headline(self, user: ResolvedUser, session: Session, response: str) -> None:
        """Pide el título con el primer mensaje del usuario y la respuesta; sin título si falla."""
        uid, sid = user.user_id, session.session_id
        llm = getattr(self._agents[session.agent_id], "llm", None)
        if llm is None:
            return
        try:
            actual = await self._sessions.get(uid, sid)
            if actual is None or actual.kind != PERSISTENT_TYPE or actual.title is not None:
                return  # borrada, o ya tiene título (la renombró el usuario)
            agent = self._agents[session.agent_id]
            page = await agent.history_store.load_page(session.agent_id, CHANNEL, sid, None, 50)
            first = next(
                (m.content for _, m in reversed(page) if m.role == Role.USER and m.origin is None),
                "",
            )
            title = await generate_title(llm, first, response)
            if title is None:
                return
            # El título sale hacia la app (``session.updated``, ``GET /v1/sessions``): pasa por
            # el mismo borde que el contenido, porque el LLM puede repetir una ruta del servidor.
            title = rewrite_paths(title, await self._references(uid, sid))
            # Condicional en el UPDATE: un renombrado que llegó mientras el LLM pensaba gana.
            new = await self._sessions.headline_if_empty(uid, sid, title)
            if new is None:
                return
            unread_items = (await self._sessions.unread_items(uid)).get(sid, 0)
            await self._hub.publish(
                uid, "session.updated", {"session": session_to_json(new, unread_items)}, True
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — un título perdido no vale un error
            logger.warning("Gateway: no se pudo titular la sesión %s (%s)", sid, type(exc).__name__)
