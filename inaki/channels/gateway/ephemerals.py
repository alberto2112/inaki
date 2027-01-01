"""El turno efímero del canal gateway: el contexto vive en el dispositivo.

``POST /v1/ephemeral/turn`` trae el historial en cada turno, lo ejecuta con
``execute_injected`` (nunca toca ``history.db``) y lo cuenta por el stream de la PROPIA
petición: ``turn.started · [turn.thinking · tool.* · turn.intermediate]* · final`` (o
``turn.failed``), sin ``id:`` porque nada es durable ni pasa por el hub. El servidor no
guarda nada del turno: ni el historial, ni la respuesta, ni logs con contenido.

Lo que el usuario manda con el turno en vuelo se incorpora (lo drena el kernel en sus
checkpoints) y, si llega después del último, se une con ``\\n`` y corre OTRO turno en el
mismo stream antes del ``final`` (hasta ``MAX_CHAINED``); el resto vuelve en el
``final`` como ``no_incorporados`` (cadena). Si el turno falla o se cancela, lo encolado
vuelve igual en el ``turn.failed``: un mensaje con ``inflight.ack`` nunca se pierde.

Si el ``historial`` entrante está vacío (el primer turno) el ``final`` suma ``titulo``: lo
calcula el LLM del agente y el servidor no lo guarda (``titulos.generate_title``).

El turno corre en una tarea que POSEE el gestor (como los persistentes): ``stop()`` la
cancela y la cuenta, y una petición cortada la cancela (nadie recibiría la respuesta).
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from inaki.channels.gateway.ephemeral_attachments import EPH_ID, EphemeralStore, Saved
from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import attachment_type
from inaki.channels.gateway.titles import generate_title
from inaki.channels.gateway.hub import format_event
from inaki.channels.gateway.messages import message_json, rewrite_paths
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.turn_devices import (
    MAX_CHOSEN_DEVICES,
    ChatDevices,
    use_in_ephemeral_chat,
)
from inaki.channels.gateway.turns import classify_error
from inaki.channels.gateway.uploads import Upload
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.kernel.domain.inflight import InflightQueue
from inaki.kernel.ports.channel_port import IIntermediateSink
from inaki.kernel.ports.turn_tracer_port import ITurnTracer, NullTurnTracer
from inaki.shared.attachment import IncomingAttachment, format_album, format_attachment
from inaki.shared.channel_context import ChannelContext
from inaki.shared.errors import TranscriptionError, TranscriptionFileTooLargeError
from inaki.shared.identity import USER_CHANNEL, IdentityScope
from inaki.shared.message import Message, Role

logger = logging.getLogger(__name__)

HISTORY_MAX_MESSAGES = 500
"""Mensajes máximos del historial que manda el cliente (rastro protocolar incluido). Pasado
el tope es 422: el servidor no recorta en silencio lo que el cliente cree haber mandado."""
HISTORY_MAX_BYTES = 2 * 1024 * 1024
"""Bytes máximos del JSON ``datos`` (historial, estado y texto)."""
MAX_TEXT = 20_000
"""Caracteres máximos del texto del turno (el mismo tope que un mensaje persistente)."""

CLIENT_ROLES = frozenset({Role.USER, Role.ASSISTANT, Role.TOOL, Role.TOOL_RESULT})
"""Roles que puede traer un historial del cliente. ``system`` NO: el prompt del sistema lo
arma el servidor, y un ``system`` fabricado no tiene por qué obedecerse."""
_FORBIDDEN_IN_MESSAGE = ("thinking", "provider_content")
"""Campos que el servidor nunca entrega (no se persisten, ver ``Message``): si el cliente los
manda es un cliente roto o uno que fabrica historial; se rechaza con el motivo."""

MAX_CHAINED = 3
"""Turnos extra que se encadenan con lo que llegó tras el último checkpoint. Pasado el tope,
el resto vuelve al cliente (``no_incorporados``): un cliente que no calla no ata el turno."""

DEFAULT_VOICE_MIME = "audio/ogg"

_ALLOWED_CONTEXT = frozenset({"agent_id", "turn_id", "channel", "chat_id"})
_ALLOWED_FIELDS = frozenset(
    {
        "ephemeral",
        "skip_marker",
        "is_operator",
        "skip_persist",
        "bypass",
        "tools",
        "skills",
        "knowledge_chunks",
        "iteration",
        "tool",
        "call_id",
        "success",
        "tool_calls",
        "thinking",
    }
)
"""Lo ÚNICO que el tracer efímero deja pasar: metadatos sin texto del usuario (nombres de
tool, contadores, banderas). Es una lista de permitidos y no de prohibidos: un campo
nuevo del kernel que lleve contenido no se cuela por llamarse distinto (RF-E10)."""
_MAX_VALUE_LENGTH = 64
_DISCARD = object()


def _clean_value(value: object) -> object:
    """El valor si es un escalar corto o una lista de cadenas cortas; si no, ``_DISCARD``."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= _MAX_VALUE_LENGTH else _DISCARD
    if isinstance(value, (list, tuple)) and all(
        isinstance(v, str) and len(v) <= _MAX_VALUE_LENGTH for v in value
    ):
        return list(value)
    return _DISCARD


def _filter_items(allowed: frozenset[str], fields: Mapping[str, object]) -> dict[str, object]:
    output: dict[str, object] = {}
    for key, value in fields.items():
        if key not in allowed:
            continue
        clean = _clean_value(value)
        if clean is not _DISCARD:
            output[key] = clean
    return output


class ContentlessTracer(ITurnTracer):
    """Reenvía al tracer base solo metadatos: nunca el texto del usuario ni del modelo.

    Un turno efímero promete que su contenido no deja huella en el servidor, y el modo
    debug del daemon escribe trazas a disco: este envoltorio las deja sin contenido.
    """

    def __init__(self, base: ITurnTracer | None = None) -> None:
        self._base = base or NullTurnTracer()

    def bind(self, **context: object) -> ITurnTracer:
        return ContentlessTracer(self._base.bind(**_filter_items(_ALLOWED_CONTEXT, context)))

    def trace(self, event: str, **fields: object) -> None:
        self._base.trace(event, **_filter_items(_ALLOWED_FIELDS, fields))


def _invalid(detail: str) -> ErrorApi:
    return ErrorApi(422, "solicitud_invalida", detail)


def _large_history(detail: str) -> ErrorApi:
    return ErrorApi(422, "historial_demasiado_grande", detail)


class _IncomingMessage(BaseModel):
    """Un mensaje del historial del cliente: lo que ``message_json`` le dio (``id`` y
    ``adjuntos`` se ignoran: son de la app)."""

    model_config = ConfigDict(extra="ignore")

    role: Role
    content: str
    timestamp: datetime | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None
    tool_ok: bool | None = None


def validate_history(raw_history: object, data_size: int) -> list[Message]:
    """El historial del cliente como ``Message``; 422 con el motivo si no es válido.

    Raises:
        ErrorApi: 422 ``historial_demasiado_grande`` (cantidad o tamaño) o
            ``solicitud_invalida`` (forma, rol, campos que el servidor nunca entrega).
    """
    if raw_history is None:
        return []
    if not isinstance(raw_history, list):
        raise _invalid("historial: debe ser una lista")
    if len(raw_history) > HISTORY_MAX_MESSAGES:
        raise _large_history(f"historial: máximo {HISTORY_MAX_MESSAGES} mensajes")
    if data_size > HISTORY_MAX_BYTES:
        raise _large_history(f"historial: máximo {HISTORY_MAX_BYTES // (1024 * 1024)} MB en total")
    messages: list[Message] = []
    for i, raw in enumerate(raw_history):
        if not isinstance(raw, dict):
            raise _invalid(f"historial[{i}]: debe ser un objeto")
        for field_name in _FORBIDDEN_IN_MESSAGE:
            if field_name in raw:
                raise _invalid(f"historial[{i}]: el campo {field_name} no se admite")
        try:
            incoming = _IncomingMessage.model_validate(raw)
        except ValidationError as exc:
            # Solo campo y motivo: el ``input`` echado es contenido del usuario.
            reason = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
            )
            raise _invalid(f"historial[{i}]: {reason}") from None
        if incoming.role not in CLIENT_ROLES:
            raise _invalid(f"historial[{i}]: el rol {incoming.role.value} no se admite")
        for j, call in enumerate(incoming.tool_calls or []):
            if "id" in call and not isinstance(call["id"], str):
                raise _invalid(f"historial[{i}]: tool_calls[{j}].id debe ser una cadena")
        messages.append(Message(**incoming.model_dump()))
    return messages


def validate_state(raw_history: object) -> ConversationState | None:
    """El sticky state que devolvió el turno anterior (``None`` = sin estado)."""
    if raw_history is None:
        return None
    if not isinstance(raw_history, dict) or set(raw_history) - {"sticky_skills", "sticky_tools"}:
        raise _invalid("estado: solo admite sticky_skills y sticky_tools")
    parts: dict[str, dict[str, int]] = {}
    for field_name in ("sticky_skills", "sticky_tools"):
        value = raw_history.get(field_name) or {}
        if not isinstance(value, dict) or not all(
            isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 1000
            for k, v in value.items()
        ):
            raise _invalid(f"estado.{field_name}: debe ser un mapa nombre → turnos restantes")
        parts[field_name] = dict(value)
    return ConversationState(**parts)


def state_json(status: ConversationState) -> dict[str, dict[str, int]]:
    return {"sticky_skills": dict(status.sticky_skills), "sticky_tools": dict(status.sticky_tools)}


def validate_eph_id(value: object) -> str:
    if not isinstance(value, str) or not EPH_ID.match(value):
        raise _invalid("eph_id: debe ser un identificador de 8 a 64 caracteres [A-Za-z0-9_-]")
    return value


def _without_references() -> Mapping[str, str]:
    return {}


@dataclass
class _Turn:
    """Un turno efímero en curso: su cola in-flight, su cola de salida y su tarea."""

    key: tuple[str, str, str]
    tail: InflightQueue = field(default_factory=InflightQueue)
    output: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    task: asyncio.Task[None] | None = None
    references: Callable[[], Mapping[str, str]] = field(default=_without_references)
    """``ruta → file:<id>`` de los adjuntos del chat: el borde hacia la app (``rewrite``)."""

    def rewrite(self, text: str) -> str:
        return rewrite_paths(text, self.references())

    def emit_event(self, kind: str, payload: dict[str, Any]) -> None:
        self.output.put_nowait(format_event(kind, payload, None))

    def close(self) -> None:
        self.output.put_nowait(None)


class EphemeralSink(IIntermediateSink):
    """Lo que el turno cuenta mientras corre, directo al stream de su petición."""

    def __init__(self, turn: _Turn, eph_id: str) -> None:
        self._turn = turn
        self._eph_id = eph_id

    def _emit(self, kind: str, extra: dict[str, Any] | None = None) -> None:
        self._turn.emit_event(kind, {"eph_id": self._eph_id, **(extra or {})})

    async def emit(self, text: str) -> None:
        self._emit("turn.intermediate", {"text": self._turn.rewrite(text)})

    async def thinking(self) -> None:
        self._emit("turn.thinking")

    async def tool_started(self, name: str) -> None:
        self._emit("tool.started", {"name": name})

    async def tool_finished(self, name: str, ok: bool) -> None:
        self._emit("tool.finished", {"name": name, "ok": ok})


def _attachment(path: str, name: str, mime: str, kind: str | None = None) -> IncomingAttachment:
    return IncomingAttachment(
        type=kind or attachment_type(mime),  # type: ignore[arg-type]
        path=path,
        name=name,
        mime=mime,
        file_ref=path.rsplit("/", 1)[-1],
    )


class EphemeralManager:
    """Dueño de los turnos efímeros en curso: los corre, encola lo que llega en vuelo y los drena."""

    def __init__(
        self,
        *,
        agents: Mapping[str, ReachableAgent],
        file_store: EphemeralStore,
        sse_heartbeat_seconds: float = 20,
    ) -> None:
        self._agents = agents
        self.file_store = file_store
        self._heartbeat = sse_heartbeat_seconds
        # (usuario, agente, eph_id) -> turno. El usuario va en la clave: el mismo eph_id de
        # otro usuario es OTRO turno, nunca un mensaje colado en el de alguien.
        self._active: dict[tuple[str, str, str], _Turn] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    # --- consultas / ciclo de vida ------------------------------------------------

    def running(self, user_id: str, agent_id: str, eph_id: str) -> bool:
        return (user_id, agent_id, eph_id) in self._active

    def workspaces(self) -> list[str]:
        return [a.agent_config.workspace.path for a in self._agents.values()]

    async def wait_for(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def drain(self, timeout: float) -> None:
        """Deja de aceptar turnos, espera a los vivos ``timeout`` s y cancela los que queden.

        Lo cancelado se cuenta por su stream como ``turn.failed`` ``cancelado``. Idempotente.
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
        await asyncio.sleep(0)  # deja que los streams lean el cierre antes de apagar el servidor

    def reopen(self) -> None:
        self._closed = False

    # --- entrada ------------------------------------------------------------------

    def _agent(self, user: ResolvedUser, agent_id: str) -> ReachableAgent:
        agent = self._agents.get(agent_id)
        if agent is None or not user.allows(agent_id):
            raise ErrorApi(404, "agente_no_disponible", "El agente no está disponible.")
        return agent

    async def user_text(
        self,
        user: ResolvedUser,
        agent: ReachableAgent,
        eph_id: str,
        text: str | None,
        files: Sequence[Upload],
        voice: Upload | None,
        saved: list[Saved] | None = None,
    ) -> str:
        """El texto del turno: el escrito, o el bloque de la gramática de adjuntos.

        Los ficheros van a la carpeta temporal del ``eph_id``. Una foto va como bloque plano:
        ``process_photo`` escribe en stores persistentes (rostros, ids de historial) y un
        turno efímero no puede dejar eso; el modelo ve la ruta y la usa con sus tools.

        Si la petición falla a mitad (voz que no se transcribe, un fichero que no se guarda),
        lo que ELLA guardó se borra antes de propagar el error. ``guardados`` recibe lo que
        quedó en disco, para que el llamador pueda deshacerlo si falla después.
        """
        own: list[Saved] = saved if saved is not None else []
        try:
            return await self._text(user, agent, eph_id, text, files, voice, own)
        except BaseException:
            self.file_store.discard(own)
            own.clear()
            raise

    async def _text(
        self,
        user: ResolvedUser,
        agent: ReachableAgent,
        eph_id: str,
        text: str | None,
        files: Sequence[Upload],
        voice: Upload | None,
        own: list[Saved],
    ) -> str:
        workspace = agent.agent_config.workspace.path
        uid = user.user_id

        async def save(upload: Upload) -> tuple[str, str, str]:
            g = await self.file_store.save(
                workspace=workspace,
                user_id=uid,
                eph_id=eph_id,
                name=upload.name,
                mime=upload.mime,
                data=upload.data,
            )
            own.append(g)
            return str(g.path), g.name, g.mime

        if voice is not None:
            transcribe = agent.transcribe_audio
            if transcribe is None:
                raise _invalid_voice("voz_deshabilitada", "Este agente no acepta notas de voz.")
            path, name, mime = await save(
                Upload(voice.name, voice.mime or DEFAULT_VOICE_MIME, voice.data)
            )
            att = _attachment(path, name, mime, "audio")
            try:
                transcribe.check_size(len(voice.data))
                transcription = await transcribe.execute(
                    voice.data, mime, declared_size=len(voice.data)
                )
            except TranscriptionFileTooLargeError:
                raise _invalid_voice(
                    "audio_demasiado_grande", "El audio es demasiado grande."
                ) from None
            except TranscriptionError as exc:
                logger.warning(
                    "Gateway: transcripción efímera fallida para '%s' (%s)",
                    agent.agent_config.id,
                    type(exc).__name__,
                )
                raise _invalid_voice(
                    "transcripcion_fallida", "No se pudo transcribir la nota de voz."
                ) from None
            return format_attachment(att, transcription=transcription, caption=text or "")

        if not files:
            assert text is not None  # el llamador exige texto, ficheros o voz
            return text
        atts = []
        for upload in files:
            path, name, mime = await save(upload)
            atts.append(_attachment(path, name, mime))
        if len(atts) > 1:
            return format_album(atts, caption=text or "")
        return format_attachment(atts[0], caption=text or "")

    async def start(
        self,
        user: ResolvedUser,
        agent_id: str,
        eph_id: str,
        *,
        history: Any,
        status: Any,
        data_size: int,
        text: str | None,
        files: Sequence[Upload] = (),
        voice: Upload | None = None,
        devices: ChatDevices = ChatDevices(),
    ) -> AsyncGenerator[str, None]:
        """Valida, y devuelve el stream SSE del turno (o el ``inflight.ack`` si ya hay uno).

        La validación y la preparación de adjuntos ocurren ANTES de devolver el stream: un
        error es un 4xx normal, no un evento dentro de un 200.
        """
        if self._closed:
            raise ErrorApi(
                503, "servidor_reiniciando", "El servidor se está reiniciando: reintentá en breve."
            )
        agent = self._agent(user, agent_id)
        key = (user.user_id, agent_id, eph_id)
        if text is None and not files and voice is None:
            raise _invalid("texto: el mensaje necesita texto, un fichero o una nota de voz")

        # Con un turno vivo, el historial y el estado del POST no se usan: no se validan.
        messages: list[Message] | None = None
        client_state: ConversationState | None = None
        if key not in self._active:
            messages = validate_history(history, data_size)
            client_state = validate_state(status)
        saved: list[Saved] = []
        user_input = await self.user_text(user, agent, eph_id, text, files, voice, saved)

        alive = self._active.get(key)  # pudo cambiar mientras se guardaban los adjuntos
        if alive is not None:
            alive.tail.enqueue(Message(role=Role.USER, content=user_input))
            return self._ack(eph_id)
        if messages is None:  # el turno vivo terminó mientras tanto: este arranca uno nuevo
            try:
                messages = validate_history(history, data_size)
                client_state = validate_state(status)
            except ErrorApi:
                self.file_store.discard(saved)
                raise

        turn = _Turn(key)
        self._active[key] = turn
        task = asyncio.create_task(
            self._run(turn, user, agent, eph_id, messages, client_state, user_input, devices),
            name=f"gateway-efimero-{eph_id}",
        )
        turn.task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return self._stream(turn)

    # --- el stream ----------------------------------------------------------------

    @staticmethod
    async def _ack(eph_id: str) -> AsyncGenerator[str, None]:
        yield format_event("inflight.ack", {"eph_id": eph_id}, None)

    async def _stream(self, turn: _Turn) -> AsyncGenerator[str, None]:
        """Los eventos del turno, con un ``: ping`` cada ``heartbeat`` s de silencio."""
        finished = False
        reading: asyncio.Future[str | None] | None = None
        try:
            while True:
                if reading is None:
                    reading = asyncio.ensure_future(turn.output.get())
                done, _ = await asyncio.wait({reading}, timeout=self._heartbeat)
                if not done:
                    yield ": ping\n\n"
                    continue
                item = reading.result()
                reading = None
                if item is None:
                    finished = True
                    return
                yield item
        finally:
            if reading is not None:
                reading.cancel()
            # La petición se cortó antes del cierre: nadie recibiría la respuesta.
            if not finished and turn.task is not None and not turn.task.done():
                turn.task.cancel()

    # --- el turno -----------------------------------------------------------------

    async def _run(
        self,
        turn: _Turn,
        user: ResolvedUser,
        agent: ReachableAgent,
        eph_id: str,
        history: list[Message],
        status: ConversationState | None,
        user_input: str,
        devices: ChatDevices,
    ) -> None:
        """Corre el turno y los encadenados, y cuenta el final (o el fallo) por el stream.

        El ``final`` lleva la respuesta del último turno, TODOS los ``mensajes_nuevos`` en
        orden y el último ``estado``; ``no_incorporados`` (cadena) solo si pasado el tope de
        encadenados aún quedaba texto en la cola.
        """
        uid = user.user_id
        chat_id = f"eph:{eph_id}"
        use_in_ephemeral_chat(chat_id, devices)
        workspace = agent.agent_config.workspace.path
        turn.references = lambda: self.file_store.references(workspace, eph_id)
        base = getattr(agent, "tracer", None)
        tracer = ContentlessTracer(base if isinstance(base, ITurnTracer) else None)
        new: list[Message] = []
        current_state = status
        entry = user_input
        chained = 0
        try:
            while True:
                turn.emit_event("turn.started", {"eph_id": eph_id})
                result = await agent.run_agent.execute_injected(
                    history=[*history, *new],
                    status=current_state,
                    user_input=entry,
                    ctx=ChannelContext(
                        channel_type=CHANNEL, user_id=uid, chat_id=chat_id, ephemeral=True
                    ),
                    channel=CHANNEL,
                    chat_id=chat_id,
                    identity=IdentityScope(USER_CHANNEL, uid),
                    intermediate_sink=EphemeralSink(turn, eph_id),
                    is_operator=user.role == UserRole.OPERATOR,
                    inflight=turn.tail,
                    tracer=tracer,
                )
                new.extend(result.new_messages)
                current_state = result.status
                # Sin ``await`` entre vaciar la cola y soltar la clave (o encadenar): un
                # mensaje que llegue después arranca otro turno, y lo que llegó tarde para el
                # último checkpoint corre en el turno siguiente en vez de perderse tras un ack.
                late = await turn.tail.pending()
                if late and chained < MAX_CHAINED:
                    chained += 1
                    entry = "\n".join(m.content for m in late)
                    continue
                self._release(turn)
                break
            payload: dict[str, Any] = {
                "respuesta": turn.rewrite(result.response),
                "mensajes_nuevos": [message_json(None, m, None, turn.references()) for m in new],
                "estado": state_json(result.status),
            }
            if late:
                payload["no_incorporados"] = turn.rewrite("\n".join(m.content for m in late))
            if not history and result.response.strip():
                # El primer turno de la conversación: el título viaja en el ``final`` y el
                # servidor no lo guarda (ni lo loguea). Sin título si el LLM falla.
                title = await generate_title(
                    getattr(agent, "llm", None), user_input, result.response
                )
                if title:
                    payload["titulo"] = turn.rewrite(title)
            turn.emit_event("final", payload)
        except asyncio.CancelledError:
            await self._failure(turn, "cancelado")
            raise
        except Exception as exc:  # noqa: BLE001 — se clasifica y se cuenta por turn.failed
            # Solo la clase: el texto de la excepción puede traer contenido (de un provider).
            logger.error("Gateway: el turno efímero %s falló (%s)", eph_id, type(exc).__name__)
            logger.debug("Gateway: traza del turno efímero %s", eph_id, exc_info=exc)
            await self._failure(turn, classify_error(exc))
        finally:
            self._release(turn)
            turn.close()

    async def _failure(self, turn: _Turn, error_class: str) -> None:
        """Cuenta el fallo; lo encolado (con ``inflight.ack``) vuelve en ``no_incorporados``.

        Vaciar la cola y soltar la clave van sin ``await`` suspendible entre medias: lo que
        llegue después arranca otro turno en vez de quedar aceptado y perdido.
        """
        pending = await turn.tail.pending()
        self._release(turn)
        payload: dict[str, Any] = {"error_clase": error_class}
        if pending:
            payload["no_incorporados"] = turn.rewrite("\n".join(m.content for m in pending))
        turn.emit_event("turn.failed", payload)

    def _release(self, turn: _Turn) -> None:
        """Solo el turno dueño de la clave la suelta (uno nuevo puede haberla tomado ya)."""
        if self._active.get(turn.key) is turn:
            del self._active[turn.key]


def _invalid_voice(error: str, detail: str) -> ErrorApi:
    return ErrorApi(422, error, detail)


def parse_data(raw: str) -> dict[str, Any]:
    """El JSON de ``datos`` como objeto; 422 si no lo es."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise _invalid("datos: no es un JSON válido") from None
    if not isinstance(data, dict):
        raise _invalid("datos: debe ser un objeto JSON")
    return data


def validate_device_ids(value: object) -> tuple[str, ...]:
    """Los dispositivos elegidos en el chat. Uno ajeno o viejo no es un error: no está
    conectado para este usuario y no se usa."""
    if value is None:
        return ()
    if (
        not isinstance(value, list)
        or len(value) > MAX_CHOSEN_DEVICES
        or not all(isinstance(v, str) and len(v) <= 100 for v in value)
    ):
        raise _invalid(f"device_ids: debe ser una lista de hasta {MAX_CHOSEN_DEVICES} ids")
    return tuple(value)


def validate_text(raw_history: object) -> str | None:
    if raw_history is None:
        return None
    if not isinstance(raw_history, str):
        raise _invalid("texto: debe ser una cadena")
    if len(raw_history) > MAX_TEXT:
        raise _invalid(f"texto: máximo {MAX_TEXT} caracteres")
    return raw_history if raw_history.strip() else None


__all__ = [
    "EphemeralManager",
    "HISTORY_MAX_BYTES",
    "HISTORY_MAX_MESSAGES",
    "ContentlessTracer",
    "parse_data",
    "validate_eph_id",
    "validate_text",
]
