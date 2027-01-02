"""Tests unitarios de ``DelegateTool``: schema, encolado, ``input_files`` y ``resume``.

Lo que pasa con el hijo (resultado, timeout, iteraciones, fallos) es de la cola:
``test_background_queue*.py`` y ``test_failure_report.py``."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.agents.delegation.delegate_tool import DelegateTool
from inaki.kernel.domain.background_task import (
    EnqueuedTask,
    InputFilesRejected,
    ResumeOutcome,
)
from inaki.kernel.domain.delegation_result import DelegationResult
from inaki.kernel.ports.tool_port import ToolResult
from inaki.app.assembly import turn_context
from inaki.shared.channel_context import (
    TurnScope,
    reset_current_channel_context,
    reset_current_turn_scope,
    set_current_channel_context,
    set_current_turn_scope,
)

# ---------------------------------------------------------------------------
# Helpers & fixtures
# ---------------------------------------------------------------------------

_ALLOWED_TARGETS = ["specialist", "researcher"]
_MAX_ITERATIONS = 5
_TIMEOUT_SECONDS = 30
_AGENT_ID = "specialist"


# ---------------------------------------------------------------------------
# Tool metadata
# ---------------------------------------------------------------------------


def test_tool_name_is_delegate():
    """El name de la tool es 'delegate' — referenciado por REQ-DG-9."""
    assert DelegateTool.name == "delegate"


def test_tool_schema_required_fields():
    """Solo ``task`` es required: ``agent_id`` se valida en ``execute`` porque con
    ``resume`` no hace falta (REQ-BGD-12)."""
    schema = DelegateTool.parameters_schema
    assert schema["required"] == ["task"]
    assert "system_prompt" not in schema["required"]  # opcional


def test_tool_schema_has_system_prompt_optional():
    """system_prompt está en properties pero NO en required."""
    schema = DelegateTool.parameters_schema
    assert "system_prompt" in schema["properties"]
    assert "system_prompt" not in schema.get("required", [])


def test_schema_has_no_wait():
    """Delegar es siempre en background: el modelo no puede elegir congelar la conversación."""
    assert "wait" not in DelegateTool.parameters_schema["properties"]


# ---------------------------------------------------------------------------
# REQ-DG-10 — delegar encola y vuelve enseguida
# ---------------------------------------------------------------------------


def _make_async_tool(
    *,
    queue=None,
    caller_container=None,
    allowed_targets: list[str] | None = None,
) -> tuple[DelegateTool, MagicMock, MagicMock]:
    """Factory para tests del path async. Devuelve (tool, queue, caller_container)."""
    if queue is None:
        queue = MagicMock()
        queue.enqueue = AsyncMock(return_value=EnqueuedTask(task_id="bg-1"))
    if caller_container is None:
        caller_container = MagicMock()
        caller_container.get_turn_scope = MagicMock(return_value=None)
    tool = DelegateTool(
        allowed_targets=allowed_targets if allowed_targets is not None else _ALLOWED_TARGETS,
        max_iterations_per_sub=_MAX_ITERATIONS,
        timeout_seconds=_TIMEOUT_SECONDS,
        caller_agent_id="inaki",
        caller_container=caller_container,
        queue=queue,
    )
    return tool, queue, caller_container


async def test_default_async_invokes_queue_enqueue() -> None:
    """REQ-DG-10: delegar invoca `queue.enqueue` con el presupuesto del caller."""
    tool, queue, _ = _make_async_tool()

    await tool.execute(agent_id="researcher", task="investigá X")

    queue.enqueue.assert_awaited_once()
    kwargs = queue.enqueue.await_args.kwargs
    assert kwargs["caller_agent_id"] == "inaki"
    assert kwargs["target_agent_id"] == "researcher"
    assert kwargs["prompt"] == "investigá X"
    assert kwargs["system_prompt"] is None
    # La cola es una sola para el arnés: el presupuesto del caller viaja con la task.
    assert kwargs["max_iterations"] == _MAX_ITERATIONS
    assert kwargs["timeout_seconds"] == _TIMEOUT_SECONDS


async def test_default_async_return_queued_tool_result() -> None:
    """REQ-DG-10: ToolResult tiene status=success, summary='Delegation queued', details=task_id."""
    queue = MagicMock()
    queue.enqueue = AsyncMock(return_value=EnqueuedTask(task_id="bg-7"))
    tool, _, _ = _make_async_tool(queue=queue)

    result = await tool.execute(agent_id="researcher", task="x")

    assert isinstance(result, ToolResult)
    assert result.success is True
    dr = DelegationResult.model_validate_json(result.output)
    assert dr.status == "success"
    assert dr.summary == "Delegation queued"
    assert dr.details == "bg-7"


async def test_default_async_completes_in_under_50ms() -> None:
    """REQ-DG-10: latencia <50ms (el padre no espera al hijo)."""
    tool, _, _ = _make_async_tool()

    start = time.perf_counter()
    await tool.execute(agent_id="researcher", task="x")
    elapsed = time.perf_counter() - start

    assert elapsed < 0.050


async def test_async_propagate_scope_turn() -> None:
    """El scope del enqueue es el scope de historial del turno en curso."""
    caller_container = MagicMock()
    caller_container.get_turn_scope = MagicMock(return_value=TurnScope("telegram", "42"))

    tool, queue, _ = _make_async_tool(caller_container=caller_container)
    await tool.execute(agent_id="researcher", task="x")

    kwargs = queue.enqueue.await_args.kwargs
    assert kwargs["channel"] == "telegram"
    assert kwargs["chat_id"] == "42"


async def test_async_relaunched_from_turn_bg_keep_conversation() -> None:
    """Regresión FIX bg-scope-del-turno (2026-10-23): el turno que procesa un
    ``[bg-N]`` corre SIN ChannelContext. Una delegación relanzada desde ahí se
    encolaba con ``("", "")`` y su resultado se perdía en un historial huérfano.
    Con el contexto real del arnés: ctx ausente, scope presente."""
    tool, queue, _ = _make_async_tool(caller_container=turn_context)

    token_ctx = set_current_channel_context(None)
    token_scope = set_current_turn_scope(TurnScope("telegram", "-1234567890"))
    try:
        await tool.execute(agent_id="researcher", task="x")
    finally:
        reset_current_turn_scope(token_scope)
        reset_current_channel_context(token_ctx)

    kwargs = queue.enqueue.await_args.kwargs
    assert kwargs["channel"] == "telegram"
    assert kwargs["chat_id"] == "-1234567890"


async def test_async_fallback_channel_empty_without_turn() -> None:
    """Sin turno activo (p. ej. la invocación admin) → channel='' chat_id=''."""
    tool, queue, _ = _make_async_tool()  # default: get_turn_scope → None

    await tool.execute(agent_id="researcher", task="x")

    kwargs = queue.enqueue.await_args.kwargs
    assert kwargs["channel"] == ""
    assert kwargs["chat_id"] == ""


async def test_async_apply_allow_list_check() -> None:
    """REQ-DG-2 también aplica al path async: target fuera de allow-list → target_not_allowed."""
    tool, queue, _ = _make_async_tool(allowed_targets=["solo_este"])

    result = await tool.execute(agent_id="malicioso", task="x")

    queue.enqueue.assert_not_awaited()
    dr = DelegationResult.model_validate_json(result.output)
    assert dr.status == "failed"
    assert dr.reason == "target_not_allowed"


async def test_async_fail_gracefully_if_enqueue_raise() -> None:
    """REQ-DG-8: nunca propaga. Si queue.enqueue lanza, retorna ToolResult failed."""
    queue = MagicMock()
    queue.enqueue = AsyncMock(side_effect=RuntimeError("cola rota"))
    tool, _, _ = _make_async_tool(queue=queue)

    result = await tool.execute(agent_id="researcher", task="x")

    assert isinstance(result, ToolResult)
    dr = DelegationResult.model_validate_json(result.output)
    assert dr.status == "failed"
    assert dr.reason == "enqueue_failed"
    assert "cola rota" in (dr.details or "")


# ---------------------------------------------------------------------------
# Workdir por delegación (REQ-BGW-5): el queued le dice al padre dónde quedó el directorio
# ---------------------------------------------------------------------------

_WORKDIR = "/home/pi/.inaki/workspace/dwss/x7k2p9qa"


async def _queued_with(enqueued: EnqueuedTask) -> DelegationResult:
    queue = MagicMock()
    queue.enqueue = AsyncMock(return_value=enqueued)
    tool, _, _ = _make_async_tool(queue=queue)
    result = await tool.execute(agent_id="researcher", task="x")
    return DelegationResult.model_validate_json(result.output)


async def test_queued_with_workdir_reports_relative_absolute_path_and_retention() -> None:
    dr = await _queued_with(EnqueuedTask(task_id="bg-1000", workdir=_WORKDIR))

    assert dr.status == "success"
    assert dr.summary == "Delegation queued"
    assert dr.details is not None
    lines = dr.details.splitlines()
    assert lines[0] == "bg-1000"
    assert "`dwss/x7k2p9qa/`" in dr.details
    assert f"`{_WORKDIR}`" in dr.details
    assert "deleted together with the task record" in dr.details
    assert "14 days" in dr.details and "last 20 per agent" in dr.details


async def test_queued_with_workdir_does_not_invite_leaving_inputs_later() -> None:
    """REQ-BGW-5 S2: dejar ficheros DESPUÉS del queued es una carrera con el arranque del
    hijo; los insumos van por ``input_files``."""
    dr = await _queued_with(EnqueuedTask(task_id="bg-1000", workdir=_WORKDIR))

    text = (dr.details or "").lower()
    for phrase in ("drop", "leave", "put your files", "copy your files", "may have started"):
        assert phrase not in text


async def test_queued_without_workdir_remains_only_the_id() -> None:
    dr = await _queued_with(EnqueuedTask(task_id="bg-1000"))

    assert dr.details == "bg-1000"


async def test_queued_with_workdir_unavailable_says_so_without_faking_path() -> None:
    dr = await _queued_with(EnqueuedTask(task_id="bg-1000", workdir_unavailable=True))

    assert dr.details is not None
    assert dr.details.splitlines()[0] == "bg-1000"
    assert "Working directory: unavailable (it could not be created)" in dr.details
    assert "dwss" not in dr.details


# ---------------------------------------------------------------------------
# input_files (REQ-BGW-11/12/13/14): el parámetro, sus precondiciones y el mapeo de errores
# ---------------------------------------------------------------------------


def test_schema_exposes_input_files_as_optional_list_of_strings() -> None:
    prop = DelegateTool.parameters_schema["properties"]["input_files"]

    assert prop["type"] == "array"
    assert prop["items"] == {"type": "string"}
    assert "input_files" not in DelegateTool.parameters_schema["required"]
    # Lo lee el LLM: en inglés, opcional y con sus precondiciones.
    assert prop["description"].startswith("Optional.")
    assert "20" in prop["description"] and "50 MiB" in prop["description"]


async def test_wait_from_an_old_call_runs_in_background_and_says_so() -> None:
    """El modelo puede imitar un ``wait=true`` de su historial: no bloquea, no falla y no se
    descarta en silencio."""
    tool, queue, _ = _make_async_tool()

    result = await tool.execute(
        agent_id="researcher", task="x", wait=True, input_files=["notas/a.md"]
    )

    queue.enqueue.assert_awaited_once()
    assert queue.enqueue.await_args.kwargs["input_files"] == ("notas/a.md",)
    dr = DelegationResult.model_validate_json(result.output)
    assert dr.status == "success"
    assert dr.details is not None
    assert dr.details.splitlines()[0] == "bg-1"
    assert "`wait` no longer exists" in dr.details
    assert "[bg-N]" in dr.details


@pytest.mark.parametrize("wait", [False, None, "false"])
async def test_wait_false_from_an_old_call_needs_no_note(wait: object) -> None:
    tool, _, _ = _make_async_tool()

    result = await tool.execute(agent_id="researcher", task="x", wait=wait)

    assert DelegationResult.model_validate_json(result.output).details == "bg-1"


async def test_empty_input_files_behaves_as_absent() -> None:
    """REQ-BGW-11 S3: ``[]`` no es un pedido."""
    tool, queue, _ = _make_async_tool()

    result = await tool.execute(agent_id="researcher", task="x", input_files=[])

    queue.enqueue.assert_awaited_once()
    assert queue.enqueue.await_args.kwargs["input_files"] == ()
    assert DelegationResult.model_validate_json(result.output).status == "success"


async def test_input_files_passed_to_queue_in_requested_order() -> None:
    tool, queue, _ = _make_async_tool()

    await tool.execute(agent_id="researcher", task="x", input_files=["b/z.csv", "a/y.md"])

    assert queue.enqueue.await_args.kwargs["input_files"] == ("b/z.csv", "a/y.md")


async def test_input_files_as_single_string_is_list_of_one() -> None:
    """El LLM a veces manda el string en lugar de la lista; no se parte en caracteres."""
    tool, queue, _ = _make_async_tool()

    await tool.execute(agent_id="researcher", task="x", input_files="notas/a.md")

    assert queue.enqueue.await_args.kwargs["input_files"] == ("notas/a.md",)


@pytest.mark.parametrize(
    ("reason", "path"),
    [
        ("input_files_require_workdir", None),
        ("input_file_outside_workspace", "../../etc/passwd"),
        ("input_file_not_found", "notas/falta.md"),
        ("input_file_not_a_file", "notas"),
        ("input_file_name_collision", "x.md"),
        ("input_files_too_many", None),
        ("input_files_too_large", None),
        ("input_files_workdir_unavailable", "/ws/dwss"),
        ("input_file_copy_failed", "notas/a.md"),
    ],
)
async def test_rejected_input_files_returned_as_failed_with_reason(
    reason: str, path: str | None
) -> None:
    """REQ-BGW-12/13: cada rechazo de la cola llega al LLM con su ``reason`` estable, el
    mensaje del dominio como summary y la ruta ofensora en details. Nada se encola."""
    exception = InputFilesRejected(reason, path)  # type: ignore[arg-type]
    queue = MagicMock()
    queue.enqueue = AsyncMock(side_effect=exception)
    tool, _, _ = _make_async_tool(queue=queue)

    result = await tool.execute(agent_id="researcher", task="x", input_files=["lo-que-sea"])

    dr = DelegationResult.model_validate_json(result.output)
    assert result.success is False
    assert dr.status == "failed"
    assert dr.reason == reason
    assert dr.summary == str(exception)
    assert dr.details == path


async def test_error_not_from_input_files_remains_enqueue_failed() -> None:
    queue = MagicMock()
    queue.enqueue = AsyncMock(side_effect=RuntimeError("cola rota"))
    tool, _, _ = _make_async_tool(queue=queue)

    result = await tool.execute(agent_id="researcher", task="x", input_files=["a.md"])

    assert DelegationResult.model_validate_json(result.output).reason == "enqueue_failed"


async def test_queued_with_inputs_names_them_in_details() -> None:
    """REQ-BGW-14 S1: los basenames copiados figuran en el resultado queued."""
    dr = await _queued_with(
        EnqueuedTask(task_id="bg-1000", workdir=_WORKDIR, input_files=["a.md", "b.csv"])
    )

    assert dr.details is not None
    assert "Input files copied there before it started: a.md, b.csv." in dr.details


async def test_queued_without_inputs_does_not_mention_input_files() -> None:
    dr = await _queued_with(EnqueuedTask(task_id="bg-1000", workdir=_WORKDIR))

    assert "Input files" not in (dr.details or "")


# ---------------------------------------------------------------------------
# Schema per-instancia — enum de targets + error auto-reparador
# ---------------------------------------------------------------------------


def _make_tool_with_targets(allowed: list[str]) -> DelegateTool:
    return DelegateTool(
        allowed_targets=allowed,
        max_iterations_per_sub=_MAX_ITERATIONS,
        timeout_seconds=_TIMEOUT_SECONDS,
        caller_agent_id="caller",
        caller_container=MagicMock(),
        queue=MagicMock(),
    )


def test_schema_declares_enum_with_allowed_targets():
    """El LLM no tiene otra fuente para saber qué agent_ids existen: el schema
    per-instancia declara `enum` + la lista en la description. Caso real: sin
    esto el modelo inventó 'research-analyst' y abandonó la delegación."""
    tool = _make_tool_with_targets(["deep_research", "coder"])

    agent_id_schema = tool.parameters_schema["properties"]["agent_id"]
    assert agent_id_schema["enum"] == ["coder", "deep_research"]
    assert "coder, deep_research" in agent_id_schema["description"]


def test_class_schema_not_polluted_between_instances():
    """El schema especializado es del la instancia — la clase (y otras
    instancias con otra allow-list) no deben verse afectadas."""
    tool_a = _make_tool_with_targets(["deep_research"])
    tool_b = _make_tool_with_targets(["coder"])

    assert "enum" not in DelegateTool.parameters_schema["properties"]["agent_id"]
    assert tool_a.parameters_schema["properties"]["agent_id"]["enum"] == ["deep_research"]
    assert tool_b.parameters_schema["properties"]["agent_id"]["enum"] == ["coder"]


def test_schema_without_allowlist_stays_generic():
    """allowed_targets vacío = sin restricción → schema de clase intacto, sin enum."""
    tool = _make_tool_with_targets([])

    assert "enum" not in tool.parameters_schema["properties"]["agent_id"]


async def test_error_target_not_allowed_lists_valid_targets():
    """El error es auto-reparador: le dice al LLM qué targets SÍ existen para
    que el reintento inmediato acierte, en vez de un dead-end que lo hace
    abandonar la delegación."""
    tool = _make_tool_with_targets(["deep_research"])

    result = await tool.execute(agent_id="research-analyst", task="investigar")

    dr = DelegationResult.model_validate_json(result.output)
    assert dr.reason == "target_not_allowed"
    assert "deep_research" in dr.summary
    assert "Retry" in dr.summary


# ---------------------------------------------------------------------------
# delegate(resume=) — reanudar una task en awaiting_input (REQ-BGD-12, REQ-RES-6/7/13)
# ---------------------------------------------------------------------------


def _resume_tool(outcome: ResumeOutcome | None = None, *, allowed=None):
    """Tool con una cola cuyo ``resume`` devuelve ``outcome`` (por defecto ``resumed``)."""
    queue = MagicMock()
    queue.enqueue = AsyncMock(return_value=EnqueuedTask(task_id="bg-1"))
    queue.resume = AsyncMock(
        return_value=outcome
        or ResumeOutcome(
            outcome="resumed", task_id="bg-7", target_agent_id="researcher", iterations_left=6
        )
    )
    tool, queue, _ = _make_async_tool(queue=queue, allowed_targets=allowed)
    return tool, queue


def _dr(result: ToolResult) -> DelegationResult:
    return DelegationResult.model_validate_json(result.output)


class TestResumeSchema:
    def test_resume_is_optional_string_described_in_english(self) -> None:
        prop = DelegateTool.parameters_schema["properties"]["resume"]

        assert prop["type"] == "string"
        assert "resume" not in DelegateTool.parameters_schema["required"]
        assert "bg-N" in prop["description"]
        assert "needs_input" in prop["description"]
        assert "\n" not in prop["description"]

    def test_agent_id_say_no_do_needed_with_resume(self) -> None:
        desc = DelegateTool.parameters_schema["properties"]["agent_id"]["description"]

        assert "Required unless resume is set" in desc

    def test_allowlist_keeps_resume_clarification_in_agent_id(self) -> None:
        tool = _make_tool_with_targets(["coder", "deep_research"])

        desc = tool.parameters_schema["properties"]["agent_id"]["description"]
        assert "Must be one of: coder, deep_research." in desc
        assert "Required unless resume is set" in desc

    def test_tool_description_remains_plain_text_and_mentions_resume(self) -> None:
        assert "\n" not in DelegateTool.description
        assert "`" not in DelegateTool.description
        assert "resume" in DelegateTool.description

    async def test_registry_does_not_reject_resume_without_agent_id(self) -> None:
        from inaki.tools.registry import ToolRegistry

        tool, queue = _resume_tool()
        registry = ToolRegistry(embedder=MagicMock())
        registry.register(tool)

        res = await registry.execute(
            "delegate", {"resume": "bg-7", "task": "la respuesta"}, operator=False
        )

        assert _dr(res).summary == "Delegation resumed"
        queue.resume.assert_awaited_once()


class TestAgentIdWithoutResume:
    async def test_without_agent_id_or_resume_fails_asking_for_agent_id(self) -> None:
        tool, queue = _resume_tool()

        res = await tool.execute(task="hacé algo")

        dr = _dr(res)
        assert res.success is False
        assert dr.status == "failed"
        assert dr.reason == "agent_id_required"
        assert "agent_id" in dr.summary
        queue.enqueue.assert_not_awaited()
        queue.resume.assert_not_awaited()

    async def test_agent_id_empty_count_as_absent(self) -> None:
        tool, _ = _resume_tool()

        res = await tool.execute(agent_id="  ", task="hacé algo")

        assert _dr(res).reason == "agent_id_required"


class TestHappyResume:
    async def test_resumed_is_success_with_iterations_and_bg_warning(self) -> None:
        tool, queue = _resume_tool()

        res = await tool.execute(resume="bg-7", task="  la respuesta  ")

        dr = _dr(res)
        assert res.success is True
        assert dr.status == "success"
        assert dr.summary == "Delegation resumed"
        assert "bg-7" in (dr.details or "")
        assert "6 iterations left" in (dr.details or "")
        assert "[bg-N] message" in (dr.details or "")
        queue.enqueue.assert_not_awaited()

    async def test_passes_caller_response_and_allowlist_to_queue(self) -> None:
        tool, queue = _resume_tool(allowed=["researcher", "coder"])

        await tool.execute(resume="bg-7", task="la respuesta", agent_id="researcher")

        queue.resume.assert_awaited_once_with(
            "bg-7",
            "inaki",
            "la respuesta",
            target_agent_id="researcher",
            allowed_targets=["researcher", "coder"],
        )

    async def test_without_agent_id_target_is_none(self) -> None:
        tool, queue = _resume_tool()

        await tool.execute(resume="bg-7", task="la respuesta")

        assert queue.resume.await_args.kwargs["target_agent_id"] is None
        assert queue.resume.await_args.kwargs["allowed_targets"] == _ALLOWED_TARGETS

    async def test_id_is_normalized_without_spaces(self) -> None:
        tool, queue = _resume_tool()

        await tool.execute(resume="  bg-7 ", task="la respuesta")

        assert queue.resume.await_args.args[0] == "bg-7"


class TestResumeLocalRejections:
    """REQ-RES-6: rechazos con reason estable, SIN tocar la cola (la task sigue como estaba)."""

    @pytest.mark.parametrize(
        ("kwargs", "reason"),
        [
            ({"input_files": ["a.md"]}, "resume_rejects_input_files"),
            ({"system_prompt": "otro prompt"}, "resume_rejects_system_prompt"),
            ({"task": ""}, "resume_answer_empty"),
            ({"task": "   \n "}, "resume_answer_empty"),
        ],
    )
    async def test_each_rejection_have_reason_no_touch_tail(
        self, kwargs: dict, reason: str
    ) -> None:
        tool, queue = _resume_tool()
        args = {"resume": "bg-7", "task": "la respuesta", **kwargs}

        res = await tool.execute(**args)

        dr = _dr(res)
        assert res.success is False
        assert dr.status == "failed"
        assert dr.reason == reason
        assert res.error == reason
        queue.resume.assert_not_awaited()
        queue.enqueue.assert_not_awaited()

    async def test_wait_from_an_old_call_does_not_block_the_resume(self) -> None:
        tool, queue = _resume_tool()

        res = await tool.execute(resume="bg-7", task="la respuesta", wait=True)

        assert res.success is True
        queue.resume.assert_awaited_once()

    async def test_empty_input_files_is_not_a_request(self) -> None:
        tool, queue = _resume_tool()

        res = await tool.execute(resume="bg-7", task="la respuesta", input_files=[])

        assert res.success is True
        queue.resume.assert_awaited_once()

    async def test_without_queue_fails_with_background_delegation_unavailable(self) -> None:
        tool = DelegateTool(
            allowed_targets=_ALLOWED_TARGETS,
            max_iterations_per_sub=_MAX_ITERATIONS,
            timeout_seconds=_TIMEOUT_SECONDS,
            caller_agent_id="inaki",
            caller_container=MagicMock(),
            queue=None,
        )

        res = await tool.execute(resume="bg-7", task="la respuesta")

        assert _dr(res).reason == "background_delegation_unavailable"

    async def test_queue_exception_does_not_propagate(self) -> None:
        tool, queue = _resume_tool()
        queue.resume = AsyncMock(side_effect=RuntimeError("boom"))

        res = await tool.execute(resume="bg-7", task="la respuesta")

        dr = _dr(res)
        assert res.success is False
        assert dr.reason == "resume_failed"
        assert "RuntimeError" in dr.summary


class TestResumeUnhappyOutcomes:
    """REQ-RES-6/7: todo outcome distinto de ``resumed`` es ``failed`` con reason = outcome."""

    @pytest.mark.parametrize(
        "outcome",
        [
            ResumeOutcome(outcome="not_found", task_id="bg-7"),
            ResumeOutcome(outcome="not_found", task_id="bg-m3", detail="it has no durable record"),
            ResumeOutcome(outcome="not_awaiting", task_id="bg-7", status="delivered"),
            ResumeOutcome(outcome="already_resuming", task_id="bg-7"),
            ResumeOutcome(outcome="transcript_incomplete", task_id="bg-7"),
            ResumeOutcome(outcome="no_iterations_left", task_id="bg-7"),
            ResumeOutcome(outcome="target_mismatch", task_id="bg-7", target_agent_id="coder"),
            ResumeOutcome(outcome="target_not_allowed", task_id="bg-7", target_agent_id="coder"),
            ResumeOutcome(outcome="unknown_target", task_id="bg-7", target_agent_id="coder"),
            ResumeOutcome(outcome="unavailable", task_id="bg-7", detail="try again later"),
        ],
    )
    async def test_reason_is_the_outcome_name(self, outcome: ResumeOutcome) -> None:
        tool, _ = _resume_tool(outcome)

        res = await tool.execute(resume=outcome.task_id, task="la respuesta")

        dr = _dr(res)
        assert res.success is False
        assert dr.status == "failed"
        assert dr.reason == outcome.outcome
        assert res.error == outcome.outcome
        assert dr.summary

    async def test_not_found_says_no_longer_has_it_without_asserting_nonexistence(self) -> None:
        tool, _ = _resume_tool(ResumeOutcome(outcome="not_found", task_id="bg-7"))

        res = await tool.execute(resume="bg-7", task="x")

        text = _dr(res).summary
        assert "I no longer have bg-7" in text
        for forbidden in ("doesn't exist", "does not exist", "never existed"):
            assert forbidden not in text

    async def test_not_found_of_bg_m_uses_queue_detail(self) -> None:
        tool, _ = _resume_tool(
            ResumeOutcome(outcome="not_found", task_id="bg-m3", detail="it has no durable record")
        )

        res = await tool.execute(resume="bg-m3", task="x")

        text = _dr(res).summary
        assert "no durable record" in text
        assert "I no longer have" not in text
        assert "exist" not in text

    async def test_not_awaiting_names_the_state(self) -> None:
        tool, _ = _resume_tool(
            ResumeOutcome(outcome="not_awaiting", task_id="bg-7", status="running")
        )

        res = await tool.execute(resume="bg-7", task="x")

        assert "running" in _dr(res).summary

    async def test_transcript_incomplete_suggests_delegating_again_with_the_answer(self) -> None:
        tool, _ = _resume_tool(
            ResumeOutcome(
                outcome="transcript_incomplete", task_id="bg-7", detail="seq is not contiguous"
            )
        )

        res = await tool.execute(resume="bg-7", task="x")

        dr = _dr(res)
        assert "cannot be resumed" in dr.summary
        assert "delegate again including the answer" in dr.summary
        assert "seq is not contiguous" in (dr.details or dr.summary)

    async def test_target_mismatch_says_which_is_the_row_target(self) -> None:
        tool, _ = _resume_tool(
            ResumeOutcome(outcome="target_mismatch", task_id="bg-7", target_agent_id="coder")
        )

        res = await tool.execute(resume="bg-7", task="x", agent_id="researcher")

        assert "coder" in _dr(res).summary

    async def test_unavailable_uses_the_detail(self) -> None:
        tool, _ = _resume_tool(
            ResumeOutcome(outcome="unavailable", task_id="bg-7", detail="try again later")
        )

        res = await tool.execute(resume="bg-7", task="x")

        assert "try again later" in _dr(res).summary

    async def test_no_rejection_text_promises_continuation(self) -> None:
        tool, _ = _resume_tool(ResumeOutcome(outcome="no_iterations_left", task_id="bg-7"))

        res = await tool.execute(resume="bg-7", task="x")

        assert "iterations" in _dr(res).summary
