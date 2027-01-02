"""
run_tool_loop — helper compartido para el loop de tool calls.

Delegation-agnostic: no sabe nada de depth, recursión ni delegación.
Solo ejecuta el loop LLM ↔ tools hasta obtener respuesta final o
alcanzar el límite de iteraciones.

Usado por:
- RunAgentUseCase (conversational)
- RunAgentOneShotUseCase (one-shot / delegation child)

Contrato con el provider:
- ``ILLMProvider.complete()`` devuelve ``LLMResponse`` con ``text_blocks``
  y ``tool_calls`` separados. Si ``tool_calls`` está vacío → la respuesta
  es final y retornamos el texto. Si hay tool_calls, ejecutamos las tools
  y seguimos iterando.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from inaki.kernel.domain.inflight import IInflightSource, InflightFromHistory
from inaki.kernel.domain.tool_privilege import operation_goal, privilege_rejection
from inaki.kernel.ports.channel_port import (
    IIntermediateSink,
    NullIntermediateSink,
)
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.kernel.ports.scope_registry_port import IScopeRegistry, Scope
from inaki.kernel.ports.tool_port import IToolExecutor, ToolResult
from inaki.kernel.ports.turn_tracer_port import ITurnTracer, NullTurnTracer
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.message import Message, Role

logger = logging.getLogger(__name__)


# Instrucción de cierre tras un kill-switch (/stop). En INGLÉS por convención
# (system-prompts-language). Se appendea como mensaje user sintético SOLO en
# working_messages (jamás se persiste) para forzar una última respuesta SIN
# tools que le cuente al usuario dónde quedó el trabajo.
_CANCEL_WRAPUP_INSTRUCTION = (
    "The user has requested to STOP this task immediately (kill-switch). Do NOT do any "
    "further work. Reply with a brief summary: what was completed so far, what was left "
    "unfinished, and where any partial results live (file paths, task ids). Keep it short."
)

# ``close_at_limit``: aviso y cierre de un turno que agota sus iteraciones. Como la
# instrucción de /stop, viven solo en working_messages: nunca se persisten ni se graban.
_LIMIT_NOTICE = (
    "[system] You have {left} iterations left for this task. Start wrapping up: finish only "
    "what is essential, save any partial work, and give your final answer before they run "
    "out. State clearly what is still missing."
)
_LIMIT_CLOSING_INSTRUCTION = (
    "[system] You have used all your iterations and cannot call any more tools. Give your "
    "final answer NOW, in the output format you were asked for, with everything you have "
    "found or produced so far, in full. State what is unfinished or unverified, and where any "
    "partial results live (file paths). Do not present missing work as done."
)


def _limit_notice_at(max_iterations: int) -> int:
    """Con cuántas iteraciones restantes se avisa: un 10%, y como mínimo 2."""
    return max(2, max_iterations // 10)


# Resultado sintético para las tool calls de un batch que quedaron sin ejecutar
# cuando el kill-switch cortó a mitad. Mantiene el pairing protocolar
# assistant+tool_calls ↔ tool results (sin esto, el provider tira 400).
_CANCELLED_TOOL_RESULT = "NOT EXECUTED — the user cancelled the task (kill-switch)."

# Resultado de la tool que el /stop cortó a mitad. NUNCA decir que no se ejecutó: pudo
# dejar efectos, y el LLM tiene que contarlo así en el resumen de cierre.
_INTERRUPTED_TOOL_RESULT = (
    "INTERRUPTED — the user stopped the task while this tool was running (kill-switch). "
    "It may have partially run: its effects are unknown until checked."
)

# Cuánto se espera a que una tool cortada limpie (matar su proceso, cerrar conexiones)
# antes de cerrar el turno sin ella.
_INTERRUPT_GRACE_SECONDS = 5.0

# Tools que no soltaron dentro de la gracia. La referencia evita que el event loop las
# recolecte a medio limpiar; cada una sale sola al terminar.
_abandoned: set[asyncio.Task[ToolResult]] = set()

# Rechazo de una operación que deja rastro (`ITool.trace_operations`) en un turno que
# no puede dejarlo: la conversación efímera no se guarda en el servidor, así que
# escribir memoria, agendar o delegar en background dejaría algo que no le pertenece.
_TRACE_REJECTION = (
    "SIN RASTRO — {objective} deja rastro fuera de esta conversación, y esta conversación "
    "es efímera (no se guarda en el servidor): NO la vuelvas a llamar. Decile al usuario "
    "que para eso abra una sesión persistente."
)

# Rechazo de una tool que el caller no le dio a este turno (``can_run``). La schema oculta
# no alcanza: el modelo puede nombrar una tool que no ve, y el executor las conoce todas.
_NOT_GRANTED_REJECTION = (
    "NO DISPONIBLE — la tool '{name}' no está entre las que te dieron para esta tarea: NO la "
    "vuelvas a llamar. Seguí con las que tenés; si sin ella no podés terminar, decilo en tu "
    "resultado."
)


# Rechazo de una llamada que vale una vez por mensaje del operador (``ITool.spends_user_message``).
_MESSAGE_SPENT_REJECTION = (
    "YA USADO — {objective} vale una sola vez por cada mensaje del usuario, y en este turno ya se "
    "usó. NO la vuelvas a llamar: contale cómo va y esperá a que te lo pida de nuevo."
)


# Tope de veces que un drain in-flight puede resetear el contador de iteraciones
# en un mismo turno. Sin tope, un usuario impaciente que manda N mensajes
# ("hola?", "seguís ahí?") mientras el turno corre le regala N × max_iterations
# de runway al loop → turnos de minutos que parecen colgados (reporte real:
# 6 mensajes → ~30 iteraciones → 8.5 min en una Pi). Tras este tope, los
# mensajes drenados se siguen incorporando pero el contador avanza normal, así
# el turno termina en tiempo acotado. Ver `in-flight-message-injection`.
_MAX_INFLIGHT_ITER_RESETS = 3


async def _drain_new_user_messages(
    inflight: IInflightSource | None, sink: IIntermediateSink
) -> list[Message]:
    """Mensajes ``role=user`` llegados desde el último checkpoint.

    La fuente decide de dónde salen: ``history.db`` con cursor por rowid
    monotónico (turno persistente) o una cola en memoria (turno efímero). Sin
    fuente, el loop corre en modo legacy (sin in-flight injection).

    A los que estaban esperando (``delivery``) se los cuenta al sink: ya son del agente.
    """
    if inflight is None:
        return []
    drained = await inflight.pending()
    waiting = [m for m in drained if m.delivery is not None]
    if waiting:
        await sink.messages_taken(waiting)
    return drained


def _written_by_user(drained: list[Message]) -> int:
    """Cuántos escribió la persona: un ``[bg-N]`` o un aviso del scheduler no cuentan."""
    return sum(1 for m in drained if m.origin is None)


async def _cancel_requested(
    scope_registry: IScopeRegistry | None,
    scope: Scope | None,
) -> bool:
    """``True`` si hay un kill-switch pendiente para el scope del turno."""
    if scope_registry is None or scope is None:
        return False
    return await scope_registry.is_cancel_requested(scope)


def _forget_abandoned(task: asyncio.Task[ToolResult]) -> None:
    _abandoned.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning(
            "[kill-switch] la tool abandonada terminó con %s", type(task.exception()).__name__
        )


async def _await_cleanup(running: asyncio.Task[ToolResult], tool_name: str) -> None:
    """Espera, como mucho la gracia, a que una tool ya cancelada termine de limpiar."""
    await asyncio.wait({running}, timeout=_INTERRUPT_GRACE_SECONDS)
    if not running.done():
        logger.warning("[kill-switch] la tool '%s' no soltó tras el corte", tool_name)
        _abandoned.add(running)
        running.add_done_callback(_forget_abandoned)


def _stopped_result(tool_name: str, output: str) -> ToolResult:
    return ToolResult(tool_name=tool_name, output=output, success=False, error="interrupted")


async def _execute_tool(
    tools: IToolExecutor,
    tool_name: str,
    kwargs: Mapping[str, Any],
    *,
    operator: bool,
    scope_registry: IScopeRegistry | None,
    scope: Scope | None,
) -> tuple[ToolResult, bool]:
    """Ejecuta la tool; ``(resultado, True)`` si un /stop la cortó o no la dejó empezar.

    Una tool interrumpible corre a la vez que la espera del /stop. Las demás (y los turnos
    sin kill-switch) se esperan sin más: el /stop las encuentra al terminar.
    """
    if scope_registry is None or scope is None:
        return await tools.execute(tool_name, kwargs, operator=operator), False
    # Entre el chequeo del batch y acá se avisó al canal: el /stop pudo llegar ahí.
    if await scope_registry.is_cancel_requested(scope):
        return _stopped_result(tool_name, _CANCELLED_TOOL_RESULT), True
    if not tools.interruptible(tool_name, kwargs):
        return await tools.execute(tool_name, kwargs, operator=operator), False

    running = asyncio.create_task(tools.execute(tool_name, kwargs, operator=operator))
    stop = asyncio.create_task(scope_registry.wait_cancel(scope))
    cut = False
    try:
        await asyncio.wait({running, stop}, return_when=asyncio.FIRST_COMPLETED)
        if not running.done():
            cut = True
            running.cancel()
            await _await_cleanup(running, tool_name)
    except asyncio.CancelledError:
        # Cancelan el turno ENTERO (apagado, timeout): la tool es una task aparte y no se
        # entera sola. Si ya estaba limpiando por un /stop, un segundo corte le rompería
        # la limpieza.
        if not cut:
            running.cancel()
        await _await_cleanup(running, tool_name)
        raise
    finally:
        stop.cancel()

    if not cut:
        return running.result(), False
    # Cortada, pero alcanzó a terminar bien: su resultado es el real. Un fallo a esta
    # altura es el corte (o su limpieza), no un error de la tool.
    if running.done() and not running.cancelled() and running.exception() is None:
        result = running.result()
        if result.success:
            return result, False
    return _stopped_result(tool_name, _INTERRUPTED_TOOL_RESULT), True


def _with_real_names(
    tool_calls: list[dict], *, tools: IToolExecutor, reachable: set[str], agent_id: str
) -> list[dict]:
    """Cambia los alias (``ITool.aliases``) por el nombre real, sin mutar la respuesta.

    Solo hacia tools de ``reachable`` (las visibles y las del page-in): un subagente con
    la lista de tools recortada no puede llegar por un alias a una que no se le ofreció.
    """
    if not reachable:
        return tool_calls
    renamed: list[dict] = []
    for tc in tool_calls:
        function = tc.get("function", {})
        called = function.get("name", "")
        real = called if called in reachable else tools.resolve_name(called)
        if real != called and real in reachable:
            logger.info("[alias] '%s' → '%s' (agent=%s)", called, real, agent_id)
            tc = {**tc, "function": {**function, "name": real}}
        renamed.append(tc)
    return renamed


def _account_inflight_drain(
    *,
    checkpoint: str,
    count: int,
    iteration: int,
    inflight_resets: int,
    agent_id: str,
) -> tuple[int, int, bool]:
    """Contabiliza un drain no vacío. Devuelve ``(iteration, resets, reseteó)``.

    Un drain resetea el contador de iteraciones para que el mensaje recién
    incorporado tenga runway completo, pero solo hasta
    ``_MAX_INFLIGHT_ITER_RESETS`` veces por turno; pasado el tope el mensaje se
    incorpora igual y el contador avanza normal. Los TRES checkpoints comparten
    esta contabilidad: tenerla en tres copias era garantía de que iban a
    divergir, y de esa contabilidad depende que el loop termine.
    """
    if inflight_resets < _MAX_INFLIGHT_ITER_RESETS:
        logger.info(
            "[in-flight] drain checkpoint=%s count=%d agent_id=%s iter_reset_from=%d",
            checkpoint,
            count,
            agent_id,
            iteration,
        )
        return 0, inflight_resets + 1, True
    logger.warning(
        "[in-flight] drain checkpoint=%s count=%d agent_id=%s — reset cap (%d) "
        "alcanzado, el contador avanza para acotar el turno",
        checkpoint,
        count,
        agent_id,
        _MAX_INFLIGHT_ITER_RESETS,
    )
    return iteration, inflight_resets, False


async def _reroute_visible_tools(
    *,
    reroute_tools: Callable[[str], Awaitable[list[dict]]] | None,
    drained: list[Message],
    tool_schemas: list[dict],
    visible_names: set[str],
    budget: int,
    agent_id: str,
) -> int:
    """Suma al set visible las tools que el texto drenado in-flight hace relevantes.

    El semantic routing corre UNA sola vez por turno, con la query del PRIMER
    mensaje. Si el mensaje in-flight cambia de tema, las tools visibles siguen
    siendo las del tema viejo y el LLM no tiene con qué atenderlo (el page-in
    solo lo salva si ADIVINA el nombre de una tool que no está viendo). Acá
    re-ruteamos con el texto drenado y UNIMOS el resultado.

    NUNCA reemplazamos el set: el turno ya tiene trabajo en vuelo con las tools
    viejas y sacárselas a mitad de camino garantiza una tool call fallida.

    ``budget`` es cuántos schemas EXTRA quedan permitidos en el turno — un set
    visible que crece sin techo degrada la selección del LLM. Devuelve cuántos
    se agregaron. Un fallo del re-routing (embedder caído) se loguea y sigue:
    perder el turno entero sería peor que perder las tools nuevas.
    """
    if reroute_tools is None or budget <= 0:
        return 0
    text = "\n".join(m.content for m in drained if m.content).strip()
    if not text:
        return 0
    try:
        candidates = await reroute_tools(text)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "[in-flight] reroute de tools falló (agent=%s): %s", agent_id, type(exc).__name__
        )
        logger.debug("[in-flight] reroute de tools falló: %s", exc)
        return 0

    added = 0
    for sch in candidates:
        name = sch.get("function", {}).get("name", "")
        if not name or name in visible_names:
            continue
        if added >= budget:
            logger.warning(
                "[in-flight] reroute: presupuesto de %d tools extra agotado — "
                "'%s' NO se agrega al set visible (agent=%s)",
                budget,
                name,
                agent_id,
            )
            break
        tool_schemas.append(sch)
        visible_names.add(name)
        added += 1
        logger.info(
            "[in-flight] reroute: tool '%s' agregada al set visible (agent=%s)",
            name,
            agent_id,
        )
    return added


async def run_tool_loop(
    *,
    llm: ILLMProvider,
    tools: IToolExecutor,
    messages: list[Message],
    system_prompt: str,
    tool_schemas: list[dict],
    max_iterations: int,
    circuit_breaker_threshold: int,
    agent_id: str,
    intermediate_sink: IIntermediateSink | None = None,
    request_delay_seconds: float = 0.0,
    history_store: IHistoryStore | None = None,
    scope: Scope | None = None,
    history_cursor: int | None = None,
    inflight: IInflightSource | None = None,
    tool_trace: list[Message] | None = None,
    page_in_schemas: list[dict] | None = None,
    scope_registry: IScopeRegistry | None = None,
    persist_message: Callable[[Message], Awaitable[None]] | None = None,
    reroute_tools: Callable[[str], Awaitable[list[dict]]] | None = None,
    reroute_max_extra_tools: int = 0,
    tracer: ITurnTracer | None = None,
    operator_turn: bool = False,
    without_trace: bool = False,
    close_at_limit: bool = False,
    can_run: Callable[[str], bool] | None = None,
) -> str:
    """
    Ejecuta el loop LLM + tool-dispatch hasta obtener respuesta final o
    alcanzar `max_iterations`.

    Args:
        llm: Proveedor LLM (ILLMProvider).
        tools: Ejecutor de tools (IToolExecutor).
        messages: Historial de mensajes de entrada (no se muta el original).
        system_prompt: Prompt de sistema a pasar al LLM.
        tool_schemas: Schemas de tools disponibles para el LLM.
        max_iterations: Límite de iteraciones del loop.
        close_at_limit: avisa al modelo cuando le quedan pocas iteraciones y, al agotarlas,
            le pide SIEMPRE un informe con lo que tenga (``closing_report`` del error). Es
            para turnos cuyo trabajo solo sale por la respuesta final: una delegación.
        circuit_breaker_threshold: Número de fallos de una tool antes de abrir el circuit breaker.
        agent_id: ID del agente (solo para logging).
        request_delay_seconds: Espera (segundos) antes de cada ``llm.complete()``
            EXCEPTO la primera del turno. Espacia las llamadas encadenadas al
            provider para no saturar su rate limiter cuando el modelo hace varias
            tool calls seguidas. Default ``0.0`` → sin throttle (comportamiento
            legacy). El valor de producción llega desde ``config.llm.request_delay_seconds``.
        history_store: Si se provee junto con ``scope`` y ``history_cursor``, el
            loop drena mensajes ``role=user`` aparecidos en history.db entre
            iteraciones (feature ``in-flight-message-injection``). Cuando hay
            drain no-vacío, el contador de iteraciones se resetea a 0. Default
            ``None`` → comportamiento legacy (loop ciego al historial externo).
        scope: Tupla ``(agent_id, channel, chat_id)`` del turno. Requerido junto
            con ``history_store`` para activar la drainage. Default ``None``.
        history_cursor: Rowid de la última fila de history.db que el turno YA
            tiene en su contexto (típicamente el id del user message recién
            persistido). El drain devuelve solo filas ``role=user`` con id
            mayor — inmune a la ventana ``max_messages`` y al coalesce (el
            diseño anterior contaba users sobre ``load()`` ventaneado y quedaba
            ciego con la ventana llena). Default ``None`` → el loop bootstrapea
            el cursor con ``last_row_id`` del scope al arrancar (drainage sigue
            activa si hay ``history_store`` + ``scope``).
        inflight: Fuente de drain inyectable (``IInflightSource``), para un turno
            que no persiste en history.db (efímero: ``InflightQueue``). Mismos
            checkpoints A, B y C que la fuente persistida. Excluyente con
            ``history_store``: pasar las dos es ``ValueError``. Default ``None``.
        tool_trace: Acumulador opcional (feature persist-tool-calls). Si se provee
            una lista, el loop le appendea —en orden— cada mensaje ``assistant``
            con tool_calls y cada mensaje ``tool`` (resultado o circuit-open) que
            genera durante el turno. El caller (``RunAgentUseCase``) es dueño de la
            lista y la persiste tras el loop, así que queda completa aun si el turno
            corta por ``ToolLoopMaxIterationsError`` (mismo patrón que
            ``RecordingIntermediateSink``). Default ``None`` → no se acumula nada
            (one-shot sin ``recorder`` y modo legacy). El one-shot de una delegación
            background pasa ``recorder.trace`` para conservar las tool calls sin par. NO incluye los mensajes ``user``
            drenados in-flight (esos ya están persistidos por el inbound adapter).
        page_in_schemas: Catálogo COMPLETO de schemas para el page-in de tools
            (feature ``tool-page-in``). Si el LLM llama una tool que no está en
            ``tool_schemas`` (el set visible que dejó el semantic routing) pero
            SÍ existe en este catálogo, su schema se agrega al set visible para
            las iteraciones siguientes — como un fallo de página que se resuelve
            trayendo la página a memoria. La ejecución en sí ya funcionaba (el
            executor conoce todas las tools registradas); lo que faltaba era que
            el LLM viera el contrato de argumentos en las llamadas posteriores.
            Default ``None`` → deshabilitado. Los subagentes one-shot NO lo
            pasan a propósito: su set visible está acotado por ``tools.allowed``
            (REQ-OS-5) y la exclusión de ``delegate`` (REQ-DG-9) — el page-in
            los dejaría escapar del sandbox.
        scope_registry: Registry de scopes para el kill-switch (feature
            ``turn-kill-switch``). Si se provee junto con ``scope``, el loop
            consulta ``is_cancel_requested(scope)`` en el checkpoint A y antes
            de CADA tool del batch: ante una cancelación (comando ``/stop``),
            las tools restantes del batch reciben un resultado sintético (el
            pairing protocolar se preserva), el loop corta (también a mitad de
            la tool en curso, si es ``interruptible``), y una última
            llamada SIN tools le pide al LLM un resumen de dónde quedó el
            trabajo. La cancelación es MECÁNICA — no depende de que el LLM
            interprete nada. Default ``None`` → sin kill-switch (one-shot,
            legacy).
        persist_message: Callback de persistencia INCREMENTAL (feature
            ``incremental-persist``). Si se provee, el loop lo invoca con cada
            mensaje del rastro (assistant+tool_calls, tool results, circuit-open
            y results sintéticos de cancelación) EN el momento en que se genera
            — el historial refleja el turno en vivo y un crash del daemon no
            pierde el trabajo ya narrado. Lo pasa ``RunAgentUseCase`` en
            turnos que NO pueden terminar en ``__SKIP__`` (``skip_marker is
            None``, decidido al inicio); los turnos skip-capaces siguen con el
            batch post-loop del caller. ``RunAgentUseCase`` pasa uno u otro
            junto con ``tool_trace``; el one-shot de una delegación background
            pasa AMBOS (``recorder.trace`` y ``recorder``) porque el transcript
            durable necesita lo escrito en vivo y el rastro para detectar tool
            calls sin par. El loop tolera ambos. Default ``None`` → sin
            persistencia incremental.
        reroute_tools: Callback de re-routing semántico para el texto drenado
            in-flight. Recibe el texto de los mensajes recién drenados y
            devuelve los schemas que ese texto hace relevantes; el loop los UNE
            al set visible (ver ``_reroute_visible_tools``). El caller es dueño
            de la política (bypass por input corto, routing inactivo,
            ``tools_override``) — el loop solo une. Default ``None`` → el set
            visible queda congelado con el routing inicial del turno.
        reroute_max_extra_tools: Techo de schemas EXTRA que el re-routing puede
            sumar en TODO el turno. Sin techo, varios drains inflan el set
            visible y degradan la selección del LLM. Default ``0`` → el
            re-routing no agrega nada aunque haya callback.

        tracer: Trazas del modo debug (``ITurnTracer`` ya bindeado al turno por
            el caller). El loop emite ``llm.response`` por cada llamada al
            provider y ``tool.call``/``tool.result`` por cada tool. Solo
            observa: no cambia el flujo. Default ``None`` → tracer nulo.
        turno_de_operador: True si el canal atribuyó este turno al operador
            (``RunAgentUseCase.execute(es_operador=True)``). Sin él, una tool que
            declara ``requires_operator`` se rechaza ANTES de ejecutarse. Default
            ``False`` (falla cerrado): el one-shot de la delegación no lo pasa, así
            que un hijo nunca hereda el privilegio del turno del padre.
        can_run: Si devuelve ``False`` para el nombre de una tool, la llamada se rechaza sin
            ejecutarla, esté o no en ``tool_schemas``. Lo pasa el one-shot para que
            ``tools.allowed`` y la exclusión de ``delegate`` valgan al ejecutar y no solo al
            mostrar. Default ``None`` → sin restricción (el agente principal: routing y
            page-in eligen qué se muestra, no qué se permite).
        sin_rastro: True en un turno que no puede dejar rastro fuera de la
            conversación (el efímero). Una llamada que ``tools.leaves_trace``
            reporta (escribir memoria, agendar, delegar en background) se rechaza
            ANTES de ejecutarse, en la misma puerta que el privilegio. Default
            ``False``: no se consulta.

    Returns:
        El texto de respuesta final del LLM (sin tool calls).

    Raises:
        ToolLoopMaxIterationsError: Si se alcanzan `max_iterations` sin obtener
            respuesta final. El atributo `.last_response` contiene el último texto
            del LLM en ese momento.
    """
    sink: IIntermediateSink = intermediate_sink or NullIntermediateSink()
    tracer = tracer or NullTurnTracer()
    working_messages = list(messages)
    failure_counts: dict[str, int] = {}
    tripped: set[str] = set()
    last_text: str = ""

    # tool-page-in: copia propia del set visible (no mutar la lista del caller)
    # + índice del catálogo completo para resolver fallos de página. Con
    # ``page_in_schemas=None`` el feature queda inerte (one-shot, legacy).
    # Los lookups usan .get() porque el loop no impone la forma OpenAI del
    # schema — callers de test pasan dicts sueltos.
    #
    # Orden determinista por nombre: el routing entrega las tools por score, así
    # que el MISMO set puede llegar en otro orden de un turno al siguiente. Las
    # tools son lo primero del prefijo que cachean los providers (Anthropic las
    # renderiza antes que el system): otro orden ⇒ otro prefijo ⇒ cache miss de
    # TODO. Lo que se suma a mitad de turno (page-in, re-routing) va al final,
    # para no mover lo que ya estaba.
    tool_schemas = sorted(tool_schemas, key=lambda sch: sch.get("function", {}).get("name", ""))
    visible_names = {sch.get("function", {}).get("name", "") for sch in tool_schemas}
    page_in_by_name: dict[str, dict] | None = (
        {name: sch for sch in page_in_schemas if (name := sch.get("function", {}).get("name", ""))}
        if page_in_schemas is not None
        else None
    )

    # Cursor de drainage (in-flight-message-injection): toda fila role=user de
    # history.db con id > cursor se inyecta al loop en los checkpoints. El
    # caller idealmente lo pasa apuntando a la última fila que el turno ya
    # tiene en contexto (el id del user_msg recién persistido — baseline
    # exacto); si no, se bootstrapea acá con MAX(id) del scope: nada anterior
    # al arranque del loop es "nuevo".
    if inflight is not None and history_store is not None:
        raise ValueError(
            "run_tool_loop: `inflight` y `history_store` son dos fuentes de drain; pasá una sola"
        )
    inflight_source: IInflightSource | None = inflight
    if inflight_source is None and history_store is not None and scope is not None:
        inflight_source = await InflightFromHistory.create(history_store, scope, history_cursor)
    # Cuántas veces ya reseteamos el contador por un drain in-flight. Acotado por
    # _MAX_INFLIGHT_ITER_RESETS para que el turno no viva indefinidamente.
    inflight_resets = 0
    # Schemas extra que el re-routing in-flight ya sumó al set visible en este
    # turno, contra el techo `reroute_max_extra_tools`.
    reroute_extra_used = 0

    # Kill-switch (/stop): cuando pasa a True, el loop corta y salta al wrap-up
    # (una última llamada SIN tools para resumir dónde quedó el trabajo).
    cancelled = False

    # El provider activa thinking mode: se AVISA una vez por turno y el sink
    # decide si lo muestra (capacidad del outbound, ``shows_thinking``). Es
    # feedback efímero: no persiste en DB ni se broadcastea.
    if llm.thinking_active:
        await sink.thinking()

    # Throttle del provider: una vez que hicimos al menos una llamada en este
    # turno, espaciamos las siguientes ``request_delay_seconds`` para no saturar
    # el rate limiter cuando el modelo encadena tool calls. La PRIMERA llamada no
    # se demora. El flag es independiente del contador de iteraciones (que se
    # resetea con el drain in-flight): lo que importa es si ya pegamos al provider.
    made_llm_call = False

    limit_noticed = not close_at_limit

    # Mensajes del operador que este turno todavía puede gastar. Un turno de operador siempre lo
    # abre una persona: los del scheduler y los de un ``[bg-N]`` nunca lo son.
    user_messages = 1 if operator_turn else 0

    iteration = 0
    while iteration < max_iterations:
        # Checkpoint A — drenar antes de llamar al LLM. Cualquier mensaje
        # role=user que el inbound adapter haya persistido en history mientras
        # estábamos ejecutando tools en la iteración previa se incorpora ahora
        # a working_messages y el LLM lo ve en la próxima llamada.
        drained = await _drain_new_user_messages(inflight_source, sink)
        if drained:
            working_messages.extend(drained)
            user_messages += _written_by_user(drained)
            reroute_extra_used += await _reroute_visible_tools(
                reroute_tools=reroute_tools,
                drained=drained,
                tool_schemas=tool_schemas,
                visible_names=visible_names,
                budget=reroute_max_extra_tools - reroute_extra_used,
                agent_id=agent_id,
            )
            iteration, inflight_resets, _ = _account_inflight_drain(
                checkpoint="A",
                count=len(drained),
                iteration=iteration,
                inflight_resets=inflight_resets,
                agent_id=agent_id,
            )

        # Kill-switch — checkpoint A: si hay un /stop pendiente, no gastamos ni
        # una llamada más al LLM en seguir trabajando; salimos directo al
        # wrap-up (working_messages termina en tool results completos o en
        # user, así que la llamada de cierre es protocolarmente válida).
        if await _cancel_requested(scope_registry, scope):
            logger.info("[kill-switch] cancel detectado (checkpoint A) agent=%s", agent_id)
            cancelled = True
            break

        # Sin trabajo previo (``iteration == 0``) no hay nada que cerrar todavía.
        left = max_iterations - iteration
        if not limit_noticed and iteration > 0 and left <= _limit_notice_at(max_iterations):
            working_messages.append(
                Message(role=Role.USER, content=_LIMIT_NOTICE.format(left=left))
            )
            limit_noticed = True

        if made_llm_call and request_delay_seconds > 0:
            await asyncio.sleep(request_delay_seconds)

        response = await llm.complete(
            working_messages,
            system_prompt,
            tools=tool_schemas if tool_schemas else None,
        )
        made_llm_call = True
        last_text = response.text
        tracer.trace(
            "llm.response",
            iteration=iteration,
            text=response.text,
            tool_calls=[tc.get("function", {}).get("name", "") for tc in response.tool_calls],
            thinking=response.thinking is not None,
        )

        if not response.tool_calls:
            # Checkpoint C — última chance de drenar antes de cerrar el turno.
            # Sin esto, todo lo que el usuario mandó MIENTRAS el LLM componía
            # esta respuesta quedaba huérfano: nadie lo drena y `mark_idle` no
            # re-chequea nada, así que el mensaje dormía en history.db hasta el
            # próximo turno del usuario — que ya había recibido el ACK "lo
            # incorporo a lo que estoy haciendo". El ACK mentía, y la ventana
            # no eran microsegundos sino toda la generación de la respuesta
            # final (segundos con un provider remoto). Con este checkpoint la
            # ventana residual sí es la que CLAUDE.md declara: los pocos ms que
            # van de acá hasta `mark_idle`.
            drained = await _drain_new_user_messages(inflight_source, sink)
            if not drained:
                return response.text

            # Llegó algo: esta respuesta deja de ser final y pasa a ser un
            # borrador de contexto. NO se emite al sink — el contrato es UNA
            # respuesta por turno (ver INFLIGHT_CLARIFICATIONS_SECTION) — y NO
            # se persiste: el usuario nunca la vio. Misma regla que __SKIP__,
            # no entregado ⇒ no persistido. Queda en working_messages para que
            # el LLM no pierda el trabajo que ya tenía redactado.
            if response.text.strip():
                working_messages.append(Message(role=Role.ASSISTANT, content=response.text))
            working_messages.extend(drained)
            user_messages += _written_by_user(drained)
            reroute_extra_used += await _reroute_visible_tools(
                reroute_tools=reroute_tools,
                drained=drained,
                tool_schemas=tool_schemas,
                visible_names=visible_names,
                budget=reroute_max_extra_tools - reroute_extra_used,
                agent_id=agent_id,
            )
            iteration, inflight_resets, reset = _account_inflight_drain(
                checkpoint="C",
                count=len(drained),
                iteration=iteration,
                inflight_resets=inflight_resets,
                agent_id=agent_id,
            )
            if not reset:
                # Tope de resets alcanzado: el contador DEBE avanzar o el turno
                # no termina nunca si el usuario sigue escribiendo.
                iteration += 1
            continue

        # Iteración con tool calls. El assistant puede haber emitido texto
        # narrando lo que va a hacer ("ok, voy a buscar esto...") junto
        # con los tool_calls en la MISMA respuesta. Ese texto se empuja al
        # sink inbound ANTES de ejecutar las tools para que el usuario vea
        # progreso en vivo, y se preserva también en el mensaje assistant
        # del contexto para que el propio LLM lo vea en la siguiente
        # iteración.
        for block in response.text_blocks:
            if block.strip():
                await sink.emit(block)
        # Antes de persistir: si el nombre inventado queda en el historial, el modelo se
        # copia a sí mismo en los turnos siguientes. ``provider_content`` no se toca: es
        # opaco, vive solo en este turno y empareja por id.
        tool_calls = _with_real_names(
            response.tool_calls,
            tools=tools,
            reachable=(visible_names | set(page_in_by_name or ())) - {""},
            agent_id=agent_id,
        )
        assistant_msg = Message(
            role=Role.ASSISTANT,
            content=response.text,
            tool_calls=tool_calls,
            thinking=response.thinking,
            provider_content=response.provider_content,
        )
        working_messages.append(assistant_msg)
        if tool_trace is not None:
            tool_trace.append(assistant_msg)
        if persist_message is not None:
            await persist_message(assistant_msg)

        for tc in tool_calls:
            tc_id = tc.get("id", "")
            tool_name = tc.get("function", {}).get("name", "")
            args_raw = tc.get("function", {}).get("arguments", "{}")
            try:
                kwargs = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
            except json.JSONDecodeError:
                kwargs = {}

            # Kill-switch — chequeo por tool: un /stop a mitad de un batch de
            # 3 búsquedas corta ANTES de la próxima ejecución. Las tools que
            # quedan sin ejecutar reciben un resultado sintético para preservar
            # el pairing protocolar (todo tool_call_id del assistant DEBE tener
            # su tool result, o el provider tira 400 en la llamada de cierre).
            if not cancelled and await _cancel_requested(scope_registry, scope):
                cancelled = True
                logger.info(
                    "[kill-switch] cancel detectado mid-batch (tool '%s' y siguientes "
                    "no se ejecutan) agent=%s",
                    tool_name,
                    agent_id,
                )
            if cancelled:
                cancel_msg = Message(
                    role=Role.TOOL,
                    content=_CANCELLED_TOOL_RESULT,
                    tool_call_id=tc_id,
                    tool_ok=False,
                )
                working_messages.append(cancel_msg)
                if tool_trace is not None:
                    tool_trace.append(cancel_msg)
                if persist_message is not None:
                    await persist_message(cancel_msg)
                continue

            if tool_name in tripped:
                logger.warning("Circuit breaker abierto para '%s' — llamada bloqueada", tool_name)
                circuit_msg = Message(
                    role=Role.TOOL,
                    content=(
                        f"CIRCUIT OPEN — esta tool ya falló "
                        f"{circuit_breaker_threshold} vez/veces en este turno. "
                        "NO la vuelvas a llamar. Respondé al usuario con lo que "
                        "sabés, o pedile ayuda para resolver el bloqueo."
                    ),
                    tool_call_id=tc_id,
                    tool_ok=False,
                )
                working_messages.append(circuit_msg)
                if tool_trace is not None:
                    tool_trace.append(circuit_msg)
                if persist_message is not None:
                    await persist_message(circuit_msg)
                continue

            # tool-page-in: el LLM llamó una tool que existe en el registry pero
            # el routing no la había hecho visible (caso real: el LLM decide
            # delegar a mitad del turno). La ejecución de abajo funciona igual
            # (el executor conoce todas las tools); acá agregamos su schema al
            # set visible para que las próximas llamadas al LLM vean el contrato
            # de argumentos completo.
            if (
                page_in_by_name is not None
                and tool_name not in visible_names
                and tool_name in page_in_by_name
            ):
                tool_schemas.append(page_in_by_name[tool_name])
                visible_names.add(tool_name)
                logger.info(
                    "[page-in] tool '%s' agregada al set visible (agent=%s)",
                    tool_name,
                    agent_id,
                )

            tracer.trace("tool.call", tool=tool_name, call_id=tc_id, args=kwargs)
            # Rechazo temprano de privilegio: el que cuenta es el del executor
            # (`tools.execute(..., operator=operator_turn)`), que ningún caller esquiva.
            # Este solo evita avisar "en curso" al canal por una llamada que no va a correr
            # y loguea el agente. El resultado sintético sigue el camino normal de abajo:
            # traza, historial, circuit breaker.
            privileged = tools.requires_operator(tool_name, kwargs)
            if can_run is not None and not can_run(tool_name):
                rejection = _NOT_GRANTED_REJECTION.format(name=tool_name)
                result = ToolResult(
                    tool_name=tool_name,
                    output=rejection,
                    success=False,
                    error=rejection,
                    retryable=False,
                )
                logger.warning(
                    "[tools] '%s' rechazada: no está entre las permitidas (agent=%s)",
                    tool_name,
                    agent_id,
                )
            elif privileged and not operator_turn:
                operation = tools.operation_of(tool_name, kwargs)
                rejection = privilege_rejection(tool_name, operation)
                result = ToolResult(
                    tool_name=tool_name,
                    output=rejection,
                    success=False,
                    error=rejection,
                    retryable=False,
                )
                logger.warning(
                    "[privilegio] '%s'%s rechazada: turno sin operador (agent=%s)",
                    tool_name,
                    f" (operación '{operation}')" if operation else "",
                    agent_id,
                )
            elif privileged and user_messages < 1 and tools.spends_user_message(tool_name, kwargs):
                rejection = _MESSAGE_SPENT_REJECTION.format(
                    objective=operation_goal(tool_name, tools.operation_of(tool_name, kwargs))
                )
                result = ToolResult(
                    tool_name=tool_name,
                    output=rejection,
                    success=False,
                    error=rejection,
                    retryable=False,
                )
                logger.warning(
                    "[privilegio] '%s' rechazada: ya gastó el mensaje del operador (agent=%s)",
                    tool_name,
                    agent_id,
                )
            elif without_trace and tools.leaves_trace(tool_name, kwargs):
                operation = tools.operation_of(tool_name, kwargs)
                rejection = _TRACE_REJECTION.format(objective=operation_goal(tool_name, operation))
                result = ToolResult(
                    tool_name=tool_name,
                    output=rejection,
                    success=False,
                    error=rejection,
                    retryable=False,
                )
                logger.info(
                    "[sin-rastro] '%s'%s rechazada: turno efímero (agent=%s)",
                    tool_name,
                    f" (operación '{operation}')" if operation else "",
                    agent_id,
                )
            else:
                # Aviso efímero alrededor de la ejecución REAL: el canal decide si
                # lo muestra ("process_photo · en curso"). Las rechazadas no corren.
                if intermediate_sink is not None:
                    await intermediate_sink.tool_started(tool_name)
                result, interrupted = await _execute_tool(
                    tools,
                    tool_name,
                    kwargs,
                    operator=operator_turn,
                    scope_registry=scope_registry,
                    scope=scope,
                )
                if privileged and result.success and tools.spends_user_message(tool_name, kwargs):
                    user_messages -= 1
                if interrupted:
                    cancelled = True
                    logger.info("[kill-switch] tool '%s' detenida agent=%s", tool_name, agent_id)
                if intermediate_sink is not None:
                    await intermediate_sink.tool_finished(tool_name, result.success)
            tracer.trace(
                "tool.result",
                tool=tool_name,
                call_id=tc_id,
                success=result.success,
                output=result.output,
            )
            result_msg = Message(
                role=Role.TOOL,
                content=result.output,
                tool_call_id=tc_id,
                tool_ok=result.success,
            )
            working_messages.append(result_msg)
            if tool_trace is not None:
                tool_trace.append(result_msg)
            if persist_message is not None:
                await persist_message(result_msg)
            # INFO sin contenido: los args y la salida llevan texto del usuario y del modelo.
            logger.info("Tool '%s' ejecutada: success=%s", tool_name, result.success)
            logger.debug(
                "Tool '%s' contenido: kwargs=%.200s, output=%.200s",
                tool_name,
                str(kwargs),
                result.output or "",
            )

            if result.success:
                failure_counts[tool_name] = 0
            elif not result.retryable:
                failure_counts[tool_name] = failure_counts.get(tool_name, 0) + 1
                if failure_counts[tool_name] >= circuit_breaker_threshold:
                    tripped.add(tool_name)
                    logger.warning(
                        "Circuit breaker DISPARADO para '%s' tras %d fallos no-retryable",
                        tool_name,
                        failure_counts[tool_name],
                    )

        # Kill-switch — el batch quedó completo (con resultados sintéticos si
        # cortó a mitad): salir al wrap-up sin drenar ni iterar más.
        if cancelled:
            break

        # Checkpoint B — drenar después de que TODO el batch de tool_calls esté
        # en working_messages. Si entre el LLM call y aquí el usuario mandó un
        # mensaje nuevo, lo vemos ahora y la próxima iteración del while lo
        # incorpora a la siguiente llamada al LLM.
        #
        # IMPORTANTE: nunca drenamos en medio del for-tc (entre tool calls
        # individuales). Eso violaría el contrato de los providers: la API de
        # OpenAI/DeepSeek requiere que todos los tool_result de un mismo
        # assistant(tool_calls) lleguen juntos antes del próximo mensaje.
        drained = await _drain_new_user_messages(inflight_source, sink)
        if drained:
            working_messages.extend(drained)
            user_messages += _written_by_user(drained)
            reroute_extra_used += await _reroute_visible_tools(
                reroute_tools=reroute_tools,
                drained=drained,
                tool_schemas=tool_schemas,
                visible_names=visible_names,
                budget=reroute_max_extra_tools - reroute_extra_used,
                agent_id=agent_id,
            )
            iteration, inflight_resets, reset = _account_inflight_drain(
                checkpoint="B",
                count=len(drained),
                iteration=iteration,
                inflight_resets=inflight_resets,
                agent_id=agent_id,
            )
            if reset:
                continue  # no incrementar: ya reseteamos, arrancamos iteración 1

        iteration += 1

    # -----------------------------------------------------------------------
    # Wrap-up del kill-switch: el turno fue cancelado por el usuario (/stop).
    # Una última llamada SIN tools con una instrucción de cierre sintética
    # (solo en working_messages, jamás persistida) para que el LLM resuma qué
    # completó, qué quedó a medias y dónde están los resultados parciales.
    # Best-effort: si el provider falla, devolvemos un cierre fijo — el turno
    # termina igual, que es lo que el usuario pidió.
    # -----------------------------------------------------------------------
    if cancelled:
        working_messages.append(Message(role=Role.USER, content=_CANCEL_WRAPUP_INSTRUCTION))
        try:
            if made_llm_call and request_delay_seconds > 0:
                await asyncio.sleep(request_delay_seconds)
            wrapup = await llm.complete(working_messages, system_prompt, tools=None)
            tracer.trace("llm.response", iteration="wrapup", text=wrapup.text, tool_calls=[])
            if wrapup.text.strip():
                return wrapup.text
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[kill-switch] wrap-up LLM call falló para '%s': %s — cierro con texto fijo",
                agent_id,
                type(exc).__name__,
            )
            logger.debug("[kill-switch] wrap-up LLM call falló: %s", exc)
        return "🛑 Tarea detenida a pedido del usuario."

    logger.warning("Máximo de iteraciones de tool calls alcanzado para '%s'", agent_id)

    # Recuperación: si la última iteración fue tool-only (sin texto), hacemos
    # una llamada final SIN tools para forzar al LLM a producir una explicación
    # textual de la situación. Esto evita que el caller reciba un string vacío
    # (que por ejemplo en Telegram dispara "Message text is empty") y le da al
    # usuario información accionable sobre por qué se agotó el loop.
    # Con ``close_at_limit`` se pide aunque haya texto: el de la última iteración es la
    # narración de lo que iba a hacer, no un informe de lo que hizo.
    closing_report = ""
    if close_at_limit:
        working_messages.append(Message(role=Role.USER, content=_LIMIT_CLOSING_INSTRUCTION))
    if close_at_limit or not last_text.strip():
        try:
            # Misma cortesía con el rate limiter: esta llamada sigue inmediata
            # a la última del loop, así que la espaciamos también.
            if request_delay_seconds > 0:
                await asyncio.sleep(request_delay_seconds)
            fallback = await llm.complete(
                working_messages,
                system_prompt,
                tools=None,
            )
            if close_at_limit:
                closing_report = fallback.text.strip()
            last_text = fallback.text if fallback.text.strip() else last_text
            tracer.trace("llm.response", iteration="fallback", text=last_text, tool_calls=[])
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Fallback LLM call tras max_iterations falló para '%s': %s",
                agent_id,
                type(exc).__name__,
            )
            logger.debug("Fallback LLM call tras max_iterations falló: %s", exc)

    raise ToolLoopMaxIterationsError(last_response=last_text, closing_report=closing_report)
