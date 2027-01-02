"""Clasificación y reporte honesto de las delegaciones que fallan o se interrumpen.

Funciones PURAS (sin I/O): reciben el ``trace`` en memoria del hijo y devuelven
``DelegationFailure`` / texto. Nacen de un caso real: un ``TimeoutError`` sin mensaje
se reportaba al padre como ``failed: TimeoutError: ``, sin decir qué tool había
quedado a medias, y el padre concluía "no se ejecutó nada". Las reglas:

- El detalle del fallo NUNCA queda vacío (``Type: msg`` o ``Type (no message)``).
- Una tool call despachada sin resultado tiene efecto DESCONOCIDO: se nombra y se
  dice "outcome unknown, it may have had side effects". Jamás "no se ejecutó".
- El reporte no depende del disco: sale del ``trace`` en memoria.

Todo lo que lee el LLM del padre va en INGLÉS.
"""

from __future__ import annotations

import json
from typing import NamedTuple

from inaki.agents.delegation.result_contract import incomplete_result
from inaki.agents.delegation.workdirs import relative_path
from inaki.kernel.domain.background_task import (
    RESUME_LIMIT,
    STALL_LIMIT,
    BackgroundTask,
    DelegationFailure,
    DelegationFailureKind,
    InFlightToolCall,
)
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.message import Message, Role

_ARGS_PREVIEW_MAX = 200
_LAST_STEP_TEXT_MAX = 200
_PROMPT_PREVIEW_MAX = 80
_ELLIPSIS = "…"

_UNKNOWN_EFFECT = "outcome unknown, it may have had side effects"


class ToolsWithoutPair(NamedTuple):
    """Tool calls del transcript sin su resultado.

    ``in_flight`` es la primera sin resultado: el loop ejecuta las tools de un batch
    en secuencia, así que fue la que se estaba ejecutando cuando el hijo se cortó
    (su efecto es desconocido). ``not_started`` son las que le seguían en el batch:
    de esas SÍ se sabe que no corrieron.
    """

    in_flight: InFlightToolCall | None
    not_started: list[str]


def _preview(text: str, maximum: int) -> str:
    """Recorta a ``maximo`` caracteres (elipsis incluida)."""
    if len(text) <= maximum:
        return text
    return text[: maximum - 1] + _ELLIPSIS


def _name_of(tool_call: dict) -> str:
    return tool_call.get("function", {}).get("name", "") or "?"


def _args_preview(tool_call: dict) -> str:
    args = tool_call.get("function", {}).get("arguments", "")
    text = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return _preview(text, _ARGS_PREVIEW_MAX)


def _without_result(trace: list[Message]) -> list[dict]:
    with_result = {m.tool_call_id for m in trace if m.role is Role.TOOL and m.tool_call_id}
    return [
        tc
        for m in trace
        if m.role is Role.ASSISTANT and m.tool_calls
        for tc in m.tool_calls
        if tc.get("id", "") not in with_result
    ]


def results_for_unpaired(trace: list[Message]) -> list[Message]:
    """Los resultados que le faltan al transcript de un tramo cortado para poder continuarlo.

    Dicen la verdad: la primera tool pudo tener efectos, las que le seguían no arrancaron.
    """
    return [
        Message(
            role=Role.TOOL,
            content=(
                f"INTERRUPTED — your previous run was cut off while this tool was running: "
                f"{_UNKNOWN_EFFECT}. Verify before repeating it."
                if position == 0
                else "NOT EXECUTED — your previous run was cut off before this tool started."
            ),
            tool_call_id=tc.get("id", ""),
            tool_ok=False,
        )
        for position, tc in enumerate(_without_result(trace))
    ]


def unpaired_tool_calls(trace: list[Message]) -> ToolsWithoutPair:
    """Separa las tool calls sin resultado en "en vuelo" y "no iniciadas".

    Opera sobre el transcript CRUDO (REQ-BGP-2): el pareo ``tool_call_id`` es la
    evidencia, no se normaliza ni se descartan grupos incompletos.
    """
    unpaired = _without_result(trace)
    if not unpaired:
        return ToolsWithoutPair(in_flight=None, not_started=[])
    first = unpaired[0]
    return ToolsWithoutPair(
        in_flight=InFlightToolCall(
            tool_call_id=first.get("id", ""),
            name=_name_of(first),
            arguments_preview=_args_preview(first),
        ),
        not_started=[_name_of(tc) for tc in unpaired[1:]],
    )


def last_step_of(trace: list[Message]) -> str:
    """Describe en una frase qué fue lo último que hizo el hijo."""
    if not trace:
        return "no LLM response yet"
    last = trace[-1]
    if last.role is Role.ASSISTANT and last.tool_calls:
        return "called " + ", ".join(_name_of(tc) for tc in last.tool_calls)
    if last.role is Role.TOOL:
        return f"received the result of {_tool_of_result(trace, last)}"
    if last.role is Role.ASSISTANT and last.content.strip():
        return f"said: «{_preview(last.content, _LAST_STEP_TEXT_MAX)}»"
    return "no LLM response yet"


def _tool_of_result(trace: list[Message], result: Message) -> str:
    """Nombre de la tool a la que responde ``resultado`` (``a tool`` si no se halla)."""
    for m in trace:
        if m.role is Role.ASSISTANT and m.tool_calls:
            for tc in m.tool_calls:
                if tc.get("id", "") == result.tool_call_id:
                    return _name_of(tc)
    return "a tool"


def _detail_of(exc: BaseException) -> str:
    """``Type: msg`` o ``Type (no message)`` — nunca vacío."""
    kind = type(exc).__name__
    message = str(exc).strip()
    return f"{kind}: {message}" if message else f"{kind} (no message)"


def classify_failure(
    exc: BaseException, trace: list[Message], task: BackgroundTask, elapsed: float
) -> DelegationFailure:
    """Clasifica el fallo del hijo en ``timeout`` / ``max_iterations`` / ``exception``.

    ``elapsed`` son los segundos transcurridos desde que el hijo empezó a correr.
    Las iteraciones usadas se cuentan por respuestas del LLM en el ``trace`` (un
    timeout no trae ese dato); en ``max_iterations`` es el tope por definición.
    """
    unpaired = unpaired_tool_calls(trace)
    iterations = sum(1 for m in trace if m.role is Role.ASSISTANT)
    last_step = last_step_of(trace)

    kind: DelegationFailureKind
    if isinstance(exc, ToolLoopMaxIterationsError):
        kind = "max_iterations"
        iterations = task.max_iterations
        detail = (
            f"ToolLoopMaxIterationsError: reached the limit of {task.max_iterations} iterations"
        )
        if exc.last_response.strip():
            last_step = f"said: «{_preview(exc.last_response, _LAST_STEP_TEXT_MAX)}»"
    elif isinstance(exc, TimeoutError):
        kind = "timeout"
        detail = _detail_of(exc)
    else:
        kind = "exception"
        detail = _detail_of(exc)

    return DelegationFailure(
        kind=kind,
        detail=detail,
        iterations_used=iterations,
        elapsed_seconds=int(elapsed),
        last_step=last_step,
        in_flight_tool=unpaired.in_flight,
        not_started_tools=unpaired.not_started,
    )


def unknown_target_failure(target_agent_id: str) -> DelegationFailure:
    """Fallo de una delegación cuyo destino no es un sub-agente conocido.

    El hijo nunca arrancó: no hay transcript ni tool en vuelo.
    """
    return DelegationFailure(
        kind="unknown_target", detail=f"'{target_agent_id}' is not a known sub-agent"
    )


_HEADLINES = {
    "exception": "the child agent stopped with an error.",
    "interrupted": "the daemon stopped while the child was working (reload or shutdown).",
}


def _headline(task: BackgroundTask, failure: DelegationFailure) -> str:
    if failure.kind == "timeout":
        return f"the child agent ran out of time ({task.timeout_seconds}s) before finishing."
    if failure.kind == "max_iterations":
        return f"the child agent used all {task.max_iterations} iterations without a final answer."
    if failure.kind == "unknown_target":
        return f"'{task.target_agent_id}' is not a known sub-agent."
    return _HEADLINES[failure.kind]


def render_failure(
    task: BackgroundTask, failure: DelegationFailure, *, closing_report: str = ""
) -> str:
    """Mensaje ``[bg-N] failed (...)`` que recibe el padre. Las líneas sin dato se omiten.

    ``closing_report`` es lo que entregó un hijo que agotó sus iteraciones: va entero al final.
    """
    header = f"[{task.id}] failed ({failure.kind}): {_headline(task, failure)}"
    if failure.kind == "unknown_target":
        # Nunca corrió: no hay presupuesto gastado ni transcript que inspeccionar.
        return header

    lines = [
        header,
        f"- agent: {task.target_agent_id}",
        f"- budget: {task.timeout_seconds}s / {task.max_iterations} iterations"
        f" — used {failure.elapsed_seconds}s / {failure.iterations_used} iterations",
    ]
    if failure.last_step and not closing_report:  # con informe, el último paso ES el informe
        lines.append(f"- last step: {failure.last_step}")
    if failure.in_flight_tool is not None:
        tool = failure.in_flight_tool
        lines.append(
            f"- tool call in flight: {tool.name}({tool.arguments_preview})"
            f" — {_UNKNOWN_EFFECT}. Verify before retrying."
        )
    if failure.not_started_tools:
        lines.append(f"- not started: {', '.join(failure.not_started_tools)}")
    if failure.kind in ("exception", "interrupted"):
        # En timeout/max_iterations el titular ya lo explica; el detalle sería ruido.
        lines.append(f"- error: {failure.detail}")
    if task.workdir is not None:
        # Lo que el hijo alcanzó a producir sigue ahí: el padre puede rescatarlo (REQ-BGW-10).
        lines.append(
            f"- workdir: {relative_path(task.workdir)} — partial outputs may be there; "
            "inspect lists its contents."
        )
    lines.append(
        f"Inspect the full transcript with background_tasks(action=inspect, task_id={task.id})."
    )
    if closing_report:
        partial = incomplete_result(closing_report, "The child ran out of iterations.")
        lines += ["", partial.summary]
        if partial.details:
            lines += ["", partial.details]
    return "\n".join(lines)


_CUT_REASONS = {"timeout": "ran out of time", "max_iterations": "ran out of iterations"}


def resumed_after_cut(failure: DelegationFailure, instructions: str) -> str:
    """Lo que lee el hijo al continuar un tramo cortado: por qué se cortó y qué hacer ahora."""
    return (
        f"[Your previous run was cut off: you {_CUT_REASONS[failure.kind]}. Everything above is "
        f"what you already did. Continue from there.]\n\n{instructions}"
    )


def how_to_continue(task: BackgroundTask) -> str:
    """Cómo sigue una task que puede continuar; si otra reanudación pide al operador, lo dice."""
    call = f'delegate(resume="{task.id}", task="<answer or instructions>"'
    if task.resume_block is None:
        return (
            f"It keeps all its work. Continue it with {call}) — do NOT start a new delegation "
            "for it."
        )
    cause = (
        f"it was already resumed {task.resume_count} times (limit {RESUME_LIMIT})"
        if task.resume_block == "resume_limit_reached"
        else f"its last {STALL_LIMIT} resumes made no progress at all"
    )
    return (
        f"You cannot resume it on your own: {cause}. Explain to the user what happened and ask "
        f"whether to continue. Only if the user says yes, call {call}, force_resume=true) in the "
        "turn of that reply."
    )


def resume_note(task: BackgroundTask, *, can_continue: bool, paused: bool) -> str:
    """Pie de un ``[bg-N]``: cuántas veces se reanudó y cómo seguir. Vacío si no aporta."""
    parts = []
    if task.resume_count > RESUME_LIMIT:
        parts.append(f"Resumed {task.resume_count} times (limit {RESUME_LIMIT}).")
    elif task.resume_count:
        parts.append(f"Resumed {task.resume_count} of {RESUME_LIMIT} times.")
    # Una pausa normal ya trae cómo responderla.
    if can_continue and (not paused or task.resume_block is not None):
        parts.append(how_to_continue(task))
    return " ".join(parts)


def _quoted_prompt(task: BackgroundTask) -> str:
    return f'"{_preview(task.prompt, _PROMPT_PREVIEW_MAX)}"'


def _how_long_ran(task: BackgroundTask) -> str:
    if task.run_started_at is None:
        return "never started (it was queued)"
    if task.finished_at is None:
        return "was running when it was cut off"
    seconds = int((task.finished_at - task.run_started_at).total_seconds())
    segment = f"was running for {seconds}s"
    if task.iterations_used is not None:
        plural = "" if task.iterations_used == 1 else "s"
        segment += f", {task.iterations_used} iteration{plural}"
    return segment


def _interrupted_line(task: BackgroundTask) -> str:
    parts = [
        f"- {task.id} → {task.target_agent_id}",
        _how_long_ran(task),
        _quoted_prompt(task),
    ]
    failure = task.failure
    if failure is not None and failure.last_step:
        parts.append(f"last step: {failure.last_step}")
    if failure is not None and failure.in_flight_tool is not None:
        parts.append(f"tool call in flight: {failure.in_flight_tool.name} — {_UNKNOWN_EFFECT}")
    parts.extend(_workdir_suffix(task))
    return " | ".join(parts)


def _workdir_suffix(task: BackgroundTask) -> list[str]:
    """Pieza ``workdir: dwss/<n>/`` de la línea de una task, o nada si no tiene."""
    return [f"workdir: {relative_path(task.workdir)}"] if task.workdir is not None else []


def _swept_delivery_line(task: BackgroundTask) -> str:
    return " | ".join(
        [
            f"- {task.id} → {task.target_agent_id}",
            "finished, but its delivery was interrupted (it may or may not have reached you)",
            _quoted_prompt(task),
            f"retrieve its result with background_tasks(action=cancel, task_id={task.id})",
            *_workdir_suffix(task),
        ]
    )


def _ids(tasks: list[BackgroundTask]) -> str:
    return ", ".join(t.id for t in tasks)


def render_interruption_warning(
    interrupted: list[BackgroundTask], swept_deliveries: list[BackgroundTask]
) -> str:
    """Aviso ÚNICO que se le manda al padre tras un restart (REQ-BGD-11).

    ``interrumpidas`` son las que el restart cortó a medias; ``swept_deliveries`` las
    que habían terminado pero cuya entrega quedó a medias (``delivering`` →
    ``delivery_failed``): su resultado está guardado y se recupera con ``cancel``. Van
    en un bloque aparte porque no son lo mismo: ahí no se perdió trabajo, se perdió
    la certeza de que llegó.
    """
    if not interrupted and not swept_deliveries:
        raise ValueError("render_aviso_interrupcion: no hay nada que avisar")

    blocks: list[str] = []
    if interrupted:
        blocks.append(
            f"[{_ids(interrupted)}] interrupted: the daemon restarted or reloaded while "
            "these background delegations were in progress. They will NOT deliver a result "
            "on their own.\n" + "\n".join(_interrupted_line(t) for t in interrupted)
        )
    if swept_deliveries:
        blocks.append(
            f"[{_ids(swept_deliveries)}] finished, result not delivered: the daemon stopped "
            "while handing their result over.\n"
            + "\n".join(_swept_delivery_line(t) for t in swept_deliveries)
        )

    closing = (
        "Inspect any of them with background_tasks(action=inspect, task_id=...). "
        "Tell the user what was lost."
    )
    if interrupted:
        closing += (
            " Relaunch only if it is still needed and safe: a relaunch repeats any side effects."
        )
    return "\n".join(blocks) + "\n" + closing
