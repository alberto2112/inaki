"""
RunAgentUseCase — orquesta un turno completo de conversación.

Flujo completo:
  1. Cargar historial del agente
  2. Leer digest markdown de memoria
  3. Listar skills y tools disponibles
  4. Si semantic routing activo: generar embedding y filtrar skills/tools relevantes
  5. Construir AgentContext y system prompt dinámico
  6. Llamar al LLM con historial + tools disponibles
  7. Si el LLM devuelve tool calls → ejecutar tools, añadir resultados, rellamar LLM
  8. Persistir los mensajes user/assistant en historial (y, si el agente activa
     ``chat_history.persist_tool_calls``, también el rastro de tool calls)
  9. Devolver respuesta final

Los mensajes de tipo tool se persisten con ``persist_tool_calls`` activo (el
default, desde la nota de migración ``outbound-send-single-owner``), y solo para
el agente principal.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from inaki.kernel.domain.skill import Skill
from inaki.kernel.domain.agent_context import AgentContext
from inaki.kernel.domain.agent_info import AgentInfoDTO
from inaki.kernel.domain.agent_settings import RunAgentSettings
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.entity_paths import channel_instructions_path, hot_file_path
from inaki.kernel.domain.protocol_history import (
    normalize_protocol_groups,
    window_per_conversation,
)
from inaki.kernel.domain.inflight import IInflightSource
from inaki.kernel.ports.background_delegation_port import IBackgroundDelegationQueue
from inaki.kernel.ports.channel_port import IIntermediateSink
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.history_port import IHistoryStore, ToolOutputArchive
from inaki.kernel.ports.knowledge_port import IKnowledgeRetriever
from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.kernel.ports.scope_registry_port import IScopeRegistry
from inaki.kernel.ports.skill_port import ISkillRepository
from inaki.kernel.ports.tool_port import IToolExecutor
from inaki.kernel.ports.turn_tracer_port import ITurnTracer, NullTurnTracer
from inaki.kernel._tool_loop import run_tool_loop
from inaki.kernel._turn_pipeline import (
    ATTACHMENTS_SECTION,
    INFLIGHT_CLARIFICATIONS_SECTION,
    PersistingIntermediateSink,
    RecordingIntermediateSink,
    assemble_turn_messages,
    expand_includes,
    extract_trailing_user_batch,
    prefetch_knowledge,
    render_in_flight_section,
    run_semantic_routing,
    should_bypass_routing_for_short_input,
    without_unavailable,
)
from inaki.shared.channel_context import (
    ChannelContext,
    TurnScope,
    current_channel_context,
    reset_current_channel_context,
    reset_current_turn_scope,
    set_current_channel_context,
    set_current_turn_scope,
)
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.identity import USER_CHANNEL, IdentityScope
from inaki.shared.message import Message, MessageDelivery, MessageOrigin, Role
from inaki.shared.skip_marker import is_skip_response

logger = logging.getLogger(__name__)


def _context_id(ctx: ChannelContext | None, identity: IdentityScope | None) -> str | None:
    """Valor de ``{{CHANNEL.CONTEXTID}}`` (C-2): el slug con identidad de usuario, si no ``ctx.context_id``."""
    if identity is not None and identity.channel == USER_CHANNEL:
        return identity.chat_id
    return ctx.context_id if ctx else None


def _hot_file(agent_dir: str, key: IdentityScope) -> str | None:
    """Valor de ``{{MEMORY.HOT_FILE}}``: la MISMA ruta que lee ``_read_user_context``."""
    path = hot_file_path(agent_dir, key)
    return str(path) if path is not None else None


# Truncado de tool results al persistirlos: se conserva el 40 % del presupuesto
# de la cabeza y el 60 % de la cola (el final suele traer el exit code, el JSON de
# estado o el resumen). El marcador va en inglés: lo lee el LLM, y nombra la tool
# y la ref con las que recuperar el output entero (ver ``tool-output-completo``).
_TRUNCATED_HEAD_RATIO = 40
_TRUNCATED_MARKER = (
    "\n…[{omitted} of {total} chars omitted. Full output still stored: "
    'call tool_output with ref="{ref}"]…\n'
)
# Turno inyectado (efímero): el output completo NO se guarda en ningún lado, así
# que el marcador no puede prometer un ``tool_output`` (invariante
# ``tool-output-completo``: "no lo tengo" no es "no pasó").
_TRUNCATED_MARKER_WITHOUT_FILE = (
    "\n…[{omitted} of {total} chars omitted. The full output was not kept: "
    "this conversation is not stored on the server]…\n"
)


@dataclass
class InjectedTurn:
    """Resultado de ``execute_injected``: lo que el cliente guarda del turno.

    ``mensajes_nuevos`` va en el orden en que el LLM los vio: el user del turno,
    el rastro protocolar (assistant con tool_calls y tool results recortados),
    los mensajes en vuelo drenados y la respuesta final. ``estado`` es el sticky
    state que el cliente devuelve en el turno siguiente.
    """

    response: str
    new_messages: list[Message] = field(default_factory=list)
    status: ConversationState = field(default_factory=ConversationState)


class _HistorySource(Protocol):
    """De dónde sale y adónde va el historial de un turno (interna del kernel).

    ``_PersistedHistory`` es ``history.db`` (el turno de siempre);
    ``_InjectedHistory`` es el historial que manda el cliente y nunca toca la DB.
    """

    persists: bool
    taken: list[Message]
    """Los mensajes que esperaban y entraron en el contexto del turno (tras ``open_file``)."""

    async def load(self) -> list[Message]: ...

    async def load_state(self) -> ConversationState: ...

    async def open_file(self, user_msg: Message | None) -> dict[str, Any]:
        """Registra el user del turno y devuelve los kwargs de drain del tool loop."""
        ...

    async def discard_input(self) -> None:
        """Quita el user que registró ``open_file``: el turno falló y se va a repetir."""
        ...

    async def register(self, msg: Message) -> None: ...

    async def record_trace(self, msg: Message) -> None: ...

    async def save_state(self, status: ConversationState) -> None: ...


async def _announce_taken(source: _HistorySource, sink: IIntermediateSink | None) -> None:
    """Avisa UNA vez de los mensajes que este turno marcó como leídos."""
    taken, source.taken = source.taken, []
    if taken and sink is not None:
        await sink.messages_taken(taken)


class _PersistedHistory:
    """``history.db``: exactamente el comportamiento previo de ``_execute_turn``."""

    def __init__(
        self,
        uc: RunAgentUseCase,
        agent_id: str,
        channel: str,
        chat_id: str,
        ephemeral: bool,
        user_row_id: int | None = None,
        before_id: int | None = None,
        take_queued: bool = False,
    ) -> None:
        self._uc = uc
        self._history = uc._history
        self._agent_id = agent_id
        self._channel = channel
        self._chat_id = chat_id
        self._ephemeral = ephemeral
        self._user_row_id = user_row_id
        self._before_id = before_id
        self._take_queued = take_queued
        self._own_row: int | None = None
        self.persists = not ephemeral
        self.taken: list[Message] = []

    async def load(self) -> list[Message]:
        # Aislar historial por (channel, chat_id) salvo que merge_chats esté activo.
        # Sin filtro, el LLM recibiría mensajes de otros chats del mismo agente
        # (p. ej. privado de Telegram viendo mensajes del grupo).
        merge = self._uc._settings.merge_chats
        channel, chat_id = (None, None) if merge else (self._channel, self._chat_id)
        if self._take_queued:
            return await self._load_with_queued(channel, chat_id)
        if self._before_id is None:
            return await self._history.load(self._agent_id, channel=channel, chat_id=chat_id)
        # Lo que llegó después del mensaje del turno lo trae el drain.
        history = await self._history.load(
            self._agent_id, channel=channel, chat_id=chat_id, before_id=self._before_id
        )
        if self._ephemeral or self._user_row_id is None:
            return history
        # Lo que un reinicio dejó en la cola se escribió antes que el mensaje de este turno: va
        # delante de él, no detrás como lo que trae el drain.
        self.taken = await self._history.take_waiting(
            self._agent_id,
            self._user_row_id,
            self._channel,
            self._chat_id,
            delivery=MessageDelivery.QUEUED,
        )
        # El mensaje del turno solo está en el historial si el turno sale de su fila.
        own = 1 if self._before_id > self._user_row_id and history else 0
        cut = len(history) - own
        return [*history[:cut], *self.taken, *history[cut:]]

    async def _load_with_queued(self, channel: str | None, chat_id: str | None) -> list[Message]:
        """El historial y, al final, los mensajes encolados que ningún turno llegó a leer.

        Van detrás de la respuesta anterior aunque su fila sea más vieja: el agente ve lo que
        ya contestó y después lo que le falta contestar. Sin ninguno (los retiraron) no hay
        turno: un mensaje viejo sin respuesta no se contesta ahora.
        """
        last = await self._history.last_row_id(
            self._agent_id, channel=self._channel, chat_id=self._chat_id
        )
        history = await self._history.load(
            self._agent_id, channel=channel, chat_id=chat_id, before_id=last + 1
        )
        self._user_row_id, queued = await self._history.load_user_messages_since(
            self._agent_id, last, channel=self._channel, chat_id=self._chat_id
        )
        self.taken = [m for m in queued if m.delivery is not None]
        return [*history, *queued] if self.taken else []

    async def load_state(self) -> ConversationState:
        return await self._history.load_state(
            self._agent_id, channel=self._channel, chat_id=self._chat_id
        )

    async def open_file(self, user_msg: Message | None) -> dict[str, Any]:
        """Persiste el user del turno ANTES de llamar al LLM y arma el drain.

        Si el provider tira (timeout, 4xx, 5xx) la pregunta del usuario queda
        guardada y el próximo turno la ve. En el flujo history-derived
        (``user_input=None``) el mensaje ya lo persistió ``record_user_message``:
        no hay doble persistencia; tampoco con ``user_row_id``, que es además el
        cursor. El cursor del drain es el rowid que devuelve
        ese append (baseline exacto); sin append (history-derived y ephemeral) cae
        a MAX(id) del scope. Por rowid, no por conteo: inmune a la ventana
        ``max_messages`` y al coalesce (``in-flight-message-injection``). Race
        residual aceptado (uso doméstico): un mensaje que aterrice entre el load
        del historial y esta línea entra recién en el próximo turno.
        """
        history_cursor = self._user_row_id
        if history_cursor is None and not self._ephemeral and user_msg is not None:
            history_cursor = await self._history.append(
                self._agent_id, user_msg, channel=self._channel, chat_id=self._chat_id
            )
            self._own_row = history_cursor
        if history_cursor is None:
            history_cursor = await self._history.last_row_id(
                self._agent_id, channel=self._channel, chat_id=self._chat_id
            )
        if self.persists:
            self.taken.extend(
                await self._history.take_waiting(
                    self._agent_id, history_cursor or 0, self._channel, self._chat_id
                )
            )
        return {
            "history_store": self._history,
            "scope": (self._agent_id, self._channel, self._chat_id),
            "history_cursor": history_cursor,
        }

    async def discard_input(self) -> None:
        if self._own_row is not None:
            await self._history.delete_message(self._agent_id, self._own_row)
            self._own_row = None

    async def register(self, msg: Message) -> None:
        await self._history.append(
            self._agent_id, msg, channel=self._channel, chat_id=self._chat_id
        )

    async def record_trace(self, msg: Message) -> None:
        await self._uc._append_trace(
            self._agent_id, msg, channel=self._channel, chat_id=self._chat_id
        )

    async def save_state(self, status: ConversationState) -> None:
        await self._history.save_state(
            self._agent_id, status, channel=self._channel, chat_id=self._chat_id
        )


class _InflightThatRecords:
    """Drena la cola del canal y anota lo drenado en los mensajes nuevos del turno.

    Así el cliente recibe el mensaje en vuelo en la posición en que el LLM lo vio.
    """

    def __init__(self, source: IInflightSource, new: list[Message]) -> None:
        self._source = source
        self._new = new

    async def pending(self) -> list[Message]:
        drained = await self._source.pending()
        self._new.extend(drained)
        return drained


class _InjectedHistory:
    """Historial que manda el cliente: se recorta, se normaliza y nunca toca history.db."""

    persists = True

    def __init__(
        self,
        uc: RunAgentUseCase,
        history: Sequence[Message],
        status: ConversationState | None,
        inflight: IInflightSource | None,
    ) -> None:
        self._uc = uc
        self._history = history
        self._state = status or ConversationState()
        self._inflight = inflight
        self.new: list[Message] = []
        self.taken: list[Message] = []
        self.final_state: ConversationState = self._state

    async def load(self) -> list[Message]:
        # Misma regla que el load SQL: ventana por conversación y después
        # normalización de grupos protocolares (un grupo roto es un 400).
        window = window_per_conversation(self._history, self._uc._settings.history_max_messages)
        return normalize_protocol_groups(window)

    async def load_state(self) -> ConversationState:
        return self._state

    async def open_file(self, user_msg: Message | None) -> dict[str, Any]:
        if user_msg is not None:
            self.new.append(user_msg)
        inflight = (
            _InflightThatRecords(self._inflight, self.new) if self._inflight is not None else None
        )
        return {"history_store": None, "inflight": inflight}

    async def discard_input(self) -> None:
        """Nada que quitar: si el turno falla, ``new`` no sale de acá."""

    async def register(self, msg: Message) -> None:
        self.new.append(msg)

    async def record_trace(self, msg: Message) -> None:
        trimmed = self._uc._truncate_tool_result(msg, with_file=False)
        self.new.append(trimmed[0] if trimmed is not None else msg)

    async def save_state(self, status: ConversationState) -> None:
        self.final_state = status


@dataclass
class InspectResult:
    """
    Resultado del pipeline de inspect (sin LLM).

    selected_skill_scores / selected_tool_scores: pares (id o nombre, similitud coseno)
    solo cuando el RAG correspondiente estuvo activo; si no, listas vacías.
    """

    user_input: str
    memory_digest: str
    all_skills: list[Skill]
    selected_skills: list[Skill]
    skills_routing_active: bool
    selected_skill_scores: list[tuple[str, float]]
    all_tool_schemas: list[dict]
    selected_tool_schemas: list[dict]
    tools_routing_active: bool
    selected_tool_scores: list[tuple[str, float]]
    system_prompt: str


_INSTRUCTIONS_PREAMBLE = (
    "## Instructions for this conversation\n\n"
    "Set by a person for this conversation only. If they conflict with your own notes about "
    "the person or the group, these take precedence."
)


class RunAgentUseCase:
    def __init__(
        self,
        llm: ILLMProvider,
        memory: IMemoryRepository,
        embedder: IEmbeddingProvider,
        skills: ISkillRepository,
        history: IHistoryStore,
        tools: IToolExecutor,
        settings: RunAgentSettings,
        knowledge_orchestrator: IKnowledgeRetriever | None = None,
        background_queue: IBackgroundDelegationQueue | None = None,
        scope_registry: IScopeRegistry | None = None,
        tracer: ITurnTracer | None = None,
    ) -> None:
        self._llm = llm
        self._memory = memory
        self._embedder = embedder
        self._skills = skills
        self._history = history
        self._tools = tools
        self._settings = settings
        # IKnowledgeRetriever — None si no hay fuentes configuradas
        self._knowledge_orchestrator = knowledge_orchestrator
        # IBackgroundDelegationQueue — None hasta que el ensamblador lo wiree.
        # Cuando está set, execute() inyecta una sección con el snapshot de
        # delegaciones in-flight en cada turno (REQ-BGD-7).
        self._background_queue = background_queue
        # IScopeRegistry — kill-switch (/stop): el tool loop consulta el flag de
        # cancelación del scope en sus checkpoints. None → sin kill-switch
        # (tests que construyen el use case directo).
        self._scope_registry = scope_registry
        # ITurnTracer — trazas del modo debug. Null por default: costo cero.
        self._tracer: ITurnTracer = tracer or NullTurnTracer()
        # Secciones fijas del agente, puestas UNA vez por el ensamblador (discovery de
        # delegación). Las de un turno entran por ``execute(extra_sections=...)``.
        self._extra_system_sections: list[str] = []

    def set_background_queue(self, queue: IBackgroundDelegationQueue | None) -> None:
        """Inyecta la cola de background-delegation tras la construcción del use case.

        Se llama desde el ensamblador (``_wire_delegation``) cuando el harness ya tiene
        construido el ``BackgroundDelegationQueueAdapter``. Encapsulación limpia
        del two-phase init: el use case se construye sin queue, y la recibe
        cuando todos los containers existen.
        """
        self._background_queue = queue

    def get_agent_info(self) -> AgentInfoDTO:
        """Retorna información pública del agente sin exponer _cfg."""
        return AgentInfoDTO(
            id=self._settings.agent_id,
            name=self._settings.name,
            description=self._settings.description,
        )

    def set_extra_system_sections(self, sections: list[str]) -> None:
        """
        Fija las secciones del system prompt que valen para TODOS los turnos del agente.

        Solo la llama el ensamblador (``_wire_delegation``, sección de discovery). Un canal
        NUNCA: el use case lo comparten todos los canales y turnos simultáneos del agente,
        y reemplaza la lista. Lo propio de un turno va en ``execute(extra_sections=...)``.
        """
        self._extra_system_sections = list(sections)

    async def _instructions_section(self, channel: str, chat_id: str) -> str:
        """La sección con las instrucciones de la conversación, o ``""``.

        Vale para TODO turno de ese scope, sea cual sea el canal: el del usuario, un
        recordatorio que vuelve a la conversación o un ``[bg-N]``. Una lectura que falla no
        tumba el turno: se loguea y el turno sigue sin ellas.
        """
        if not channel or not chat_id:
            return ""
        try:
            text = await self._history.load_instructions(
                self._settings.agent_id, IdentityScope(channel, chat_id)
            )
        except Exception as exc:  # noqa: BLE001 — sin instrucciones, pero con respuesta
            logger.warning(
                "No se pudieron leer las instrucciones de %s:%s (%s)",
                channel,
                chat_id,
                type(exc).__name__,
            )
            return ""
        if not text:
            return ""
        return f"{_INSTRUCTIONS_PREAMBLE}\n\n{text}"

    def _snapshot_sender(
        self, ctx: ChannelContext | None
    ) -> tuple[str | None, str | None, str | None, str | None]:
        """Devuelve ``(sender_name, username, first_name, last_name)`` del turno.

        El ``ChannelContext`` puede ser ``None`` (canal que no lo pasa, ej: scheduler
        triggers que invocan ``execute`` sin pasar por un adapter inbound), y
        cualquiera de los 4 campos puede ser ``None`` (usuario sin ``@username``,
        canal sin first_name, grupos donde no hay un único sender, etc.). En todos
        esos casos las variables ``{{CHANNEL.*}}`` correspondientes quedan literales
        en el system prompt — mismo criterio que ``{{WORKSPACE}}``.
        """
        if ctx is None:
            return (None, None, None, None)
        return (ctx.sender_name, ctx.username, ctx.first_name, ctx.last_name)

    def _read_user_context(self, ctx: ChannelContext | None, key: IdentityScope | None) -> str:
        """Lee las instrucciones del canal y la memoria caliente del interlocutor.

        Concatena dos capas, ambas de la carpeta del agente (la que falte se omite):

          1. ``channels/{channel_type}.md`` — instrucciones del operador para el tipo
             de canal del turno (ej: "no uses tablas markdown en Telegram"). Solo con
             ``ChannelContext``: un turno sin canal (un trigger del scheduler) no
             tiene tipo de canal.
          2. ``hot.md`` de la carpeta de entidad de ``key`` — la identidad del turno,
             la MISMA clave que el digest: ``people/<slug>/`` para un usuario,
             ``groups/<canal>/<chat>/`` para un grupo. Es la ruta que expone
             ``{{MEMORY.HOT_FILE}}``: el agente lee del mismo fichero donde escribe,
             sea cual sea el canal por el que llegue la persona.

        Las dos rutas salen de ``inaki/kernel/domain/entity_paths.py`` (descarta
        componentes vacíos o con separadores). Ningún fichero presente → ``""``.
        """
        agent_dir = self._settings.memory.agent_dir
        paths = (
            channel_instructions_path(agent_dir, ctx.channel_type if ctx else None),
            hot_file_path(agent_dir, key),
        )
        parts: list[str] = []
        for path in paths:
            if path is None:
                continue
            try:
                parts.append(path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError):
                continue
        joined = "\n\n".join(part for part in parts if part.strip())
        return expand_includes(joined, self._settings.include_base_dir)

    def _read_digest(self, key: IdentityScope) -> str:
        """
        Lee el digest de la entidad ``key`` de ESTE agente (su carpeta de entidad).
        Retorna ``''`` si no tiene carpeta, si no existe o si falla la lectura.
        """
        path = self._settings.memory.digest_file(key)
        if path is None:
            return ""
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            logger.debug("Digest no encontrado en %s — primera vez o sin consolidate", path)
            return ""
        except UnicodeDecodeError as exc:
            logger.warning("Digest %s con encoding inválido, ignorando: %s", path, exc)
            return ""
        except OSError as exc:
            logger.warning("No se pudo leer el digest %s: %s", path, exc)
            return ""

    async def execute(
        self,
        user_input: str | None = None,
        tools_override: list[dict] | None = None,
        intermediate_sink: IIntermediateSink | None = None,
        ctx: ChannelContext | None = None,
        channel: str | None = None,
        chat_id: str | None = None,
        ephemeral: bool = False,
        skip_marker: str | None = None,
        is_operator: bool = False,
        query: str | None = None,
        skip_routing: bool = False,
        identity: IdentityScope | None = None,
        origin: MessageOrigin | None = None,
        user_row_id: int | None = None,
        take_queued: bool = False,
        discard_input_on_failure: bool = False,
        extra_sections: Sequence[str] = (),
    ) -> str:
        """Ejecuta un turno del agente.

        Args:
            user_input: mensaje del usuario para este turno. Si es ``None``, se
                asume que el caller pre-persistió uno o varios mensajes vía
                ``record_user_message`` y la "query" del turno se deriva del
                trailing batch de ``role=user`` en el historial. Modo usado por
                el flush de buffer de grupo.
            tools_override: si se provee, fuerza ese conjunto de tool schemas
                y bypasea la selección RAG de tools. La selección RAG de skills
                sigue activa. Usado por triggers ``agent_send`` del scheduler
                para restringir qué tools puede usar el agente en ese turno.
            intermediate_sink: si se provee, recibe los bloques de texto
                emitidos por el LLM junto con tool_calls (mensajes intermedios
                tipo "ok, voy a buscar..."). El mensaje FINAL del turno NO pasa
                por el sink — se retorna por el return. Default ``None`` → no
                se emiten intermedios (backwards-compat).
            ctx: ``ChannelContext`` del turno (identidad del sender + canal de
                origen). Viaja con la llamada — NO hay estado compartido entre
                turnos: durante el turno se publica en un ``contextvars.ContextVar``
                que las tools leen vía ``turn_context.get_channel_context()``.
                ``None`` para paths sin conversación (scheduler triggers, tests).
            channel: scope de historial del turno (ej: ``"telegram"``, ``"cli"``).
                ``None`` (default) deriva de ``ctx.channel_type`` (o ``""`` sin
                ctx). Pasar ``""`` explícito fuerza el scope legacy aunque haya
                ctx — usado por el admin REST hasta que se decida la semántica
                de scope de esa superficie.
            chat_id: identificador del chat dentro del scope. ``None`` (default)
                deriva de ``ctx.chat_id`` (o ``""``). Mismas reglas que ``channel``.
            ephemeral: si True, carga el historial para contexto pero NO persiste
                el turno ni actualiza el estado sticky. Usado por ``--task``.
                Solo aplica cuando ``user_input`` es provisto.
            skip_marker: si este string aparece en CUALQUIER parte de la respuesta
                del LLM (comparación case-insensitive), NO se persiste el turno
                (ni user_msg ni assistant ni state). Útil para markers como
                ``__SKIP__`` que indican "no aportar nada en este turno" en flujos
                broadcast/autonomous. La detección es tolerante a propósito: los
                LLMs no siempre cumplen "respondé EXACTAMENTE con __SKIP__" y
                suelen agregar pre/post-amble — antes era estricto y dejaba pasar
                el marker al chat. Default ``None`` → siempre se persiste.
            origin: quién generó ``user_input`` cuando no lo escribió la persona
                (``MessageOrigin.SCHEDULER``, ``MessageOrigin.BACKGROUND``). Se guarda
                con el mensaje: el LLM lo sigue viendo como contexto y cada canal decide
                si lo muestra. ``None`` (default) = lo escribió el usuario.
            es_operador: veredicto del CANAL: este turno lo pidió el operador (p. ej.
                Telegram privado con el usuario entre los operadores del canal, o la admin
                key en REST). Habilita las tools que declaran ``requires_operator``.
                Es un kwarg y no un campo de ``ChannelContext`` a propósito: el
                contexto se publica en un ContextVar que la delegación sync hereda,
                y el hijo no puede heredar el privilegio. Default ``False`` (falla
                cerrado) en todo camino sin canal: scheduler, delegación, one-shot.
            query: solo en modo history-derived (``user_input=None``): texto para el
                embedding y el routing del turno en lugar del trailing batch entero.
                Lo usa el flush de grupo cuando el batch acumula mensajes persistidos
                SIN turno (modo ``mention``/``listen``): todo eso es contexto, pero la
                consulta es solo lo que se le dirigió al agente. El trailing batch
                sigue siendo la condición para correr: sin él, el turno se aborta
                igual. Ignorado si hay ``user_input``.
            skip_routing: el input de este turno NO es intención del usuario sino un
                RESULTADO (el ``[bg-N]`` de una delegación, un aviso del sistema):
                no se embebe ni se hace pre-fetch de knowledge; el turno ve las tools
                y skills sticky del estado previo más ``tools.pinned``, sin tocar sus
                TTL (mismo camino que el bypass por input corto). El page-in sigue
                disponible. Lo que NO cambia: el re-routing de mensajes drenados
                in-flight, que sí son usuario. Default ``False``.
            identidad: identidad del turno (``("user", slug)`` para un usuario vinculado).
                Si se informa, se guarda como identidad de la conversación
                ``(channel, chat_id)``; si es ``None`` se lee la guardada (scheduler,
                ``[bg-N]``) y, sin ninguna, la identidad es la propia conversación.
            user_row_id: la fila del mensaje que dispara el turno, que el caller YA guardó. El
                historial del turno llega hasta ella y el drain in-flight recoge lo posterior:
                lo que se escriba en la conversación entre guardar y correr (otro mensaje, la
                respuesta de un comando) ni se pierde ni deja el turno sin pregunta. Con
                ``user_input``, es la fila de ese texto y no se vuelve a guardar; sin él, el
                trailing batch termina en ella.
            take_queued: el turno responde a los mensajes ``encolado`` que el turno anterior no
                llegó a leer (sin ``user_input`` ni ``user_row_id``). Sin ninguno, no corre.
            discard_input_on_failure: si el turno lanza, ``user_input`` NO queda en el
                historial. Para el caller que va a repetir el turno con el mismo texto: sin
                esto cada intento deja otra copia. Exige ``skip_marker``: solo en esos turnos
                el rastro se escribe al final, y quitar el user no deja nada huérfano.
            extra_sections: secciones del system prompt SOLO de este turno (contexto de
                broadcast, regla del modo autónomo). Van detrás de las fijas del agente.
        """
        # Una sola fuente de verdad: con ctx presente, el scope (channel, chat_id)
        # se deriva de él salvo override explícito del caller.
        effective_channel = channel if channel is not None else (ctx.channel_type if ctx else "")
        effective_chat_id = chat_id if chat_id is not None else ((ctx.chat_id or "") if ctx else "")

        # Publicar el contexto del turno para las tools (scheduler, faces, telegram).
        # Set incondicional — también con ctx=None — para que un execute()
        # anidado (delegación sync) no herede el contexto del turno padre.
        token = set_current_channel_context(ctx)
        try:
            # Dentro del try: resolver la identidad toca history.db, y si falla el
            # contexto del canal se restaura igual.
            identity = await self._resolve_identity(effective_channel, effective_chat_id, identity)
            # El scope va aparte: un turno sin remitente (``[bg-N]``, ``agent_send``)
            # tiene ctx=None pero sí conversación, y ``delegate`` la necesita para
            # devolverle el resultado (FIX bg-scope-del-turno).
            token_scope = set_current_turn_scope(
                TurnScope(effective_channel, effective_chat_id, identity)
            )
            try:
                # Con el scope ya puesto: qué tools trae el turno depende de quién habla.
                async with self._tools.open_turn():
                    return await self._execute_turn(
                        user_input=user_input,
                        tools_override=tools_override,
                        intermediate_sink=intermediate_sink,
                        ctx=ctx,
                        channel=effective_channel,
                        chat_id=effective_chat_id,
                        ephemeral=ephemeral,
                        skip_marker=skip_marker,
                        is_operator=is_operator,
                        query=query,
                        skip_routing=skip_routing,
                        identity=identity,
                        origin=origin,
                        user_row_id=user_row_id,
                        take_queued=take_queued,
                        discard_input_on_failure=discard_input_on_failure,
                        extra_sections=extra_sections,
                    )
            finally:
                reset_current_turn_scope(token_scope)
        finally:
            reset_current_channel_context(token)

    async def _resolve_identity(
        self, channel: str, chat_id: str, identity: IdentityScope | None
    ) -> IdentityScope | None:
        """Guarda la identidad informada o lee la de la conversación.

        Con identidad explícita la persiste (upsert) como identidad de la conversación
        ``(channel, chat_id)``; sin ella devuelve la guardada o ``None`` (= la propia
        conversación, ver ``TurnScope.identity_key``).
        """
        agent_id = self._settings.agent_id
        if identity is not None:
            await self._history.save_identity(agent_id, IdentityScope(channel, chat_id), identity)
            return identity
        return await self._history.load_identity(agent_id, channel, chat_id)

    async def execute_injected(
        self,
        *,
        history: Sequence[Message],
        status: ConversationState | None,
        user_input: str,
        ctx: ChannelContext | None,
        channel: str,
        chat_id: str,
        identity: IdentityScope | None,
        intermediate_sink: IIntermediateSink | None = None,
        is_operator: bool = False,
        inflight: IInflightSource | None = None,
        tracer: ITurnTracer | None = None,
    ) -> InjectedTurn:
        """Turno con el historial que manda el cliente; nunca toca ``history.db``.

        Es el turno efímero del canal gateway: el historial vive en el dispositivo.
        Corre el MISMO ``_execute_turn`` que ``execute`` (digest, routing, knowledge,
        tool loop) con otra fuente de historia:

        - ``historial`` entra con la ventana por conversación
          (``history_max_messages``) y normalizado (grupos protocolares sanos);
        - ``estado`` es el sticky state que devolvió el turno anterior;
        - ``inflight`` es la cola en memoria donde el canal deja los mensajes que
          llegan mientras el turno corre (nunca ``record_user_message``);
        - ``identidad`` es explícita y NO se guarda en ``conversation_identity``;
        - ``tracer`` permite al canal pasar uno que no registre contenido;
        - corre ``without_trace``: el kernel rechaza al ejecutar lo que deja rastro fuera
          de la conversación (escribir memoria, agendar, delegar en background).

        Devuelve la respuesta, los mensajes nuevos del turno (con los tool results
        recortados como en una persistente, sin prometer un ``tool_output``) y el
        estado sticky resultante.
        """
        source = _InjectedHistory(self, history, status, inflight)
        token = set_current_channel_context(ctx)
        try:
            token_scope = set_current_turn_scope(TurnScope(channel, chat_id, identity))
            try:
                async with self._tools.open_turn():
                    response = await self._execute_turn(
                        user_input=user_input,
                        tools_override=None,
                        intermediate_sink=intermediate_sink,
                        ctx=ctx,
                        channel=channel,
                        chat_id=chat_id,
                        ephemeral=False,
                        skip_marker=None,
                        is_operator=is_operator,
                        identity=identity,
                        source=source,
                        tracer=tracer,
                        # Nada de lo dicho deja huella: el kernel rechaza escribir
                        # memoria, agendar y delegar en background (spec S5).
                        without_trace=True,
                    )
            finally:
                reset_current_turn_scope(token_scope)
        finally:
            reset_current_channel_context(token)
        return InjectedTurn(response=response, new_messages=source.new, status=source.final_state)

    async def _execute_turn(
        self,
        user_input: str | None,
        tools_override: list[dict] | None,
        intermediate_sink: IIntermediateSink | None,
        ctx: ChannelContext | None,
        channel: str,
        chat_id: str,
        ephemeral: bool,
        skip_marker: str | None,
        is_operator: bool = False,
        query: str | None = None,
        skip_routing: bool = False,
        identity: IdentityScope | None = None,
        origin: MessageOrigin | None = None,
        user_row_id: int | None = None,
        take_queued: bool = False,
        discard_input_on_failure: bool = False,
        extra_sections: Sequence[str] = (),
        source: _HistorySource | None = None,
        tracer: ITurnTracer | None = None,
        without_trace: bool = False,
    ) -> str:
        """Cuerpo del turno. ``channel``/``chat_id`` llegan ya normalizados por ``execute``.

        Orquestador puro: encadena las fases de ``_turn_pipeline`` (routing,
        knowledge, ensamblado de mensajes) y el ``run_tool_loop``, reteniendo
        acá solo lo que toca estado del use case (historial, persistencia,
        sticky state, debug de foto).
        """
        agent_id = self._settings.agent_id
        injected = source is not None
        if source is None:
            before_id = user_row_id
            if user_row_id is not None and user_input is None:
                before_id = user_row_id + 1  # history-derived: la fila es parte del historial
            source = _PersistedHistory(
                self,
                agent_id,
                channel,
                chat_id,
                ephemeral,
                user_row_id,
                before_id,
                take_queued,
            )
        turn = (tracer or self._tracer).bind(
            agent_id=agent_id, turn_id=uuid.uuid4().hex[:12], channel=channel, chat_id=chat_id
        )
        turn.trace(
            "turn.start",
            user_input=user_input,
            ephemeral=ephemeral,
            skip_marker=skip_marker,
            is_operator=is_operator,
        )

        # Primero las fijas del agente, después las de este turno. Copia: abajo se le agregan más.
        extra_sections_snapshot = [*self._extra_system_sections, *extra_sections]

        # REQ-BGD-7: inyectar sección de delegaciones in-flight si la queue está
        # wired y hay tasks pendientes para este agente. snapshot_inflight() es
        # sync — no await — y el adapter ya purgó las completadas tras dispatch.
        if self._background_queue is not None:
            inflight_snap = self._background_queue.snapshot_inflight(agent_id)
            if inflight_snap:
                extra_sections_snapshot.append(render_in_flight_section(inflight_snap))

        # Sección estática que le explica al LLM cómo interpretar mensajes
        # role=user que aparezcan en medio del tool loop (in-flight-message-injection).
        # Siempre presente: si nunca aparece un mensaje mid-loop, el LLM
        # ignora la guidance sin costo. ~100 palabras.
        extra_sections_snapshot.append(INFLIGHT_CLARIFICATIONS_SECTION)

        # Sección estática con la gramática de attachments (@photo/@audio/...).
        # Mismo criterio que la de in-flight: siempre presente, costo fijo bajo,
        # y sin ella el LLM no sabría que el path local del bloque es accionable.
        extra_sections_snapshot.append(ATTACHMENTS_SECTION)

        # Instrucciones propias de esta conversación. Van al final: son lo más específico
        # del prompt. Un turno inyectado no tiene: nunca toca ``history.db``.
        if not injected:
            instructions_section = await self._instructions_section(channel, chat_id)
            if instructions_section:
                extra_sections_snapshot.append(instructions_section)

        history = await source.load()
        # Ya figuran como leídos: se avisa ahora, aunque el turno falle antes de llegar al LLM.
        await _announce_taken(source, intermediate_sink)

        # Modo "history-derived": el caller ya persistió los mensajes vía
        # ``record_user_message``. La query para embedding/routing se deriva del
        # trailing batch de role=user del historial.
        if user_input is not None:
            query = user_input
        else:
            trailing = extract_trailing_user_batch(history)
            if not trailing:
                logger.warning(
                    "execute() llamado sin user_input pero el historial no tiene "
                    "trailing role=user (agent=%s, channel=%s, chat_id=%s) — abortando turno",
                    agent_id,
                    channel,
                    chat_id,
                )
                return ""
            # La query explícita acota el routing a lo dirigido al agente; el resto
            # del batch entra igual al LLM como historial.
            query = query or trailing

        key = identity or IdentityScope(channel, chat_id)
        digest_text = self._read_digest(key)
        prev_state = await source.load_state()

        routing = await run_semantic_routing(
            query=query,
            tools_override=tools_override,
            prev_state=prev_state,
            settings=self._settings,
            embedder=self._embedder,
            skills=self._skills,
            tools=self._tools,
            skip_routing=skip_routing,
        )
        turn.trace(
            "turn.routing",
            bypass=routing.routing_bypass,
            tools=[s.get("function", {}).get("name", "") for s in routing.tool_schemas],
            skills=[s.name for s in routing.retrieved_skills],
        )
        knowledge_chunks, _ = await prefetch_knowledge(
            routing_bypass=routing.routing_bypass,
            orchestrator=self._knowledge_orchestrator,
            embedder=self._embedder,
            query=query,
            query_vec=routing.query_vec,
            agent_id=agent_id,
        )

        user_context = self._read_user_context(ctx, key)
        sender_name, sender_username, sender_first_name, sender_last_name = self._snapshot_sender(
            ctx
        )
        context = AgentContext(
            agent_id=agent_id,
            user_context=user_context,
            memory_digest=digest_text,
            skills=routing.retrieved_skills,
            timezone=self._settings.user_timezone,
            workspace_root=self._settings.workspace_root or None,
            channel=channel or None,
            chat_id=chat_id or None,
            context_id=_context_id(ctx, identity),
            hot_file=_hot_file(self._settings.memory.agent_dir, key),
            sender_name=sender_name,
            sender_username=sender_username,
            sender_first_name=sender_first_name,
            sender_last_name=sender_last_name,
            knowledge_chunks=knowledge_chunks,
        )
        system_prompt = context.build_system_prompt(
            expand_includes(self._settings.system_prompt, self._settings.include_base_dir),
            extra_sections=extra_sections_snapshot or None,
        )

        user_msg, messages = assemble_turn_messages(
            history=history,
            user_input=user_input,
            channel=channel,
            timestamp_channels=self._settings.timestamp_channels,
            origin=origin,
        )

        turn.trace(
            "turn.prompt",
            system_prompt=system_prompt,
            knowledge_chunks=len(knowledge_chunks),
            messages=[{"role": m.role.value, "content": m.content} for m in messages],
        )

        drain_kwargs = await source.open_file(user_msg)
        await _announce_taken(source, intermediate_sink)

        # incremental-persist: la persistencia del rastro del turno (narración +
        # tool calls) puede ocurrir EN CALIENTE, mensaje a mensaje, o en batch al
        # final. La decisión se toma AL INICIO por capacidad de skip: un turno
        # con skip_marker puede terminar en __SKIP__ (autónomo: grupos,
        # scheduler, bg-results) y su persistencia depende del desenlace → batch
        # legacy. Un turno conversacional (skip_marker=None) JAMÁS skipea →
        # persistir en caliente: el historial refleja el turno en vivo, un
        # crash/restart del daemon no borra minutos de trabajo ya narrado, y
        # los mensajes in-flight del usuario quedan intercalados en su orden
        # real (la normalización de grupos del store los reubica al cargar).
        incremental = source.persists and skip_marker is None

        # Narración en vivo (texto que acompaña tool_calls): con el flag
        # persist-tool-calls activo viaja dentro del content del assistant del
        # trace (persistir el sink ADEMÁS duplicaría); sin flag, el sink es la
        # única fuente — incremental persiste cada emit, legacy acumula para el
        # batch post-loop. None cuando no hay sink (nadie recibió nada).
        recording_sink: RecordingIntermediateSink | None = None
        loop_sink: IIntermediateSink | None = intermediate_sink
        if intermediate_sink is not None and not self._settings.persist_tool_calls:
            if incremental:

                async def _persist_narration(block: str) -> None:
                    await source.register(Message(role=Role.ASSISTANT, content=block))

                loop_sink = PersistingIntermediateSink(intermediate_sink, _persist_narration)
            else:
                recording_sink = RecordingIntermediateSink(intermediate_sink)
                loop_sink = recording_sink

        # persist-tool-calls: rastro protocolar (assistant+tool_calls ↔ tool
        # results). Incremental → callback que persiste cada mensaje al
        # generarse (truncado); legacy → acumulador que el post-loop persiste
        # en batch. Somos dueños de la lista, así que queda completa aun si el
        # turno corta por ToolLoopMaxIterationsError.
        tool_trace: list[Message] | None = None
        persist_trace: Callable[[Message], Awaitable[None]] | None = None
        if self._settings.persist_tool_calls:
            if incremental:

                async def _persist_trace_msg(msg: Message) -> None:
                    await source.record_trace(msg)

                persist_trace = _persist_trace_msg
            else:
                tool_trace = []

        # Re-routing de tools sobre lo drenado in-flight: el semantic routing de
        # arriba corrió UNA vez, con la query del PRIMER mensaje. Si el mensaje
        # que el usuario mete a mitad del loop cambia de tema, las tools visibles
        # siguen siendo las del tema viejo. Acá va la POLÍTICA (qué amerita
        # re-rutear); el loop solo une el resultado al set visible.
        #
        # Alcance deliberado: SOLO tools. Skills y knowledge chunks viven en el
        # system prompt, que se arma una vez por turno — recalcularlos obligaría
        # a reconstruirlo entre iteraciones e invalidaría el prompt caching del
        # provider. Es otra feature, no un olvido.
        async def _reroute_tools_for_drain(text: str) -> list[dict]:
            if tools_override is not None:
                # El override es autoridad del caller (scheduler), igual que en
                # el page-in: no se lo pisamos con RAG.
                return []
            if len(self._tools.get_schemas()) <= self._settings.tools_min_tools:
                return []  # routing inactivo: el LLM ya ve todas las tools
            if should_bypass_routing_for_short_input(
                user_input=text,
                min_words_threshold=self._settings.min_words_threshold,
                prev_state=prev_state,
            ):
                return []  # un "para" o un "dale" no amerita gastar un embedding
            query_vec = await self._embedder.embed_query(text)
            return without_unavailable(
                await self._tools.get_schemas_relevant(
                    query_vec,
                    top_k=self._settings.tools_top_k,
                    min_score=self._settings.tools_min_score,
                ),
                routing.unavailable_tools,
            )

        try:
            response = await run_tool_loop(
                llm=self._llm,
                tools=self._tools,
                messages=messages,
                system_prompt=system_prompt,
                tool_schemas=routing.tool_schemas,
                max_iterations=self._settings.tool_call_max_iterations,
                circuit_breaker_threshold=self._settings.circuit_breaker_threshold,
                agent_id=self._settings.agent_id,
                intermediate_sink=loop_sink,
                request_delay_seconds=self._settings.request_delay_seconds,
                # in-flight-message-injection: la fuente decide de dónde drena el
                # loop — history.db con cursor por rowid (persistente) o la cola
                # en memoria del canal (inyectado).
                **drain_kwargs,
                tool_trace=tool_trace,
                # tool-page-in: el agente principal puede paginar cualquier tool
                # de su registry si el LLM la llama sin que el routing la haya
                # hecho visible. Con `tools_override` (scheduler) se desactiva —
                # el override es autoridad del caller, igual que en el pinning.
                # El one-shot (subagentes) tampoco lo pasa: su sandbox
                # (tools.allowed + exclusión de delegate) debe valer.
                # Lo que no sirve en este turno tampoco entra por page-in: la llamada se
                # ejecuta igual (y la tool la rechaza), pero su schema no se muestra.
                page_in_schemas=(
                    without_unavailable(self._tools.get_schemas(), routing.unavailable_tools)
                    if tools_override is None
                    else None
                ),
                # kill-switch (/stop): el loop chequea la cancelación del scope
                # en cada checkpoint y aborta mecánicamente con un wrap-up.
                scope_registry=self._scope_registry,
                # incremental-persist: callback en caliente (solo turnos que no
                # pueden skipear); None → el batch post-loop sigue a cargo.
                persist_message=persist_trace,
                # in-flight re-routing: el techo son `tools_top_k` schemas extra
                # en todo el turno — el set visible no puede crecer sin límite
                # sin degradar la selección del LLM.
                reroute_tools=_reroute_tools_for_drain,
                reroute_max_extra_tools=self._settings.tools_top_k,
                tracer=turn,
                operator_turn=is_operator,
                without_trace=without_trace,
            )
        except ToolLoopMaxIterationsError as e:
            response = e.last_response or (
                "No pude completar la tarea: se alcanzó el límite de "
                "iteraciones de tools sin obtener una respuesta final."
            )
        except Exception:
            # Con persistencia en caliente ya hay rastro del turno detrás del user: se queda.
            if discard_input_on_failure and not incremental:
                try:
                    await source.discard_input()
                except Exception as exc:  # noqa: BLE001 — manda el error del turno
                    logger.error(
                        "No se pudo quitar del historial el mensaje de un turno fallido "
                        "(agent=%s): %s; el reintento lo va a duplicar",
                        agent_id,
                        type(exc).__name__,
                    )
            raise

        # Detección tolerante del skip_marker (ver inaki.shared.skip_marker): si el
        # marcador aparece en cualquier parte de la respuesta, descartamos persistencia.
        skip_persist = is_skip_response(response, skip_marker)

        if source.persists and not skip_persist:
            # Persistimos los intermedios ANTES que la respuesta final: mismo
            # orden en que el usuario los recibió en el canal. Mismo guard que
            # la respuesta final (ephemeral/skip_persist) — un turno de prueba
            # o que termina en __SKIP__ tampoco deja intermedios huérfanos.
            if tool_trace is not None:
                # persist-tool-calls activo: el rastro estructurado (assistant+tool_calls
                # ↔ tool results) YA lleva la narración en el content del assistant, así
                # que persistimos ESTE trace y NO además recording_sink.messages (sería
                # duplicar la misma narración). Los tool results se truncan al persistir.
                for msg in tool_trace:
                    await source.record_trace(msg)
            elif recording_sink is not None:
                for block in recording_sink.messages:
                    await source.register(Message(role=Role.ASSISTANT, content=block))
            if routing.state_dirty:
                await source.save_state(
                    ConversationState(
                        sticky_skills=routing.new_sticky_skills,
                        sticky_tools=routing.new_sticky_tools,
                    )
                )
            await source.register(Message(role=Role.ASSISTANT, content=response))

        turn.trace("turn.end", response=response, skip_persist=skip_persist)
        return response

    async def _append_trace(
        self, agent_id: str, message: Message, *, channel: str, chat_id: str
    ) -> None:
        """Persiste un mensaje del rastro protocolar (persist-tool-calls).

        Un tool result más largo que ``persist_tool_result_max_chars`` se guarda
        truncado CABEZA + COLA (el final es donde suelen estar el exit code, el
        JSON de estado o el resumen) y su output completo viaja a la MISMA fila
        como ``ToolOutputArchive``: el marcador del medio le dice al LLM con qué
        ``ref`` recuperarlo vía la tool ``tool_output``. El turno en curso ya vio
        el result completo; solo la copia del historial se acota, para no inflar
        el contexto de turnos futuros con volcados grandes (web_search, RAG).
        ``persist_tool_result_max_chars <= 0`` desactiva la truncación.
        """
        truncated = self._truncate_tool_result(message)
        if truncated is None:
            await self._history.append(agent_id, message, channel=channel, chat_id=chat_id)
            return
        persisted, file_path = truncated
        await self._history.append(
            agent_id, persisted, channel=channel, chat_id=chat_id, full_output=file_path
        )

    def _truncate_tool_result(
        self, message: Message, *, with_file: bool = True
    ) -> tuple[Message, ToolOutputArchive] | None:
        """``(mensaje truncado, output completo)``, o ``None`` si no hay que truncar.

        Los mensajes que no son ``role=tool`` nunca se recortan (el assistant con
        tool_calls lleva narración valiosa).
        """
        max_chars = self._settings.persist_tool_result_max_chars
        content = message.content
        if message.role != Role.TOOL or max_chars <= 0 or len(content) <= max_chars:
            return None
        ref = uuid.uuid4().hex[:12]
        head = max_chars * _TRUNCATED_HEAD_RATIO // 100
        tail = max_chars - head
        omitted = len(content) - max_chars
        template = _TRUNCATED_MARKER if with_file else _TRUNCATED_MARKER_WITHOUT_FILE
        marker = template.format(omitted=omitted, total=len(content), ref=ref)
        truncated = content[:head] + marker + (content[-tail:] if tail else "")
        return (
            message.model_copy(update={"content": truncated}),
            ToolOutputArchive(ref=ref, content=content),
        )

    async def inspect(
        self,
        user_input: str,
        channel: str = "",
        chat_id: str = "",
    ) -> InspectResult:
        """
        Corre el pipeline RAG completo sin llamar al LLM ni persistir historial.
        Útil para debuggear qué ve el LLM en cada turno.

        ``channel``/``chat_id`` permiten inspeccionar el digest del scope
        correspondiente. Defaults vacíos → digest del scope ``default``. Como el turno,
        usa la identidad guardada de la conversación si la hay (solo lectura: inspect
        nunca guarda identidad).
        """
        identity = await self._history.load_identity(self._settings.agent_id, channel, chat_id)
        key = identity or IdentityScope(channel, chat_id)
        digest_text = self._read_digest(key)
        all_skills = await self._skills.list_all()
        all_schemas = self._tools.get_schemas()
        skills_routing_active = len(all_skills) > self._settings.skills_min_skills
        tools_routing_active = len(all_schemas) > self._settings.tools_min_tools
        retrieved_skills: list[Skill] = all_skills
        selected_schemas: list[dict] = all_schemas
        skill_scores: list[tuple[str, float]] = []
        tool_scores: list[tuple[str, float]] = []

        prev_state = await self._history.load_state(
            self._settings.agent_id, channel=channel, chat_id=chat_id
        )
        routing_bypass = should_bypass_routing_for_short_input(
            user_input=user_input,
            min_words_threshold=self._settings.min_words_threshold,
            prev_state=prev_state,
        )

        query_vec: list[float] | None = None

        if routing_bypass:
            # Refleja la realidad de execute(): selección heredada del sticky previo.
            if skills_routing_active and prev_state.sticky_skills:
                skills_by_id = {s.id: s for s in all_skills}
                retrieved_skills = [
                    skills_by_id[i] for i in prev_state.sticky_skills if i in skills_by_id
                ]
            if tools_routing_active and prev_state.sticky_tools:
                schemas_by_name = {sch["function"]["name"]: sch for sch in all_schemas}
                selected_schemas = [
                    schemas_by_name[n] for n in prev_state.sticky_tools if n in schemas_by_name
                ]
        elif skills_routing_active or tools_routing_active:
            query_vec = await self._embedder.embed_query(user_input)
            if skills_routing_active:
                scored_skills = await self._skills.retrieve_with_scores(
                    query_vec,
                    top_k=self._settings.skills_top_k,
                    min_score=self._settings.skills_min_score,
                )
                retrieved_skills = [s for s, _ in scored_skills]
                skill_scores = [(s.id, sc) for s, sc in scored_skills]
            if tools_routing_active:
                scored_tools = await self._tools.get_schemas_relevant_with_scores(
                    query_vec,
                    top_k=self._settings.tools_top_k,
                    min_score=self._settings.tools_min_score,
                )
                selected_schemas = [sch for sch, _ in scored_tools]
                tool_scores = [(sch["function"]["name"], sc) for sch, sc in scored_tools]

        # Pre-fetch de knowledge — misma fase que execute(): skip en bypass o
        # si pre-fetch está deshabilitado.
        knowledge_chunks, _ = await prefetch_knowledge(
            routing_bypass=routing_bypass,
            orchestrator=self._knowledge_orchestrator,
            embedder=self._embedder,
            query=user_input,
            query_vec=query_vec,
            agent_id=self._settings.agent_id,
        )

        inspect_ctx = current_channel_context()
        user_context = self._read_user_context(inspect_ctx, key)
        sender_name, sender_username, sender_first_name, sender_last_name = self._snapshot_sender(
            inspect_ctx
        )
        context = AgentContext(
            agent_id=self._settings.agent_id,
            user_context=user_context,
            memory_digest=digest_text,
            skills=retrieved_skills,
            timezone=self._settings.user_timezone,
            workspace_root=self._settings.workspace_root or None,
            channel=channel or None,
            chat_id=chat_id or None,
            context_id=_context_id(inspect_ctx, identity),
            hot_file=_hot_file(self._settings.memory.agent_dir, key),
            sender_name=sender_name,
            sender_username=sender_username,
            sender_first_name=sender_first_name,
            sender_last_name=sender_last_name,
            knowledge_chunks=knowledge_chunks,
        )
        system_prompt = context.build_system_prompt(
            expand_includes(self._settings.system_prompt, self._settings.include_base_dir)
        )

        return InspectResult(
            user_input=user_input,
            memory_digest=digest_text,
            all_skills=all_skills,
            selected_skills=retrieved_skills,
            skills_routing_active=skills_routing_active,
            selected_skill_scores=skill_scores,
            all_tool_schemas=all_schemas,
            selected_tool_schemas=selected_schemas,
            tools_routing_active=tools_routing_active,
            selected_tool_scores=tool_scores,
            system_prompt=system_prompt,
        )
