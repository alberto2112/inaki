"""
Fases del turno conversacional — helpers compartidos de ``RunAgentUseCase``.

Mismo contrato que ``_tool_loop.py``: funciones libres con dependencias
explícitas (ports, settings, VOs) — nada de ``self``. ``_execute_turn``
queda como orquestador que las encadena; cada fase es testeable aislada.

Fases:
  - ``run_semantic_routing`` — selección RAG de skills/tools + sticky TTL,
    con bypass para inputs cortos que heredan la selección previa.
  - ``prefetch_knowledge`` — retrieval de knowledge chunks pre-turno
    (compartida por ``execute()`` e ``inspect()``).
  - ``assemble_turn_messages`` — arma la lista de mensajes del LLM según el
    modo del turno (user_input directo vs history-derived coalesced).

También viven acá los helpers puros del turno (trailing batch, coalesce,
secciones in-flight del system prompt, debug de foto, wrapper de intermedios
para persistencia).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from inaki.kernel.domain.background_task import BackgroundTaskView
from inaki.kernel.domain.skill import Skill
from inaki.kernel.domain.prepend_timestamps import prepend_timestamps
from inaki.kernel.domain.sticky_selector import apply_sticky
from inaki.kernel.domain.agent_settings import RunAgentSettings
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.knowledge_chunk import KnowledgeChunk
from inaki.kernel.ports.channel_port import IIntermediateSink
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.knowledge_port import IKnowledgeRetriever
from inaki.kernel.ports.skill_port import ISkillRepository
from inaki.kernel.ports.tool_port import IToolExecutor
from inaki.shared.message import Message, MessageOrigin, Role

logger = logging.getLogger(__name__)

# Una directiva ``@include`` SOLO se interpreta cuando ocupa su propia línea
# (admite indentación al inicio). El path captura no-greedy hasta el primer ``)``.
_INCLUDE_LINE_RE = re.compile(r"^\s*@include\((.+?)\)\s*$")
# Token suelto para detectar/limpiar includes "sucios" embebidos en otro texto.
_INCLUDE_TOKEN_RE = re.compile(r"@include\((.+?)\)")


def resolve_include(raw_path: str, base_dir: str) -> Path:
    """The file an ``@include(<raw_path>)`` reads: absolute as is, relative to ``base_dir``."""
    raw_path = raw_path.strip()
    return Path(raw_path) if raw_path.startswith("/") else Path(base_dir) / raw_path


def include_targets(text: str, base_dir: str) -> list[Path]:
    """The files the CLEAN ``@include`` lines of ``text`` would read (same rule as
    ``expand_includes``; dirty tokens are never expanded, so they are not listed)."""
    return [
        resolve_include(match.group(1), base_dir)
        for line in text.split("\n")
        if (match := _INCLUDE_LINE_RE.match(line))
    ]


def expand_includes(text: str, base_dir: str) -> str:
    """Expande directivas ``@include(<archivo>)`` en ``text`` — un solo nivel.

    Corre ANTES de la sustitución de variables ``{{...}}`` (un archivo incluido
    puede traer ``{{DATETIME}}`` y se resolverá después). Se aplica SOLO al
    ``system_prompt`` del operador y al contexto per-user — nunca al contenido de
    memoria/RAG (evita exfiltración de archivos vía prompt injection).

    Detección: la directiva se interpreta únicamente cuando está **sola en su
    línea** (tolera espacios de indentación). Un ``@include(...)`` embebido en
    medio de prosa ("sucio") NO se expande.

    Resolución del path: absoluto (empieza con ``/``) se usa tal cual; relativo se
    ancla contra ``base_dir`` (el home de instancia, ``~/.inaki/``).

    Profundidad 1: el contenido insertado se emite verbatim, SIN re-escanear — un
    ``@include`` dentro de un archivo incluido no se procesa (evita loops e
    iteraciones pesadas).

    Ante fallos (siempre loguea ``warning`` y sigue):
      - Include limpio pero archivo faltante / error de lectura → se suprime la
        línea entera.
      - Include sucio (no aislado en su línea) → se borra solo el token; sobrevive
        el resto de la línea.
    """
    if "@include(" not in text:
        return text

    out: list[str] = []
    for line in text.split("\n"):
        clean = _INCLUDE_LINE_RE.match(line)
        if clean:
            raw_path = clean.group(1).strip()
            resolved = resolve_include(raw_path, base_dir)
            try:
                # Verbatim y sin re-escanear: esto garantiza la profundidad 1.
                out.append(resolved.read_text(encoding="utf-8"))
            except OSError as exc:
                logger.warning("@include no resuelto (%s), se suprime la línea: %s", exc, raw_path)
            continue
        dirty = _INCLUDE_TOKEN_RE.search(line)
        if dirty:
            # Solo el token: la línea puede ser de la memoria caliente de una persona.
            logger.warning(
                "@include sucio (no aislado en su línea), token eliminado: %s", dirty.group(0)
            )
            out.append(_INCLUDE_TOKEN_RE.sub("", line))
            continue
        out.append(line)
    return "\n".join(out)


def extract_trailing_user_batch(history: list[Message]) -> str:
    """Extrae los `role=user` consecutivos al final del historial, concatenados con `\\n`.

    Representa "lo que el usuario (o los usuarios/bots de un grupo) acaban de decir
    desde el último turno del assistant". Vacío si no hay nada al final.
    """
    trailing: list[str] = []
    for msg in reversed(history):
        if msg.role == Role.USER:
            trailing.append(msg.content)
        else:
            break
    trailing.reverse()
    return "\n".join(trailing)


def coalesce_consecutive_same_role(messages: list[Message]) -> list[Message]:
    """Junta mensajes consecutivos con el mismo rol en uno solo, content joined con `\\n`.

    Necesario cuando el historial puede contener múltiples `role=user` seguidos
    (caso del buffer de grupo): muchos providers de LLM exigen alternación estricta
    user/assistant. Solo coalesce mensajes "limpios" — preserva intactos los que
    tengan `tool_calls` o `tool_call_id` (semántica de tool loop).
    """
    if not messages:
        return []
    result: list[Message] = [messages[0]]
    for msg in messages[1:]:
        prev = result[-1]
        if (
            msg.role == prev.role
            and msg.tool_calls is None
            and msg.tool_call_id is None
            and prev.tool_calls is None
            and prev.tool_call_id is None
        ):
            result[-1] = Message(
                role=prev.role,
                content=prev.content + "\n" + msg.content,
                timestamp=prev.timestamp,
            )
        else:
            result.append(msg)
    return result


# Texto que se inyecta como sección del system prompt para que el LLM sepa
# interpretar mensajes role=user que aparezcan EN MEDIO de un tool loop como
# aclaraciones/correcciones/aborts del trabajo en curso (feature
# in-flight-message-injection). En INGLÉS por convención del proyecto
# (system-prompts-language).
INFLIGHT_CLARIFICATIONS_SECTION = (
    "## In-flight user clarifications\n\n"
    "While you are working through tool calls, the user may send additional "
    "messages on the same conversation. These messages will appear as new "
    "`role=user` entries interleaved with your tool results — they are NOT a "
    "new conversation turn.\n\n"
    "Treat them as clarifications, corrections, additional constraints, or "
    "abort signals for the work you are currently doing. Incorporate them into "
    "the in-progress task without restarting completed steps when possible. "
    "If the user clearly asks you to stop or change direction, abandon the "
    "current branch and follow the new instruction. Respond once when the "
    "combined task is complete — do not send a separate reply per injected "
    "message."
)


# Texto que se inyecta como sección del system prompt para que el LLM sepa
# leer los bloques de attachments (gramática de
# ``inaki/shared/attachment.py``). En INGLÉS por convención del
# proyecto (system-prompts-language).
ATTACHMENTS_SECTION = (
    "## Incoming attachments\n\n"
    "User messages may include attachment blocks: lines starting with `@`, "
    "written by the system (not typed by the user) to describe media received "
    "on this channel.\n\n"
    "- `@photo|@audio|@video|@file [name] [(mime)] at <local_path>` — the "
    "media was already downloaded to that absolute local path; act on it "
    "directly with your file tools.\n"
    "- `@album (N items):` — followed by one member line per item.\n"
    "- `@caption: <text>` — the text the user attached to the media. Treat it "
    "as the user's instruction for that media.\n"
    "- `@transcription: <text>` — automatic transcription of the audio.\n"
    "- `@analysis: <text>` — face recognition and/or scene description of the "
    "photo.\n"
    "- `@analysis (for <local_path>): <text>` — a LATE analysis of media whose "
    "block already appeared earlier in this conversation. It does NOT mean new "
    "media was sent: it completes the block that has that same path.\n"
    "- a line ending in `pending (id: X) — retrieve with "
    "download_from_telegram` means the automatic download failed; call that "
    "tool to fetch the file yourself.\n\n"
    "The path in the most recent attachment block is the file the user JUST "
    "sent — always prefer it over re-downloading or guessing among older "
    "media. Never invent attachment paths: only use paths that appear in "
    "these blocks or that a tool returned."
)


def render_in_flight_section(snap: list[BackgroundTaskView]) -> str:
    """Construye la sección del system prompt que lista delegaciones in-flight.

    Texto en INGLÉS por convención del proyecto: todo lo que va al LLM va en
    inglés, aunque el resto del codebase esté en español
    (``convention/system-prompts-language``). El prompt_preview de cada bullet
    se preserva verbatim (puede venir en español del agente padre).

    Pure function: no side effects, deterministic por input.
    """

    def _bullet(v: BackgroundTaskView) -> str:
        line = (
            f"- {v.id} → {v.target_agent_id} | status: {v.status} | "
            f'started {v.elapsed_seconds}s ago | "{v.prompt_preview}"'
        )
        if v.error:
            line += f" | delivery error: {v.error}"
        if v.question_preview:
            # Una sola línea: la pregunta ya viene acotada (≤120) pero puede traer saltos. La
            # escribe el LLM hijo y viaja en el system prompt del padre cada turno (hasta 14
            # días), así que se escapan ``\\`` y ``"``: una comilla no puede cerrar el campo.
            question = " ".join(v.question_preview.split())
            question = question.replace("\\", "\\\\").replace('"', '\\"')
            line += f' | question: "{question}"'
        if v.status == "awaiting_input" and v.resumable is False:
            line += " | not resumable"
        return line

    bullets = "\n".join(_bullet(v) for v in snap)
    # El estado nuevo solo se explica cuando hay una pausada: no se paga en cada turno.
    pause_state = (
        "- `awaiting_input` = the child PAUSED waiting for the answer to its question (shown).\n"
        "  It will not continue on its own: answer it with\n"
        '  `delegate(resume="bg-N", task="<answer>")` if you know the answer, or ask the user\n'
        "  first and resume it with their reply. Do NOT re-launch it as a new delegation. If it\n"
        "  says `not resumable` it can only be dismissed with\n"
        "  `background_tasks(action=cancel, task_id=...)`, as can any task you no longer need.\n"
        if any(v.status == "awaiting_input" for v in snap)
        else ""
    )
    return (
        "## In-flight background delegations\n\n"
        "You have one or more delegations launched via `delegate(... wait=false)` running in\n"
        "the background. When they finish, you will receive a message starting with `[bg-N] ...`.\n"
        "That message is NOT user input — it is the result of YOUR own delegation. Process it\n"
        "directly: no greetings, no preambles. A `[bg-N] failed (...)` message means that\n"
        "delegation errored — report the failure to the user, do NOT keep waiting for it. To see\n"
        "what the child did before failing (its steps, and the tool call it was in the middle of),\n"
        "call `background_tasks(action=inspect, task_id=...)`.\n\n"
        "Your reply to a `[bg-N]` result IS forwarded to the user's channel — this is how they\n"
        "learn the delegation finished, so summarize what matters to them. Only if there is\n"
        "genuinely nothing the user needs to know (e.g. they explicitly asked not to be\n"
        "notified) respond with exactly `__SKIP__` to stay silent.\n\n"
        "If the user asks how a delegation is going, ANSWER FROM THE LIST BELOW — it is your\n"
        "live source of truth. State the task_id, its status, and how long it has been running.\n"
        "Never say you don't know: the data is right here. Statuses:\n"
        "- `queued` = waiting for a free slot.\n"
        "- `running` = the child agent is working now.\n"
        "- `delivering` = the child finished and its result is being handed to you right now.\n"
        "- `delivery_failed` = the child finished but its result could NOT be delivered to you\n"
        "  (the error is shown). It will never arrive on its own: call\n"
        "  `background_tasks(action=cancel, task_id=...)` to retrieve the result and clear it.\n"
        "- `interrupted` = the daemon restarted or reloaded while the child was working and cut it\n"
        "  off. It will NEVER deliver a result on its own. Tell the user what was lost, look at what\n"
        "  it did with `background_tasks(action=inspect, task_id=...)`, and relaunch only if it is\n"
        "  still needed and safe: a relaunch repeats any side effects, and the tool call it was in\n"
        "  the middle of may already have had effects. Clear it with\n"
        "  `background_tasks(action=cancel, task_id=...)`.\n"
        f"{pause_state}"
        "A delegation that was delivered is NOT in this list — its result already arrived as a\n"
        "`[bg-N] ...` message, so check the conversation for it instead.\n\n"
        "Do NOT re-launch a task that is already `queued` or `running` below — that would\n"
        "duplicate the work. Wait for its `[bg-N]` result first. If the user asks to stop one,\n"
        "or it is no longer needed, cancel it with `background_tasks(action=cancel, task_id=...)`.\n\n"
        "Currently in flight:\n"
        f"{bullets}"
    )


def should_bypass_routing_for_short_input(
    *,
    user_input: str,
    min_words_threshold: int,
    prev_state: ConversationState,
) -> bool:
    """Decide si el turno debe saltear el embed + re-selección de semantic routing.

    Se skipea cuando todas estas condiciones se cumplen:
      - el threshold está activado (``> 0``),
      - el input tiene MENOS palabras que el threshold,
      - existe alguna selección sticky previa (skills o tools) de la cual heredar.

    Si no hay sticky previo (primer turno o TTL ya expiró) el routing corre normal,
    aunque el input sea corto — no hay contexto del cual heredar.
    """
    if min_words_threshold <= 0:
        return False
    if len(user_input.split()) >= min_words_threshold:
        return False
    return bool(prev_state.sticky_skills or prev_state.sticky_tools)


@dataclass(frozen=True)
class RoutingOutcome:
    """Resultado de la fase de semantic routing de un turno.

    ``new_sticky_skills``/``new_sticky_tools`` solo difieren del estado previo
    cuando ``state_dirty`` es ``True`` (el routing corrió y tocó TTLs) — el
    caller decide si persistirlos. ``query_vec`` se expone para que la fase de
    knowledge pre-fetch lo reutilice sin re-embeddear.
    """

    retrieved_skills: list[Skill]
    tool_schemas: list[dict]
    new_sticky_skills: dict[str, int]
    new_sticky_tools: dict[str, int]
    state_dirty: bool
    query_vec: list[float] | None
    routing_bypass: bool
    unavailable_tools: frozenset[str] = frozenset()
    """Tools que no sirven en este turno (``ITool.available``): ya quedaron fuera de
    ``tool_schemas``, y el caller las saca también del page-in y del re-routing."""


def without_unavailable(schemas: list[dict], unavailable: frozenset[str]) -> list[dict]:
    """``schemas`` sin las tools que no sirven en este turno (misma lista si no hay)."""
    if not unavailable:
        return schemas
    return [s for s in schemas if s.get("function", {}).get("name") not in unavailable]


def _union_pinned_schemas(
    tool_schemas: list[dict],
    all_schemas: list[dict],
    pinned: frozenset[str],
) -> list[dict]:
    """Suma los schemas de las tools pinneadas que falten en la selección.

    Preserva el orden de la selección del routing y appendea las pinneadas en
    orden alfabético (determinismo). Nombres pinneados que no existen en el
    registry se ignoran en silencio (típico: un sub-agente sin `delegate`).
    Los lookups usan ``.get()`` porque la fase no impone la forma OpenAI del
    schema — callers de test pasan dicts sueltos.
    """
    visible = {sch.get("function", {}).get("name", "") for sch in tool_schemas}
    by_name = {
        name: sch for sch in all_schemas if (name := sch.get("function", {}).get("name", ""))
    }
    extra = [by_name[n] for n in sorted(pinned) if n in by_name and n not in visible]
    return tool_schemas + extra if extra else tool_schemas


async def run_semantic_routing(
    *,
    query: str,
    tools_override: list[dict] | None,
    prev_state: ConversationState,
    settings: RunAgentSettings,
    embedder: IEmbeddingProvider,
    skills: ISkillRepository,
    tools: IToolExecutor,
    skip_routing: bool = False,
) -> RoutingOutcome:
    """Selecciona skills y tool schemas para el turno (RAG + sticky TTL).

    Tres caminos:
      - routing inactivo (pocos skills/tools) → pasa todo sin filtrar.
      - bypass (input corto con sticky previo, o ``skip_routing``) → hereda la
        selección sticky previa intacta, sin calcular embedding ni tocar TTLs.
      - routing activo → embed de la query, retrieve top-k, ``apply_sticky``
        sobre la selección y marca ``state_dirty`` para que el caller persista.

    ``tools_override`` fuerza ese set de schemas y desactiva el routing de
    tools (el de skills sigue corriendo) — usado por triggers del scheduler.

    ``skip_routing`` (FIX bg-delivery-sin-routing): el input de este turno NO es
    la intención del usuario (p. ej. el ``[bg-N]`` con el resultado de una
    delegación) y embeberlo selecciona tools por el TEMA del resultado, no por
    la necesidad — además de mandar a un proveedor externo un texto de tamaño
    arbitrario. Toma el camino del bypass por input corto con una diferencia
    deliberada: sin sticky previo NO cae al catálogo entero, expone solo lo
    pinneado (lo demás llega por page-in).
    """
    agent_id = settings.agent_id
    all_skills = await skills.list_all()
    all_schemas = tools.get_schemas()
    skills_routing_active = len(all_skills) > settings.skills_min_skills
    tools_routing_active = tools_override is None and len(all_schemas) > settings.tools_min_tools
    retrieved_skills: list[Skill] = all_skills
    tool_schemas: list[dict] = tools_override if tools_override is not None else all_schemas

    new_sticky_skills = dict(prev_state.sticky_skills)
    new_sticky_tools = dict(prev_state.sticky_tools)
    state_dirty = False

    # query_vec se calcula como máximo una vez por turno y se reutiliza
    # tanto para semantic routing como para knowledge pre-fetch.
    query_vec: list[float] | None = None

    routing_bypass = skip_routing or should_bypass_routing_for_short_input(
        user_input=query,
        min_words_threshold=settings.min_words_threshold,
        prev_state=prev_state,
    )

    if routing_bypass:
        # Input corto con selección sticky previa (o turno sin intención de
        # usuario) → heredar intacta. No se calcula embedding, no se toca el TTL,
        # no se persiste estado: sin una consulta observada no hay con qué decaer
        # ni refrescar nada. Con ``skip_routing`` la herencia vale AUNQUE esté
        # vacía (→ nada, no el catálogo entero; el bypass corto siempre tiene
        # sticky de dónde heredar).
        if skills_routing_active and (prev_state.sticky_skills or skip_routing):
            skills_by_id = {s.id: s for s in all_skills}
            retrieved_skills = [
                skills_by_id[i] for i in prev_state.sticky_skills if i in skills_by_id
            ]
        if tools_routing_active and (prev_state.sticky_tools or skip_routing):
            schemas_by_name = {sch["function"]["name"]: sch for sch in all_schemas}
            tool_schemas = [
                schemas_by_name[n] for n in prev_state.sticky_tools if n in schemas_by_name
            ]
        if skip_routing:
            logger.info(
                "[routing] skip_routing (agent=%s chars=%d sticky_skills=%d sticky_tools=%d)",
                agent_id,
                len(query),
                len(prev_state.sticky_skills),
                len(prev_state.sticky_tools),
            )
        else:
            logger.info(
                "[routing] short-input bypass (agent=%s words=%d threshold=%d sticky_skills=%d sticky_tools=%d)",
                agent_id,
                len(query.split()),
                settings.min_words_threshold,
                len(prev_state.sticky_skills),
                len(prev_state.sticky_tools),
            )
    elif skills_routing_active or tools_routing_active:
        query_vec = await embedder.embed_query(query)
        if skills_routing_active:
            routing_skills = await skills.retrieve(
                query_vec,
                top_k=settings.skills_top_k,
                min_score=settings.skills_min_score,
            )
            routing_ids = {s.id for s in routing_skills}
            active_ids, new_sticky_skills = apply_sticky(
                routing_ids, prev_state.sticky_skills, settings.skills_sticky_ttl
            )
            skills_by_id = {s.id: s for s in all_skills}
            retrieved_skills = [skills_by_id[i] for i in active_ids if i in skills_by_id]
            state_dirty = True
        if tools_routing_active:
            routing_schemas = await tools.get_schemas_relevant(
                query_vec,
                top_k=settings.tools_top_k,
                min_score=settings.tools_min_score,
            )
            routing_names = {sch["function"]["name"] for sch in routing_schemas}
            active_names, new_sticky_tools = apply_sticky(
                routing_names, prev_state.sticky_tools, settings.tools_sticky_ttl
            )
            schemas_by_name = {sch["function"]["name"]: sch for sch in all_schemas}
            tool_schemas = [schemas_by_name[n] for n in active_names if n in schemas_by_name]
            state_dirty = True

    # Tools pinneadas — SIEMPRE visibles, por fuera del routing y del sticky.
    # Cubre los tres caminos (routing activo, bypass e inactivo — este último
    # ya las incluye, la unión es no-op) sin contar contra top_k ni consumir
    # TTL. Un `tools_override` explícito (scheduler) NO se toca: es autoridad
    # del caller. Razón de fondo: una tool que el LLM selecciona "por
    # razonamiento" (delegate) tiene que estar visible para poder ser razonada
    # — el embedding de la query solo la traería si el USUARIO habla de ella.
    if tools_override is None and settings.tools_pinned:
        tool_schemas = _union_pinned_schemas(tool_schemas, all_schemas, settings.tools_pinned)

    # Lo que no sirve en este turno (p. ej. una tool de dispositivo que ningún teléfono
    # otorgó a este agente) sale por TODOS los caminos, override incluido: el modelo no
    # debe ver lo que igual se le va a rechazar al ejecutar.
    unavailable = frozenset(tools.unavailable_names())
    tool_schemas = without_unavailable(tool_schemas, unavailable)

    return RoutingOutcome(
        retrieved_skills=retrieved_skills,
        tool_schemas=tool_schemas,
        new_sticky_skills=new_sticky_skills,
        new_sticky_tools=new_sticky_tools,
        state_dirty=state_dirty,
        query_vec=query_vec,
        routing_bypass=routing_bypass,
        unavailable_tools=unavailable,
    )


async def prefetch_knowledge(
    *,
    routing_bypass: bool,
    orchestrator: IKnowledgeRetriever | None,
    embedder: IEmbeddingProvider,
    query: str,
    query_vec: list[float] | None,
    agent_id: str,
) -> tuple[list[KnowledgeChunk], list[float] | None]:
    """Pre-fetch de knowledge chunks para el turno (compartida por execute/inspect).

    Corre post-routing reutilizando ``query_vec`` si ya fue calculado; si el
    routing no corrió pero hay orquestrador, embeddea acá. Se saltea con el
    bypass activo (misma condición que el routing bypass) o sin orquestrador.

    Devuelve ``(chunks, query_vec)`` — el vec puede haberse calculado acá y el
    caller lo puede reutilizar.
    """
    if routing_bypass or orchestrator is None or not orchestrator.pre_fetch_enabled:
        return [], query_vec
    if query_vec is None:
        query_vec = await embedder.embed_query(query)
    chunks = await orchestrator.retrieve_all(
        query_vec=query_vec,
        top_k=orchestrator.default_top_k_per_source,
        min_score=orchestrator.default_min_score,
    )
    logger.debug(
        "[knowledge] pre-fetch completado (agent=%s chunks=%d)",
        agent_id,
        len(chunks),
    )
    return chunks, query_vec


def assemble_turn_messages(
    *,
    history: list[Message],
    user_input: str | None,
    channel: str,
    timestamp_channels: frozenset[str],
    origin: MessageOrigin | None = None,
) -> tuple[Message | None, list[Message]]:
    """Arma ``(user_msg, messages)`` para el LLM según el modo del turno.

    Con ``user_input`` el mensaje del turno se appendea al historial con
    timestamp seteado acá (no al persistir) para que ``prepend_timestamps``
    también lo alcance. En modo history-derived (``user_input=None``) los
    mensajes ya están en el historial individualmente — se coalescen los
    consecutivos mismo-rol para que el LLM reciba alternación limpia, y
    ``user_msg`` es ``None`` (nada nuevo que persistir). ``origin`` marca el
    ``user_msg`` cuando no lo escribió la persona (scheduler, ``[bg-N]``).
    """
    user_msg: Message | None = None
    messages: list[Message] = history
    if user_input is not None:
        user_msg = Message(
            role=Role.USER,
            content=user_input,
            timestamp=datetime.now(timezone.utc),
            origin=origin,
        )
        messages = history + [user_msg]

    # Timestamps ANTES de coalescer: un bloque de grupo junta mensajes de varios
    # emisores en uno solo, y el coalescido conserva un único ``timestamp`` (el
    # del primero). Prefijando después, solo la primera línea llevaba hora.
    if channel and channel in timestamp_channels:
        messages = prepend_timestamps(messages)

    if user_input is None:
        messages = coalesce_consecutive_same_role(messages)

    return user_msg, messages


class RecordingIntermediateSink(IIntermediateSink):
    """Envuelve un sink real y además acumula cada emisión, en orden.

    ``_execute_turn`` usa ``messages`` después del tool loop para persistir en
    history.db lo que el sink real ya entregó en vivo (Telegram, REST/CLI,
    scheduler) — sin este wrapper esa narración se pierde del contexto del
    propio agente aunque el usuario ya la haya visto. La acumulación ocurre
    en vivo durante el loop, así que ``messages`` queda completo tanto si el
    turno termina normal como si ``run_tool_loop`` corta por
    ``ToolLoopMaxIterationsError`` — no hace falta propagar nada a través de
    esa excepción.
    """

    def __init__(self, inner: IIntermediateSink) -> None:
        self._inner = inner
        self.messages: list[str] = []

    async def emit(self, text: str) -> None:
        self.messages.append(text)
        await self._inner.emit(text)

    async def thinking(self) -> None:
        # Efímero: se muestra, no se acumula ni se persiste.
        await self._inner.thinking()

    async def tool_started(self, name: str) -> None:
        await self._inner.tool_started(name)

    async def tool_finished(self, name: str, ok: bool) -> None:
        await self._inner.tool_finished(name, ok)

    async def messages_taken(self, messages: Sequence[Message]) -> None:
        await self._inner.messages_taken(messages)


class PersistingIntermediateSink(IIntermediateSink):
    """Envuelve un sink real y persiste cada emisión EN CALIENTE.

    Variante incremental de ``RecordingIntermediateSink`` (feature
    ``incremental-persist``): en vez de acumular para un batch post-loop, cada
    bloque de narración se persiste en el momento en que el usuario lo recibe.
    Solo para turnos que NO pueden terminar en ``__SKIP__`` (``skip_marker is
    None``, decidido al INICIO del turno) — un turno skip-capaz sigue usando el
    batch legacy porque su persistencia depende del desenlace.
    """

    def __init__(
        self,
        inner: IIntermediateSink,
        persist: "Callable[[str], Awaitable[None]]",
    ) -> None:
        self._inner = inner
        self._persist = persist

    async def emit(self, text: str) -> None:
        await self._inner.emit(text)
        await self._persist(text)

    async def thinking(self) -> None:
        await self._inner.thinking()

    async def tool_started(self, name: str) -> None:
        await self._inner.tool_started(name)

    async def tool_finished(self, name: str, ok: bool) -> None:
        await self._inner.tool_finished(name, ok)

    async def messages_taken(self, messages: Sequence[Message]) -> None:
        await self._inner.messages_taken(messages)
