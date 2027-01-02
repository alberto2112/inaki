"""DelegateTool — encola una tarea para un sub-agente y devuelve su ``bg-N``.

Delegar es SIEMPRE en background: el turno del padre no espera al hijo, así que la
conversación nunca queda sin leer mensajes mientras el hijo trabaja. El resultado vuelve
como un mensaje ``[bg-N] ...`` en el mismo scope (lo entrega la cola, dueña de la ejecución
del hijo, su timeout y sus fallos).

- REQ-DG-2: allow-list check antes de encolar.
- REQ-DG-8: todos los fallos producen un ``DelegationResult``; NUNCA propaga.
- REQ-DG-9: recursión imposible por construcción — ``RunAgentOneShotUseCase`` filtra la tool
  ``delegate`` de los schemas del hijo.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Protocol

from inaki.agents.delegation.sqlite_task_store import RETENTION_DAYS, RETENTION_LAST
from inaki.agents.delegation.workdirs import relative_path
from inaki.kernel.domain.background_task import (
    EnqueuedTask,
    InputFilesRejected,
    ResumeOutcome,
    WorkdirUnavailable,
)
from inaki.kernel.domain.delegation_result import DelegationResult
from inaki.kernel.ports.tool_port import ITool, ToolResult

if TYPE_CHECKING:
    from inaki.kernel.ports.background_delegation_port import IBackgroundDelegationQueue
    from inaki.shared.channel_context import TurnScope

logger = logging.getLogger(__name__)


# Interfaces estructurales que `delegate` necesita de los containers — declaradas
# acá (el consumidor define lo que requiere) para no acoplar el tool a
# `inaki.app.assembly`. El composition root las
# satisface por duck-typing; la dirección hexagonal queda intacta
# (un módulo NO importa el composition root).
class DelegationCaller(Protocol):
    """Container llamador: el scope de historial del turno en curso.

    El scope y no el ``ChannelContext``: un turno sin remitente (el que procesa
    un ``[bg-N]``, un ``agent_send``) corre con ``ctx=None`` pero pertenece a una
    conversación, y el resultado tiene que volver a ESA conversación.
    """

    def get_turn_scope(self) -> TurnScope | None: ...


def _normalize_input_files(value: list[str] | str | None) -> tuple[str, ...]:
    """``input_files`` tal como lo manda el LLM → tupla. ``[]``/``None`` = ausente.

    Un string suelto (el modelo olvida la lista) es un solo fichero: ``tuple("a.md")`` lo
    partiría en caracteres.
    """
    if not value:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


_WAIT_IGNORED = (
    "Note: `wait` no longer exists and was ignored. Delegations always run in background: "
    "end your turn and continue when the [bg-N] message arrives."
)


def _as_bool(value: object) -> bool:
    """Booleano tal como lo manda el LLM: un string solo vale si dice ``true``."""
    return value.strip().lower() == "true" if isinstance(value, str) else bool(value)


def _queued_detail(enqueued: EnqueuedTask) -> str:
    """Texto ``details`` del resultado ``queued`` (lo lee el LLM, en inglés).

    Le dice al padre dónde quedó el directorio de trabajo, que el hijo escribe ahí, y que el directorio muere con el registro de la task. NUNCA lo invita a
    dejar ficheros ahí después de encolar: el hijo puede haber arrancado ya, y los insumos
    van por ``input_files``, que los copia ANTES de encolar.
    """
    if enqueued.workdir is None:  # cola sin gestor de directorios (tests)
        return enqueued.task_id
    lines = [
        enqueued.task_id,
        f"Working directory: `{relative_path(enqueued.workdir)}` "
        f"(absolute: `{enqueued.workdir}`). The child was told to write its outputs there.",
    ]
    if enqueued.input_files:
        lines.append(
            f"Input files copied there before it started: {', '.join(enqueued.input_files)}."
        )
    lines.append(
        "The directory is deleted together with the task record (finished tasks are kept "
        f"{RETENTION_DAYS} days, last {RETENTION_LAST} per agent) — copy out anything "
        "you want to keep."
    )
    return "\n".join(lines)


def _resume_result(outcome: ResumeOutcome) -> DelegationResult:
    """``ResumeOutcome`` → ``DelegationResult`` (lo lee el LLM, en inglés).

    ``resumed`` es ``success``; cualquier otro outcome es ``failed`` con ``reason`` = su
    nombre. Ningún texto afirma que la task "no existe": la cola responde igual para una
    podada, una inexistente y una ajena, y lo único honesto es "ya no la tengo".
    """
    tid = outcome.task_id
    if outcome.outcome == "resumed":
        detail = f"{tid} continues where it stopped"
        if outcome.iterations is not None:
            detail += f" (up to {outcome.iterations} iterations in this run)"
        return DelegationResult(
            status="success",
            summary="Delegation resumed",
            details=(
                f"{detail}. It runs in background: its result will arrive as a [bg-N] message "
                f"(this one is {tid}). Do not start a new delegation for it."
            ),
        )
    queue_detail = f" ({outcome.detail})" if outcome.detail else ""
    objective = outcome.target_agent_id or "its agent"
    texts = {
        "not_found": (
            f"{tid} cannot be resumed: {outcome.detail}."
            if outcome.detail
            else f"I no longer have {tid}. It may have been pruned, or it is not one of your tasks."
        ),
        "not_awaiting": (
            f"{tid} cannot be resumed (status: {outcome.status}). Only a task that ended in "
            "needs_input, or that was cut off by its time or iteration limit, can continue."
        ),
        "already_resuming": (
            f"{tid} is already being resumed by another call. Do not resume it again: its "
            "result will arrive as a [bg-N] message."
        ),
        "transcript_incomplete": (
            f"{tid} cannot be resumed{queue_detail}; delegate again including the answer. "
            "You can dismiss it with background_tasks(action=cancel)."
        ),
        "resume_limit_reached": f"{tid} was not resumed. {outcome.detail}",
        "no_progress": f"{tid} was not resumed. {outcome.detail}",
        "target_mismatch": (
            f"{tid} belongs to agent '{objective}', not to the agent_id you passed. Omit "
            "agent_id when you resume."
        ),
        "target_not_allowed": (
            f"{tid} belongs to agent '{objective}', which is not among your allowed delegation "
            "targets, so you cannot resume it."
        ),
        "unknown_target": (
            f"{tid} belongs to agent '{objective}', which is no longer available (the "
            "configuration changed). It cannot be resumed; dismiss it with "
            "background_tasks(action=cancel)."
        ),
        "unavailable": (
            f"{tid} cannot be resumed right now{queue_detail or ''}. Nothing was changed: "
            "you may retry."
        ),
    }
    return DelegationResult(status="failed", summary=texts[outcome.outcome], reason=outcome.outcome)


class DelegateTool(ITool):
    """
    Tool que delega una tarea a otro agente (hijo), siempre en background.

    El hijo se ejecuta vía RunAgentOneShotUseCase: no persiste historial de conversación,
    no lee digest, y no tiene acceso a la tool "delegate" en su schema (recursión imposible
    por construcción — REQ-DG-9). El hijo puede pausar con UNA pregunta
    (``needs_input``) y se reanuda sobre la misma fila con ``delegate(resume="bg-N", task=...)``.
    """

    name = "delegate"
    operation_param = None

    def leaves_trace(self, kwargs: Mapping[str, Any]) -> bool:
        """Delegar SIEMPRE deja rastro, también al reanudar un ``bg-N``.

        El resultado necesita una conversación donde entregarse, y un turno efímero no la
        tiene. Decisión del operador (2026-12-01): un chat efímero no es para tareas
        complejas, así que no delega.
        """
        return True

    def is_privileged(self, kwargs: Mapping[str, Any]) -> bool:
        """Solo ``force_resume``: pasar el tope lo decide el operador, nunca el agente.

        Un turno del scheduler, de un ``[bg-N]``, de un grupo o de un hijo no es de operador.
        """
        return _as_bool(kwargs.get("force_resume"))

    def spends_user_message(self, kwargs: Mapping[str, Any]) -> bool:
        """Un mensaje del operador vale UNA reanudación forzada."""
        return _as_bool(kwargs.get("force_resume"))

    def operation_of(self, kwargs: Mapping[str, Any]) -> str | None:
        """Nombra lo privilegiado en el texto del rechazo."""
        return "force_resume" if _as_bool(kwargs.get("force_resume")) else None

    # NOTE: keep this description as plain text — no markdown, no newlines.
    # Structured guidance on when to delegate lives in the agent-discovery
    # section injected by the assembler (_wire_delegation).
    description = (
        "Delegate a task to a specialized agent when the task requires expertise or tools you don't have, "
        "or involves multiple steps better handled end-to-end by another agent. "
        "Always runs in background: you immediately get a task_id (bg-N) and the result arrives "
        "later as a new message starting with [bg-N]. You cannot wait for it in this turn: "
        "if you need the result to continue, end your turn and continue when it arrives. "
        "A background child that paused with a question (a [bg-N] needs_input message) "
        "continues when you call this tool again with resume set to its bg-N id and your "
        "answer in task. The same call continues one that was cut off by its time or iteration "
        "limit, with its work intact."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": (
                    "ID of the target agent to delegate the task to. Required unless resume is set."
                ),
            },
            "task": {
                "type": "string",
                "description": (
                    "Description of the work to delegate to the target agent. "
                    "With resume, your ANSWER to the question the child asked, or what to do "
                    "next if it was cut off."
                ),
            },
            "system_prompt": {
                "type": "string",
                "description": (
                    "Optional override for the child agent's system prompt. "
                    "When omitted, the child uses its own default system prompt."
                ),
            },
            "input_files": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Optional. Paths of files in YOUR workspace to copy into the child's "
                    "working directory before it starts, so it can read them from its first "
                    "step. Regular files only (max 20, 50 MiB total), copied flat by file "
                    "name (names must be unique)."
                ),
            },
            "grant_parent_workspace": {
                "type": "boolean",
                "default": False,
                "description": (
                    "If false (default), the child can only read and write files in its own "
                    "working directory; pass what it needs with `input_files`. If true, its file "
                    "tools can also read and modify YOUR workspace. Use true ONLY when the task "
                    "is to edit files in place or explore a folder too large to copy. If you "
                    "only need it to read a few files or produce new ones, leave it false. "
                    "With resume, true grants it from now on; false keeps what it already had."
                ),
            },
            "resume": {
                "type": "string",
                "description": (
                    "Optional. The bg-N id of a background task that ended in needs_input "
                    "(the child paused with one question) or failed by timeout or "
                    "max_iterations. The SAME child continues where it stopped, with all its "
                    "work and a full new budget: its result "
                    "arrives as a new [bg-N] message. Never start a new delegation for a "
                    "task you can resume. agent_id is not needed; input_files and "
                    "system_prompt are not accepted together with resume."
                ),
            },
            "force_resume": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Only with resume, for a task that reached its resume limit or stopped "
                    "making progress. Use it ONLY when the user has just asked you to continue "
                    "that task: it is rejected in any turn not started by the operator, and "
                    "each user message allows one. Never decide it yourself."
                ),
            },
        },
        "required": ["task"],
    }

    def __init__(
        self,
        *,
        allowed_targets: list[str],
        max_iterations_per_sub: int,
        timeout_seconds: int,
        caller_agent_id: str,
        caller_container: "DelegationCaller",
        queue: "IBackgroundDelegationQueue | None" = None,
    ) -> None:
        """
        Args:
            allowed_targets: Lista de agent_ids permitidos como destino. Si está vacía,
                             todos los agentes registrados son válidos. Proviene de
                             agent_config.delegation.allowed_targets del agente padre.
            max_iterations_per_sub: Límite de iteraciones para el loop del agente hijo.
                                    Proviene del ``delegation`` del agente que delega.
            timeout_seconds: Límite de tiempo en segundos para la ejecución del hijo.
                             Proviene del ``delegation`` del agente que delega.
        """
        self._allowed_targets = allowed_targets
        self._max_iterations_per_sub = max_iterations_per_sub
        self._timeout_seconds = timeout_seconds
        self._caller_agent_id = caller_agent_id
        self._caller_container = caller_container
        self._queue = queue

        # El schema de `agent_id` se especializa POR INSTANCIA con la allow-list
        # del caller: `enum` + lista en la description. Sin esto el LLM no tiene
        # forma de saber qué targets existen e inventa ids plausibles
        # ('research-analyst') que mueren en target_not_allowed — caso real que
        # hizo abandonar la delegación y re-hacer el trabajo a mano. El atributo
        # de instancia shadowea el de clase; con allow-list vacía (= todos los
        # targets válidos) el schema queda genérico como antes.
        if allowed_targets:
            schema = copy.deepcopy(type(self).parameters_schema)
            schema["properties"]["agent_id"]["enum"] = sorted(allowed_targets)
            schema["properties"]["agent_id"]["description"] = (
                "ID of the target agent to delegate the task to. "
                f"Must be one of: {', '.join(sorted(allowed_targets))}. "
                "Required unless resume is set."
            )
            self.parameters_schema = schema

    async def execute(  # type: ignore[override]
        self,
        agent_id: str | None = None,
        task: str = "",
        system_prompt: str | None = None,
        input_files: list[str] | str | None = None,
        resume: str | None = None,
        grant_parent_workspace: bool | str | None = None,
        force_resume: bool | str | None = None,
        **kwargs,
    ) -> ToolResult:
        """``resume`` → reanudar una task pausada o cortada; si no, encolar una delegación nueva.

        ``agent_id`` no es ``required`` en el schema (con ``resume`` no hace falta), así que se
        valida acá: sin ``resume`` y sin ``agent_id`` → ``agent_id_required``.

        ``wait`` se retiró (2027-01-02). Una llamada que todavía lo traiga en ``true`` se
        encola igual y el resultado lo aclara: fallar costaría una vuelta, y callarlo dejaría
        al modelo esperando un resultado que no viene en este turno.
        """
        inputs = _normalize_input_files(input_files)
        grant = _as_bool(grant_parent_workspace)
        if resume is not None and resume.strip():
            return await self._execute_resume(
                task_id=resume.strip(),
                response=task,
                agent_id=agent_id,
                system_prompt=system_prompt,
                input_files=inputs,
                grant=grant,
                force=_as_bool(force_resume),
            )
        if agent_id is None or not agent_id.strip():
            return self._build_tool_result(
                DelegationResult(
                    status="failed",
                    summary=(
                        "agent_id is required to start a delegation (it is only optional "
                        "when you resume a paused task with resume=bg-N)."
                    ),
                    reason="agent_id_required",
                )
            )
        return await self._enqueue(
            agent_id=agent_id,
            task=task,
            system_prompt=system_prompt,
            input_files=inputs,
            grant=grant,
            note=_WAIT_IGNORED if _as_bool(kwargs.get("wait")) else None,
        )

    async def _enqueue(
        self,
        *,
        agent_id: str,
        task: str,
        system_prompt: str | None,
        input_files: tuple[str, ...] = (),
        grant: bool = False,
        note: str | None = None,
    ) -> ToolResult:
        """Encola la delegación en background y retorna ``task_id`` inmediatamente.

        Flow:
        1. Allow-list check (REQ-DG-2) — fail-fast antes de tocar la cola.
        2. Resolver scope ``(channel, chat_id)`` via ``caller_container.get_turn_scope()``:
           el scope de historial del turno en curso, el mismo en el que se persiste.
           Sin turno activo (ej. la invocación admin) → fallback a ``("", "")``.
        3. ``queue.enqueue(...)`` — devuelve ``bg-N`` en <50ms (REQ-BGD-2).
        4. ToolResult con ``DelegationResult(status="success", summary="Delegation queued",
           details=task_id)`` — el LLM lee ``details`` para anunciarle al usuario el ``bg-N``.

        NUNCA propaga excepciones (REQ-DG-8): si ``enqueue`` falla por algún motivo,
        retorna un ToolResult ``failed`` con ``reason="enqueue_failed"``.
        """
        # 0. Si no hay queue wired, el feature de background-delegation está
        # desactivado a nivel app — fail-fast.
        if self._queue is None:
            result = DelegationResult(
                status="failed",
                summary="Background delegation is not available (queue not wired).",
                reason="background_delegation_unavailable",
            )
            return self._build_tool_result(result)

        # 1. Allow-list (REQ-DG-2)
        if self._allowed_targets and agent_id not in self._allowed_targets:
            logger.warning(
                "DelegateTool: agente '%s' no está en la allow-list %s",
                agent_id,
                self._allowed_targets,
            )
            result = DelegationResult(
                status="failed",
                summary=(
                    f"Agent '{agent_id}' is not in the allowed delegation targets. "
                    f"Valid targets: {', '.join(sorted(self._allowed_targets))}. "
                    "Retry with one of those."
                ),
                reason="target_not_allowed",
            )
            return self._build_tool_result(result)

        # 2. Resolver scope desde el turno activo del caller. NO desde el ctx: el
        # turno de un [bg-N] no tiene ctx, y una delegación relanzada desde ahí se
        # encolaba con ("", "") — su resultado acababa en un historial huérfano
        # (FIX bg-scope-del-turno).
        try:
            scope = self._caller_container.get_turn_scope()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "DelegateTool: get_turn_scope() falló: %s — fallback a ('', '')",
                exc,
            )
            scope = None

        channel, chat_id = (scope.channel, scope.chat_id) if scope is not None else ("", "")

        # 3. Encolar (REQ-BGD-2)
        try:
            enqueued = await self._queue.enqueue(
                caller_agent_id=self._caller_agent_id,
                target_agent_id=agent_id,
                prompt=task,
                system_prompt=system_prompt,
                channel=channel,
                chat_id=chat_id,
                max_iterations=self._max_iterations_per_sub,
                timeout_seconds=self._timeout_seconds,
                input_files=input_files,
                grant_parent_workspace=grant,
            )
        except WorkdirUnavailable as exc:
            return self._build_tool_result(
                DelegationResult(
                    status="failed",
                    summary=str(exc),
                    details=exc.path,
                    reason="workdir_unavailable",
                )
            )
        except InputFilesRejected as rejection:
            logger.warning(
                "DelegateTool: input_files rechazados para '%s' (%s): %s",
                agent_id,
                rejection.reason,
                rejection,
            )
            return self._inputs_rejection(rejection)
        except Exception as exc:  # noqa: BLE001
            logger.exception("DelegateTool: queue.enqueue() falló para target '%s'", agent_id)
            result = DelegationResult(
                status="failed",
                summary=f"Could not queue delegation to '{agent_id}': {type(exc).__name__}.",
                details=str(exc),
                reason="enqueue_failed",
            )
            return self._build_tool_result(result)

        # 4. ToolResult "queued" — el LLM lee details para mencionar el bg-N al usuario
        details = _queued_detail(enqueued)
        result = DelegationResult(
            status="success",
            summary="Delegation queued",
            details=f"{details}\n{note}" if note else details,
        )
        logger.debug(
            "DelegateTool: delegación '%s' encolada como '%s' (caller=%s scope=%s:%s)",
            agent_id,
            enqueued.task_id,
            self._caller_agent_id,
            channel,
            chat_id,
        )
        return self._build_tool_result(result)

    # ---------------------------------------------------------------------------
    # Resume path — REQ-RES-5/6/7
    # ---------------------------------------------------------------------------

    async def _execute_resume(
        self,
        *,
        task_id: str,
        response: str,
        agent_id: str | None,
        system_prompt: str | None,
        input_files: tuple[str, ...],
        grant: bool,
        force: bool,
    ) -> ToolResult:
        """Reanuda la task ``task_id`` (pausada o cortada) con ``respuesta``.

        Los parámetros que no tienen sentido al reanudar se rechazan ANTES de tocar la
        cola, con un ``reason`` estable y sin mutar nada (REQ-RES-6): la task queda
        como estaba. Todo ``ResumeOutcome`` distinto de ``resumed`` es ``failed``
        con ``reason`` = el nombre del outcome. NUNCA propaga excepciones (REQ-DG-8).
        """
        if input_files:
            return self._resume_rejection(
                "resume_rejects_input_files",
                "input_files cannot be combined with resume: the child keeps its own "
                "working directory.",
            )
        if system_prompt is not None:
            return self._resume_rejection(
                "resume_rejects_system_prompt",
                "system_prompt cannot be combined with resume: the child keeps the prompt "
                "it started with.",
            )
        if not response.strip():
            return self._resume_rejection(
                "resume_answer_empty",
                "task must contain your answer to the child's question, or what to do next, when "
                "you use resume.",
            )
        if self._queue is None:
            return self._build_tool_result(
                DelegationResult(
                    status="failed",
                    summary="Background delegation is not available (queue not wired).",
                    reason="background_delegation_unavailable",
                )
            )
        objective = agent_id.strip() if agent_id is not None and agent_id.strip() else None
        try:
            outcome = await self._queue.resume(
                task_id,
                self._caller_agent_id,
                response,
                target_agent_id=objective,
                allowed_targets=self._allowed_targets,
                grant_parent_workspace=grant,
                force=force,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("DelegateTool(resume): queue.resume() falló para '%s'", task_id)
            return self._build_tool_result(
                DelegationResult(
                    status="failed",
                    summary=f"Could not resume {task_id}: {type(exc).__name__}.",
                    details=str(exc),
                    reason="resume_failed",
                )
            )
        return self._build_tool_result(_resume_result(outcome))

    def _resume_rejection(self, reason: str, summary: str) -> ToolResult:
        return self._build_tool_result(
            DelegationResult(status="failed", summary=summary, reason=reason)
        )

    # ---------------------------------------------------------------------------
    # Private helpers
    # ---------------------------------------------------------------------------

    def _inputs_rejection(self, rejection: InputFilesRejected) -> ToolResult:
        """``failed`` con el ``reason`` estable del rechazo; la ruta ofensora va en details."""
        return self._build_tool_result(
            DelegationResult(
                status="failed",
                summary=str(rejection),
                details=rejection.path,
                reason=rejection.reason,
            )
        )

    def _build_tool_result(self, delegation_result: DelegationResult) -> ToolResult:
        """Serializa DelegationResult a JSON y lo envuelve en ToolResult."""
        output_json = delegation_result.model_dump_json()
        success = delegation_result.status == "success"
        return ToolResult(
            tool_name=self.name,
            output=output_json,
            success=success,
            error=delegation_result.reason if not success else None,
        )
