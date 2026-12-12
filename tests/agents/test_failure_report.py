"""Tests de ``failure_report``: clasificación y render honesto de fallos de delegación.

Todo puro (sin I/O ni store): REQ-BGP-5 (fallo clasificado, nunca con texto vacío),
REQ-BGP-6 (tool en vuelo: efecto desconocido, jamás "no se ejecutó") y REQ-BGD-11
(aviso coalescido post-arranque, con las entregas barridas como línea aparte).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from inaki.agents.delegation.failure_report import (
    classify_failure,
    unknown_target_failure,
    render_interruption_warning,
    render_failure,
    unpaired_tool_calls,
    last_step_of,
)
from inaki.kernel.domain.background_task import (
    BackgroundTask,
    DelegationFailure,
    InFlightToolCall,
)
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.message import Message, Role

_T0 = datetime(2026, 10, 25, 9, 0, 0, tzinfo=timezone.utc)


_WORKDIR = "/home/pi/.inaki/workspace/dwss/x7k2p9qa"


def _task(
    *,
    id: str = "bg-1003",
    target: str = "researcher",
    prompt: str = "investigá el saldo",
    status: str = "running",
    timeout_seconds: int = 300,
    max_iterations: int = 10,
    run_started_at: datetime | None = None,
    finished_at: datetime | None = None,
    iterations_used: int | None = None,
    failure: DelegationFailure | None = None,
    workdir: str | None = None,
) -> BackgroundTask:
    return BackgroundTask(
        id=id,
        caller_agent_id="inaki",
        target_agent_id=target,
        prompt=prompt,
        system_prompt=None,
        channel="telegram",
        chat_id="42",
        max_iterations=max_iterations,
        timeout_seconds=timeout_seconds,
        started_at=_T0,
        status=status,  # type: ignore[arg-type]
        run_started_at=run_started_at,
        finished_at=finished_at,
        iterations_used=iterations_used,
        failure=failure,
        workdir=workdir,
    )


def _user(text: str = "tarea") -> Message:
    return Message(role=Role.USER, content=text)


def _llama(*calls: tuple[str, str, str]) -> Message:
    """assistant con tool_calls: cada call es (id, nombre, arguments)."""
    return Message(
        role=Role.ASSISTANT,
        content="",
        tool_calls=[
            {"id": cid, "function": {"name": name, "arguments": args}} for cid, name, args in calls
        ],
    )


def _result(call_id: str, text: str = "ok") -> Message:
    return Message(role=Role.TOOL, content=text, tool_call_id=call_id)


def _said(text: str) -> Message:
    return Message(role=Role.ASSISTANT, content=text)


# ---------------------------------------------------------------------------
# tool_calls_sin_par
# ---------------------------------------------------------------------------


class TestToolCallsWithoutPair:
    def test_all_paired_leaves_nothing_in_flight(self) -> None:
        trace = [
            _user(),
            _llama(("c1", "web_fetch", "{}")),
            _result("c1"),
            _said("listo"),
        ]

        res = unpaired_tool_calls(trace)

        assert res.in_flight is None
        assert res.not_started == []

    def test_cut_batch_first_without_result_is_in_flight_rest_not_started(
        self,
    ) -> None:
        trace = [
            _user(),
            _llama(
                ("c1", "shell_exec", '{"cmd": "ls"}'),
                ("c2", "write_file", "{}"),
                ("c3", "send_email", "{}"),
            ),
        ]

        res = unpaired_tool_calls(trace)

        assert res.in_flight == InFlightToolCall(
            tool_call_id="c1", name="shell_exec", arguments_preview='{"cmd": "ls"}'
        )
        assert res.not_started == ["write_file", "send_email"]

    def test_those_already_with_result_do_not_count(self) -> None:
        trace = [
            _user(),
            _llama(
                ("c1", "web_fetch", "{}"), ("c2", "shell_exec", "{}"), ("c3", "write_file", "{}")
            ),
            _result("c1"),
        ]

        res = unpaired_tool_calls(trace)

        assert res.in_flight is not None
        assert res.in_flight.name == "shell_exec"
        assert res.not_started == ["write_file"]

    def test_long_arguments_trimmed_to_200_with_ellipsis(self) -> None:
        trace = [_user(), _llama(("c1", "write_file", "x" * 500))]

        res = unpaired_tool_calls(trace)

        assert res.in_flight is not None
        assert len(res.in_flight.arguments_preview) == 200
        assert res.in_flight.arguments_preview.endswith("…")

    def test_dict_arguments_are_serialized(self) -> None:
        trace = [
            _user(),
            Message(
                role=Role.ASSISTANT,
                content="",
                tool_calls=[{"id": "c1", "function": {"name": "t", "arguments": {"a": 1}}}],
            ),
        ]

        res = unpaired_tool_calls(trace)

        assert res.in_flight is not None
        assert res.in_flight.arguments_preview == '{"a": 1}'

    def test_empty_trace(self) -> None:
        res = unpaired_tool_calls([])

        assert res.in_flight is None
        assert res.not_started == []


# ---------------------------------------------------------------------------
# ultimo_paso
# ---------------------------------------------------------------------------


class TestLastStep:
    def test_without_llm_response_yet(self) -> None:
        assert last_step_of([_user()]) == "no LLM response yet"
        assert last_step_of([]) == "no LLM response yet"

    def test_last_message_with_tool_calls_names_the_tools(self) -> None:
        trace = [_user(), _llama(("c1", "web_fetch", "{}"), ("c2", "shell_exec", "{}"))]

        assert last_step_of(trace) == "called web_fetch, shell_exec"

    def test_last_message_result_names_the_tool_that_responded(self) -> None:
        trace = [_user(), _llama(("c1", "web_fetch", "{}")), _result("c1")]

        assert last_step_of(trace) == "received the result of web_fetch"

    def test_last_message_text_quotes_it_trimmed_to_200(self) -> None:
        trace = [_user(), _said("a" * 300)]

        step = last_step_of(trace)

        assert step.startswith("said: «")
        assert step.endswith("…»")
        assert len(step) == len("said: «") + 200 + len("»")


# ---------------------------------------------------------------------------
# clasificar_fallo
# ---------------------------------------------------------------------------


class TestClassifyFailure:
    def test_empty_timeout_never_leaves_detail_blank(self) -> None:
        """El bug original: ``TimeoutError('')`` se reportaba como ``failed: TimeoutError: ``."""
        trace = [_user(), _llama(("c1", "shell_exec", '{"cmd": "sleep 999"}'))]

        failure = classify_failure(asyncio.TimeoutError(""), trace, _task(), 300.4)

        assert failure.kind == "timeout"
        assert failure.detail == "TimeoutError (no message)"
        assert failure.elapsed_seconds == 300
        assert failure.iterations_used == 1
        assert failure.last_step == "called shell_exec"
        assert failure.in_flight_tool is not None
        assert failure.in_flight_tool.name == "shell_exec"

    def test_exception_with_message_carries_type_and_message(self) -> None:
        failure = classify_failure(RuntimeError("boom"), [_user()], _task(), 3)

        assert failure.kind == "exception"
        assert failure.detail == "RuntimeError: boom"

    def test_exception_without_message_says_so_explicitly(self) -> None:
        """REQ-BGP-5 S3."""
        assert classify_failure(RuntimeError(""), [_user()], _task(), 1).detail == (
            "RuntimeError (no message)"
        )
        assert classify_failure(ValueError("   "), [_user()], _task(), 1).detail == (
            "ValueError (no message)"
        )

    def test_max_iterations_uses_limit_and_quotes_last_response(self) -> None:
        """REQ-BGP-5 S2: iteraciones = tope; la última respuesta del hijo viaja en el reporte."""
        trace = [_user(), _llama(("c1", "web_fetch", "{}")), _result("c1")]
        exc = ToolLoopMaxIterationsError(last_response="todavía no termino")

        failure = classify_failure(exc, trace, _task(max_iterations=7), 42)

        assert failure.kind == "max_iterations"
        assert failure.iterations_used == 7
        assert failure.last_step == "said: «todavía no termino»"
        assert failure.detail.startswith("ToolLoopMaxIterationsError")
        assert failure.in_flight_tool is None

    def test_max_iterations_without_last_response_falls_back_to_trace_step(self) -> None:
        trace = [_user(), _llama(("c1", "web_fetch", "{}")), _result("c1")]

        failure = classify_failure(ToolLoopMaxIterationsError(""), trace, _task(), 1)

        assert failure.last_step == "received the result of web_fetch"

    def test_timeout_with_cut_batch_separates_in_flight_from_not_started(self) -> None:
        trace = [_user(), _llama(("c1", "shell_exec", "{}"), ("c2", "write_file", "{}"))]

        failure = classify_failure(TimeoutError(), trace, _task(), 300)

        assert failure.in_flight_tool is not None
        assert failure.in_flight_tool.name == "shell_exec"
        assert failure.not_started_tools == ["write_file"]

    def test_all_paired_does_not_mark_tool_in_flight(self) -> None:
        trace = [_user(), _llama(("c1", "web_fetch", "{}")), _result("c1")]

        failure = classify_failure(TimeoutError(), trace, _task(), 300)

        assert failure.in_flight_tool is None
        assert failure.not_started_tools == []

    def test_unknown_target(self) -> None:
        failure = unknown_target_failure("fantasma")

        assert failure.kind == "unknown_target"
        assert "fantasma" in failure.detail


# ---------------------------------------------------------------------------
# render_fallo
# ---------------------------------------------------------------------------


class TestRenderFailure:
    def _timeout_failure(self) -> DelegationFailure:
        return DelegationFailure(
            kind="timeout",
            detail="TimeoutError (no message)",
            iterations_used=3,
            elapsed_seconds=300,
            last_step="called shell_exec",
            in_flight_tool=InFlightToolCall(
                tool_call_id="c1", name="shell_exec", arguments_preview='{"cmd": "ls"}'
            ),
            not_started_tools=["write_file"],
        )

    def test_timeout_mid_tool_declares_unknown_effect(self) -> None:
        """REQ-BGP-6 S1: NUNCA afirma que la tool no se ejecutó."""
        out = render_failure(_task(), self._timeout_failure())

        assert out.startswith(
            "[bg-1003] failed (timeout): the child agent ran out of time (300s) before finishing."
        )
        assert "- agent: researcher" in out
        assert "- budget: 300s / 10 iterations — used 300s / 3 iterations" in out
        assert "- last step: called shell_exec" in out
        assert (
            '- tool call in flight: shell_exec({"cmd": "ls"}) — outcome unknown, '
            "it may have had side effects. Verify before retrying." in out
        )
        assert "- not started: write_file" in out
        assert out.rstrip().endswith(
            "Inspect the full transcript with background_tasks(action=inspect, task_id=bg-1003)."
        )

    def test_all_paired_omits_in_flight_and_not_started_tool_lines(self) -> None:
        """REQ-BGP-6 S2."""
        failure = DelegationFailure(
            kind="timeout",
            detail="TimeoutError (no message)",
            iterations_used=2,
            elapsed_seconds=300,
            last_step="received the result of web_fetch",
        )

        out = render_failure(_task(), failure)

        assert "outcome unknown" not in out
        assert "tool call in flight" not in out
        assert "not started" not in out
        assert "- last step: received the result of web_fetch" in out

    def test_exception_without_message_names_type_and_says_there_was_no_message(self) -> None:
        failure = DelegationFailure(kind="exception", detail="RuntimeError (no message)")

        out = render_failure(_task(), failure)

        assert out.startswith(
            "[bg-1003] failed (exception): the child agent stopped with an error."
        )
        assert "- error: RuntimeError (no message)" in out

    def test_max_iterations_mentions_limit_and_last_response(self) -> None:
        failure = DelegationFailure(
            kind="max_iterations",
            detail="ToolLoopMaxIterationsError: reached the limit of 10 iterations",
            iterations_used=10,
            elapsed_seconds=80,
            last_step="said: «todavía no termino»",
        )

        out = render_failure(_task(max_iterations=10), failure)

        assert "the child agent used all 10 iterations without a final answer." in out
        assert "- budget: 300s / 10 iterations — used 80s / 10 iterations" in out
        assert "- last step: said: «todavía no termino»" in out

    def test_unknown_target_has_no_transcript_or_inspect_hint(self) -> None:
        out = render_failure(_task(target="fantasma"), unknown_target_failure("fantasma"))

        assert out.startswith(
            "[bg-1003] failed (unknown_target): 'fantasma' is not a known sub-agent."
        )
        assert "inspect" not in out
        assert "budget" not in out

    def test_without_last_step_line_is_omitted(self) -> None:
        failure = DelegationFailure(kind="exception", detail="OSError: x")

        assert "last step" not in render_failure(_task(), failure)

    # -- workdir (REQ-BGW-10) -------------------------------------------------

    def test_with_workdir_mentions_it_before_inspect_hint(self) -> None:
        """REQ-BGW-10 S1: el padre puede rescatar artefactos parciales."""
        out = render_failure(_task(workdir=_WORKDIR), self._timeout_failure())

        lines = out.splitlines()
        assert (
            "- workdir: dwss/x7k2p9qa/ — partial outputs may be there; inspect lists its contents."
            in lines
        )
        assert lines[-1].startswith("Inspect the full transcript")  # el hint sigue al final
        assert (
            lines.index(
                "- workdir: dwss/x7k2p9qa/ — partial outputs may be there; inspect lists its contents."
            )
            < len(lines) - 1
        )

    @pytest.mark.parametrize(
        "failure",
        [
            DelegationFailure(kind="exception", detail="OSError: x", last_step="called a"),
            DelegationFailure(kind="max_iterations", detail="ToolLoopMaxIterationsError: x"),
        ],
        ids=["exception", "max_iterations"],
    )
    def test_workdir_mentioned_in_every_failure_that_ran(self, failure) -> None:
        out = render_failure(_task(workdir=_WORKDIR), failure)

        assert "- workdir: dwss/x7k2p9qa/" in out

    def test_without_workdir_text_is_identical_to_usual(self) -> None:
        failure = self._timeout_failure()

        with_ = render_failure(_task(workdir=_WORKDIR), failure)
        without = render_failure(_task(), failure)

        assert "workdir" not in without
        assert (
            with_.replace(
                "- workdir: dwss/x7k2p9qa/ — partial outputs may be there; inspect lists its "
                "contents.\n",
                "",
            )
            == without
        )


# ---------------------------------------------------------------------------
# render_aviso_interrupcion
# ---------------------------------------------------------------------------


def _interrupted(
    id: str = "bg-1001",
    *,
    target: str = "researcher",
    prompt: str = "investigá X",
    ran: bool = True,
    in_flight: str | None = "web_fetch",
    workdir: str | None = None,
) -> BackgroundTask:
    if not ran:
        return _task(id=id, target=target, prompt=prompt, status="interrupted", workdir=workdir)
    return _task(
        id=id,
        target=target,
        prompt=prompt,
        workdir=workdir,
        status="interrupted",
        run_started_at=_T0,
        finished_at=_T0 + timedelta(seconds=42),
        iterations_used=3,
        failure=DelegationFailure(
            kind="interrupted",
            detail="the daemon stopped (reload or shutdown)",
            last_step=f"called {in_flight}" if in_flight else "received the result of web_fetch",
            in_flight_tool=InFlightToolCall(
                tool_call_id="c1", name=in_flight, arguments_preview="{}"
            )
            if in_flight
            else None,
        ),
    )


def _swept_delivery(
    id: str = "bg-1002", target: str = "writer", workdir: str | None = None
) -> BackgroundTask:
    return _task(
        id=id, target=target, status="delivery_failed", prompt="redactá el informe", workdir=workdir
    )


class TestRenderInterruptionWarning:
    def test_task_that_was_running_lists_time_iterations_and_tool_in_flight(self) -> None:
        out = render_interruption_warning([_interrupted()], [])

        assert out.startswith("[bg-1001] interrupted:")
        assert "They will NOT deliver a result on their own." in out
        assert '- bg-1001 → researcher | was running for 42s, 3 iterations | "investigá X"' in out
        assert "last step: called web_fetch" in out
        assert "tool call in flight: web_fetch" in out
        assert "outcome unknown, it may have had side effects" in out
        assert "background_tasks(action=inspect, task_id=...)" in out
        assert "a relaunch repeats any side effects" in out
        # Sin entregas barridas no aparece nada de cancel/entrega.
        assert "delivery" not in out
        assert "action=cancel" not in out

    def test_task_that_never_started_says_so(self) -> None:
        out = render_interruption_warning([_interrupted(ran=False)], [])

        assert "- bg-1001 → researcher | never started (it was queued)" in out
        assert "outcome unknown" not in out

    def test_without_tool_in_flight_claims_no_effects(self) -> None:
        out = render_interruption_warning([_interrupted(in_flight=None)], [])

        assert "last step: received the result of web_fetch" in out
        assert "outcome unknown" not in out

    def test_several_interrupted_go_in_single_warning_with_all_ids(self) -> None:
        out = render_interruption_warning(
            [_interrupted("bg-1001"), _interrupted("bg-1003", target="writer", ran=False)], []
        )

        assert out.startswith("[bg-1001, bg-1003] interrupted:")
        assert "- bg-1001 → researcher" in out
        assert "- bg-1003 → writer" in out

    def test_swept_deliveries_go_on_separate_line_with_cancel_hint(self) -> None:
        """R3 / REQ-BGD-11: delivering→delivery_failed se lista aparte, recuperable con cancel."""
        out = render_interruption_warning([_interrupted()], [_swept_delivery()])

        assert "- bg-1001 → researcher" in out
        line = next(ln for ln in out.splitlines() if ln.startswith("- bg-1002"))
        assert "writer" in line
        assert "finished" in line
        assert "may or may not have reached you" in line
        assert "background_tasks(action=cancel, task_id=bg-1002)" in line
        # No se mezcla con el encabezado de las interrumpidas.
        assert out.startswith("[bg-1001] interrupted:")
        assert "bg-1002" not in out.splitlines()[0]

    def test_only_swept_deliveries_does_not_invent_interruption(self) -> None:
        out = render_interruption_warning(
            [], [_swept_delivery("bg-1002"), _swept_delivery("bg-1004")]
        )

        assert "interrupted:" not in out
        assert out.startswith("[bg-1002, bg-1004] finished, result not delivered:")
        assert "action=cancel, task_id=bg-1002" in out
        assert "action=cancel, task_id=bg-1004" in out
        assert "Tell the user" in out

    def test_prompt_is_trimmed_to_80(self) -> None:
        out = render_interruption_warning([_interrupted(prompt="p" * 200)], [])

        line = next(ln for ln in out.splitlines() if ln.startswith("- bg-1001"))
        assert '"' + "p" * 79 + '…"' in line

    # -- workdir (REQ-BGW-10 S2) ----------------------------------------------

    def test_only_the_task_line_with_workdir_mentions_it(self) -> None:
        out = render_interruption_warning(
            [_interrupted("bg-1001", workdir=_WORKDIR), _interrupted("bg-1003", target="writer")],
            [],
        )

        with_ = next(ln for ln in out.splitlines() if ln.startswith("- bg-1001"))
        without = next(ln for ln in out.splitlines() if ln.startswith("- bg-1003"))
        assert with_.endswith(" | workdir: dwss/x7k2p9qa/")
        assert "workdir" not in without

    def test_swept_delivery_with_workdir_also_mentions_it(self) -> None:
        out = render_interruption_warning([], [_swept_delivery(workdir=_WORKDIR)])

        line = next(ln for ln in out.splitlines() if ln.startswith("- bg-1002"))
        assert line.endswith(" | workdir: dwss/x7k2p9qa/")

    def test_without_workdir_in_any_task_warning_unchanged(self) -> None:
        out = render_interruption_warning([_interrupted()], [_swept_delivery()])

        assert "workdir" not in out

    def test_nothing_to_warn_is_usage_error(self) -> None:
        with pytest.raises(ValueError):
            render_interruption_warning([], [])
