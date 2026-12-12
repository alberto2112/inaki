"""Unit tests para BackgroundTask y BackgroundTaskView (REQ-BGD-4).

BackgroundTask es la entidad in-memory que representa una delegación encolada en el
BackgroundDelegationQueueAdapter. BackgroundTaskView es el DTO read-only que
expone el adapter via snapshot_inflight, con un prompt_preview truncado a 80
chars (con elipsis Unicode "…") para inyectar en el system prompt del padre.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from inaki.kernel.domain.background_task import (
    BackgroundTask,
    BackgroundTaskView,
    CancelOutcome,
    DelegationFailure,
    EnqueuedTask,
    InFlightToolCall,
    InputFilesRejected,
    ResumeOutcome,
    TaskInspection,
    TranscriptEntry,
    WorkdirEntry,
    WorkdirState,
)
from inaki.shared.message import Role


def _make_task(
    *,
    id: str = "bg-1",
    prompt: str = "investigá el saldo de Galicia",
    started_at: datetime | None = None,
    status: str = "queued",
) -> BackgroundTask:
    return BackgroundTask(
        id=id,
        caller_agent_id="inaki",
        target_agent_id="researcher",
        prompt=prompt,
        system_prompt=None,
        channel="telegram",
        chat_id="42",
        max_iterations=10,
        timeout_seconds=60,
        started_at=started_at or datetime(2026, 5, 14, 10, 0, 0, tzinfo=timezone.utc),
        status=status,  # type: ignore[arg-type]
    )


class TestBackgroundTask:
    def test_builds_with_all_fields(self) -> None:
        task = _make_task()

        assert task.id == "bg-1"
        assert task.caller_agent_id == "inaki"
        assert task.target_agent_id == "researcher"
        assert task.prompt == "investigá el saldo de Galicia"
        assert task.system_prompt is None
        assert task.channel == "telegram"
        assert task.chat_id == "42"
        assert task.status == "queued"

    def test_status_only_accepts_values_literals(self) -> None:
        # status="completed" no está en el Literal — pydantic debe rechazarlo
        with pytest.raises(ValidationError):
            _make_task(status="completed")

    def test_is_mutable_transition_state(self) -> None:
        """El consumer del adapter muta status de 'queued' a 'running' en sitio."""
        task = _make_task(status="queued")

        task.status = "running"

        assert task.status == "running"


class TestBackgroundTaskViewFromTask:
    """Factory `from_task` construye un DTO truncando el prompt y calculando elapsed.

    Es la única forma documentada de obtener un View desde un Task — encapsula
    las reglas de truncado y elapsed.
    """

    def test_prompt_short_keeps_intact(self) -> None:
        task = _make_task(prompt="dame el saldo")
        now = task.started_at + timedelta(seconds=5)

        view = BackgroundTaskView.from_task(task, now=now)

        assert view.prompt_preview == "dame el saldo"

    def test_prompt_exactly_80_chars_keeps_intact(self) -> None:
        prompt_80 = "a" * 80
        task = _make_task(prompt=prompt_80)
        now = task.started_at + timedelta(seconds=1)

        view = BackgroundTaskView.from_task(task, now=now)

        assert view.prompt_preview == prompt_80
        assert len(view.prompt_preview) == 80

    def test_prompt_81_chars_truncates_with_ellipsis(self) -> None:
        prompt_81 = "a" * 81
        task = _make_task(prompt=prompt_81)
        now = task.started_at + timedelta(seconds=1)

        view = BackgroundTaskView.from_task(task, now=now)

        # 79 chars + "…" = 80 caracteres totales
        assert view.prompt_preview == ("a" * 79) + "…"
        assert len(view.prompt_preview) == 80

    def test_prompt_very_long_truncates_80_with_ellipsis(self) -> None:
        long_prompt = "investigá esto en muchas fuentes y avisame con detalle " * 10
        task = _make_task(prompt=long_prompt)
        now = task.started_at + timedelta(seconds=1)

        view = BackgroundTaskView.from_task(task, now=now)

        assert len(view.prompt_preview) == 80
        assert view.prompt_preview.endswith("…")
        assert view.prompt_preview[:-1] == long_prompt[:79]

    def test_elapsed_seconds_truncated_int(self) -> None:
        task = _make_task()
        now = task.started_at + timedelta(seconds=42, milliseconds=750)

        view = BackgroundTaskView.from_task(task, now=now)

        assert view.elapsed_seconds == 42

    def test_elapsed_seconds_zero_when_now_equal_started_at(self) -> None:
        task = _make_task()
        now = task.started_at

        view = BackgroundTaskView.from_task(task, now=now)

        assert view.elapsed_seconds == 0

    def test_view_propagates_id_target_and_status(self) -> None:
        task = _make_task(id="bg-7", status="running")
        now = task.started_at + timedelta(seconds=10)

        view = BackgroundTaskView.from_task(task, now=now)

        assert view.id == "bg-7"
        assert view.target_agent_id == "researcher"
        assert view.status == "running"


# ---------------------------------------------------------------------------
# bg-delegation-transcript — estados, fallo clasificado, inspección
# ---------------------------------------------------------------------------

_ALL_STATES = (
    "queued",
    "running",
    "delivering",
    "delivery_failed",
    "delivered",
    "cancelled",
    "dismissed",
    "interrupted",
    "awaiting_input",
)


class TestPersistedStates:
    """REQ-BGP-4 / REQ-BGD-9: nueve estados; los terminales ya no se purgan."""

    @pytest.mark.parametrize("status", _ALL_STATES)
    def test_task_accepts_nine_states(self, status: str) -> None:
        assert _make_task(status=status).status == status

    def test_fields_new_have_default_and_no_break_construction_existing(self) -> None:
        task = _make_task()

        assert task.run_started_at is None
        assert task.finished_at is None
        assert task.iterations_used is None
        assert task.result_status is None
        assert task.result_parse_error is False
        assert task.failure is None
        # Una task nueva en memoria no debe avisarse tras un restart: solo las
        # barridas como interrumpidas se marcan notified=False.
        assert task.notified is True

    @pytest.mark.parametrize("status", ["queued", "running", "delivering", "delivery_failed"])
    def test_view_accepts_states_live(self, status: str) -> None:
        task = _make_task(status=status)

        view = BackgroundTaskView.from_task(task, now=task.started_at)

        assert view.status == status

    def test_view_accepts_interrupted_pending_notice(self) -> None:
        """REQ-BGD-4 S1: una interrumpida sin avisar sigue visible para el padre."""
        task = _make_task(status="interrupted")

        view = BackgroundTaskView.from_task(task, now=task.started_at)

        assert view.status == "interrupted"

    def test_view_accepts_awaiting_input(self) -> None:
        """REQ-BGD-4/7: una pausa esperando respuesta sigue siendo asunto del padre."""
        task = _make_task(status="awaiting_input")

        view = BackgroundTaskView.from_task(task, now=task.started_at)

        assert view.status == "awaiting_input"

    @pytest.mark.parametrize("status", ["delivered", "cancelled", "dismissed"])
    def test_view_rejects_terminal(self, status: str) -> None:
        """REQ-BGD-4 S2: lo terminal se consulta con inspect, nunca viaja al prompt."""
        task = _make_task(status=status)

        with pytest.raises(ValidationError):
            BackgroundTaskView.from_task(task, now=task.started_at)


class TestDelegationFailure:
    def test_detail_and_kind_are_required_rest_has_default(self) -> None:
        failure = DelegationFailure(kind="timeout", detail="TimeoutError (no message)")

        assert failure.iterations_used == 0
        assert failure.elapsed_seconds == 0
        assert failure.last_step == ""
        assert failure.in_flight_tool is None
        assert failure.not_started_tools == []

    def test_kind_only_accepts_five_literals(self) -> None:
        with pytest.raises(ValidationError):
            DelegationFailure(kind="boom", detail="x")  # type: ignore[arg-type]

    def test_roundtrip_json_keeps_tool_flight(self) -> None:
        """El store guarda ``failure_json``: lo que entra tiene que salir igual."""
        failure = DelegationFailure(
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

        lap = DelegationFailure.model_validate_json(failure.model_dump_json())

        assert lap == failure
        assert lap.in_flight_tool is not None
        assert lap.in_flight_tool.name == "shell_exec"
        assert lap.not_started_tools == ["write_file"]

    def test_task_serializes_its_failure(self) -> None:
        task = _make_task(status="delivery_failed")
        task.failure = DelegationFailure(kind="exception", detail="RuntimeError (no message)")

        copy = BackgroundTask.model_validate(task.model_dump())

        assert copy.failure is not None
        assert copy.failure.kind == "exception"


class TestCancelOutcomeFinished:
    def test_finished_carries_state_terminal_task(self) -> None:
        res = CancelOutcome(outcome="finished", task_id="bg-1000", status="delivered")

        assert res.outcome == "finished"
        assert res.status == "delivered"

    def test_status_is_optional_other_outcomes(self) -> None:
        res = CancelOutcome(outcome="not_found", task_id="bg-1")

        assert res.status is None


class TestTaskInspection:
    def test_groups_task_steps_and_if_persisted(self) -> None:
        step = TranscriptEntry(
            seq=1,
            role=Role.USER,
            content="investigá X",
            created_at=datetime(2026, 5, 14, 10, 0, 1, tzinfo=timezone.utc),
        )

        insp = TaskInspection(
            task=_make_task(id="bg-1000"), messages=[step], messages_total=4, persisted=True
        )

        assert insp.task.id == "bg-1000"
        assert insp.messages[0].role is Role.USER
        assert insp.messages_total == 4
        assert insp.persisted is True
        # defaults del paso: sin tool_calls ni recorte
        assert step.tool_calls is None
        assert step.tool_call_id is None
        assert step.original_chars is None


class TestIncompleteTranscript:
    """El flag de transcript cortado viaja en la task (persistido) y en la inspección."""

    def test_task_new_no_incomplete(self) -> None:
        assert _make_task().transcript_incomplete is False

    def test_inspection_exposes_with_default_false(self) -> None:
        without = TaskInspection(task=_make_task(), messages=[], messages_total=0, persisted=True)
        with_ = TaskInspection(
            task=_make_task(),
            messages=[],
            messages_total=0,
            persisted=True,
            transcript_incomplete=True,
        )

        assert without.transcript_incomplete is False
        assert with_.transcript_incomplete is True


class TestWorkdirEnBackgroundTask:
    """REQ-BGW-3 / REQ-BGW-14: la fila guarda la ruta absoluta y los basenames de los insumos."""

    def test_without_workdir_nor_inputs_default(self) -> None:
        task = _make_task()

        assert task.workdir is None
        assert task.input_files == []

    def test_saves_workdir_inputs_and_serializes(self) -> None:
        task = _make_task()
        task.workdir = "/home/pi/ws/dwss/x7k2p9qa"
        task.input_files = ["a.md", "b.csv"]

        copy = BackgroundTask.model_validate(task.model_dump())

        assert copy.workdir == "/home/pi/ws/dwss/x7k2p9qa"
        assert copy.input_files == ["a.md", "b.csv"]

    def test_list_inputs_no_shares_between_instances(self) -> None:
        one, other = _make_task(), _make_task()

        one.input_files.append("a.md")

        assert other.input_files == []


class TestEnqueuedTask:
    def test_defaults_without_workdir(self) -> None:
        res = EnqueuedTask(task_id="bg-1000")

        assert res.task_id == "bg-1000"
        assert res.workdir is None
        assert res.workdir_unavailable is False
        assert res.input_files == []

    def test_with_workdir_inputs(self) -> None:
        res = EnqueuedTask(
            task_id="bg-1001", workdir="/ws/dwss/abcd1234", input_files=["a.md", "b.csv"]
        )

        assert res.workdir == "/ws/dwss/abcd1234"
        assert res.input_files == ["a.md", "b.csv"]

    def test_workdir_unavailable_marker_no_could_create(self) -> None:
        res = EnqueuedTask(task_id="bg-m1", workdir_unavailable=True)

        assert res.workdir is None
        assert res.workdir_unavailable is True


class TestWorkdirState:
    def test_entry_file_with_size_and_directory_without_size(self) -> None:
        file_path = WorkdirEntry(name="informe.md", kind="file", size_bytes=120)
        directory = WorkdirEntry(name="datos", kind="dir", size_bytes=None)

        assert file_path.size_bytes == 120
        assert directory.size_bytes is None

    def test_type_entry_invalid_rejects(self) -> None:
        with pytest.raises(ValidationError):
            WorkdirEntry(name="x", kind="socket", size_bytes=None)  # type: ignore[arg-type]

    def test_state_workdir_existing(self) -> None:
        status = WorkdirState(
            path="/ws/dwss/abcd1234",
            relative_path="dwss/abcd1234/",
            exists=True,
            entries=[WorkdirEntry(name="a.md", kind="file", size_bytes=3)],
            entries_total=1,
        )

        assert status.exists is True
        assert status.note is None
        assert status.entries[0].name == "a.md"

    def test_state_workdir_deleted_carries_note(self) -> None:
        status = WorkdirState(
            path="/ws/dwss/abcd1234",
            relative_path="dwss/abcd1234/",
            exists=False,
            entries=[],
            entries_total=0,
            note="workdir no longer exists",
        )

        assert status.exists is False
        assert status.note == "workdir no longer exists"

    def test_task_inspection_carries_workdir_optional(self) -> None:
        without = TaskInspection(task=_make_task(), messages=[], messages_total=0, persisted=True)
        with_ = TaskInspection(
            task=_make_task(),
            messages=[],
            messages_total=0,
            persisted=True,
            workdir=WorkdirState(
                path="/ws/dwss/abcd1234",
                relative_path="dwss/abcd1234/",
                exists=True,
                entries=[],
                entries_total=0,
            ),
        )

        assert without.workdir is None
        assert with_.workdir is not None
        assert with_.workdir.relative_path == "dwss/abcd1234/"


class TestInputFilesRejected:
    """REQ-BGW-11..13: el rechazo lleva un ``reason`` estable y la ruta ofensora."""

    def test_carries_reason_and_path(self) -> None:
        exc = InputFilesRejected("input_file_not_found", "notas/falta.md")

        assert exc.reason == "input_file_not_found"
        assert exc.path == "notas/falta.md"

    def test_message_english_and_names_path(self) -> None:
        exc = InputFilesRejected("input_file_outside_workspace", "../../etc/passwd")

        assert "outside your workspace" in str(exc)
        assert "../../etc/passwd" in str(exc)

    def test_is_exception(self) -> None:
        with pytest.raises(InputFilesRejected) as info:
            raise InputFilesRejected("input_file_not_a_file", "notas")

        assert "notas" in str(info.value)

    @pytest.mark.parametrize(
        ("reason", "fragment"),
        [
            ("input_files_require_background", "background mode"),
            ("input_files_require_workdir", "grant_workdir"),
            ("input_file_outside_workspace", "outside your workspace"),
            ("input_file_not_found", "not found"),
            ("input_file_not_a_file", "not a regular file"),
            ("input_file_name_collision", "share the name"),
            ("input_files_too_many", "Too many"),
            ("input_files_too_large", "too large"),
            ("input_files_workdir_unavailable", "working directory"),
            ("input_file_copy_failed", "copy"),
        ],
    )
    def test_each_reason_has_its_message_default(self, reason: str, fragment: str) -> None:
        exc = InputFilesRejected(reason, "x.md")  # type: ignore[arg-type]

        assert fragment in str(exc)

    def test_message_can_be_given_explicit(self) -> None:
        exc = InputFilesRejected("input_files_too_many", message="Too many input files (21 > 20).")

        assert str(exc) == "Too many input files (21 > 20)."
        assert exc.path is None

    def test_reason_unknown_falls_with_valueerror(self) -> None:
        with pytest.raises(ValueError):
            InputFilesRejected("nope")  # type: ignore[arg-type]


class TestPendingQuestion:
    """REQ-RES-4 / REQ-BGD-4/7 S3: la pregunta de una task en ``awaiting_input``."""

    def test_task_new_no_question(self) -> None:
        assert _make_task().question is None

    def test_question_lives_memory_and_no_is_field_persisted_required(self) -> None:
        task = _make_task(status="awaiting_input")
        task.question = "¿Cuál cuenta uso?"

        assert task.question == "¿Cuál cuenta uso?"

    def test_view_truncates_question_400_chars_120_with_ellipsis(self) -> None:
        task = _make_task(status="awaiting_input")
        task.question = "q" * 400

        view = BackgroundTaskView.from_task(task, now=task.started_at)

        assert view.question_preview is not None
        assert len(view.question_preview) == 120
        assert view.question_preview.endswith("…")
        assert view.question_preview[:-1] == "q" * 119

    def test_view_leaves_intact_question_short_and_exactly_120(self) -> None:
        short = _make_task(status="awaiting_input")
        short.question = "¿Cuál cuenta?"
        exact = _make_task(status="awaiting_input")
        exact.question = "x" * 120

        assert BackgroundTaskView.from_task(short, now=short.started_at).question_preview == (
            "¿Cuál cuenta?"
        )
        assert BackgroundTaskView.from_task(exact, now=exact.started_at).question_preview == (
            "x" * 120
        )

    @pytest.mark.parametrize("status", ["queued", "running", "delivering", "interrupted"])
    def test_other_states_has_no_question_preview_even_if_task_has_question(
        self, status: str
    ) -> None:
        task = _make_task(status=status)
        task.question = "residuo"

        view = BackgroundTaskView.from_task(task, now=task.started_at)

        assert view.question_preview is None
        assert view.resumable is None

    def test_awaiting_input_without_question_memory_no_invents(self) -> None:
        task = _make_task(status="awaiting_input")

        view = BackgroundTaskView.from_task(task, now=task.started_at)

        assert view.question_preview is None

    def test_awaiting_input_is_resumable_except_transcript_incomplete(self) -> None:
        healthy = _make_task(status="awaiting_input")
        broken = _make_task(status="awaiting_input")
        broken.transcript_incomplete = True

        assert BackgroundTaskView.from_task(healthy, now=healthy.started_at).resumable is True
        assert BackgroundTaskView.from_task(broken, now=broken.started_at).resumable is False


class TestResumeOutcome:
    """REQ-RES-7: el port ``resume`` devuelve uno de diez desenlaces honestos."""

    _THE_TEN = (
        "resumed",
        "not_found",
        "not_awaiting",
        "already_resuming",
        "transcript_incomplete",
        "no_iterations_left",
        "target_mismatch",
        "target_not_allowed",
        "unknown_target",
        "unavailable",
    )

    def test_exposes_exactly_ten_outcomes(self) -> None:
        from typing import get_args

        from inaki.kernel.domain.background_task import ResumeOutcomeKind

        assert set(get_args(ResumeOutcomeKind)) == set(self._THE_TEN)
        assert len(get_args(ResumeOutcomeKind)) == 10

    @pytest.mark.parametrize("outcome", _THE_TEN)
    def test_accepts_each_outcome(self, outcome: str) -> None:
        assert ResumeOutcome(outcome=outcome, task_id="bg-1").outcome == outcome  # type: ignore[arg-type]

    def test_outcome_unknown_rejects(self) -> None:
        with pytest.raises(ValidationError):
            ResumeOutcome(outcome="boom", task_id="bg-1")  # type: ignore[arg-type]

    def test_fields_optional_have_default_none(self) -> None:
        res = ResumeOutcome(outcome="not_found", task_id="bg-1")

        assert res.status is None
        assert res.target_agent_id is None
        assert res.iterations_left is None
        assert res.detail is None

    def test_resumed_carries_iterations_remaining(self) -> None:
        res = ResumeOutcome(
            outcome="resumed", task_id="bg-1", target_agent_id="researcher", iterations_left=6
        )

        assert res.iterations_left == 6
        assert res.target_agent_id == "researcher"

    def test_not_awaiting_names_state(self) -> None:
        res = ResumeOutcome(outcome="not_awaiting", task_id="bg-1", status="delivered")

        assert res.status == "delivered"


class TestAwaitingInputIsNotTerminal:
    """REQ-RES-4: ``awaiting_input`` es un estado vivo, no terminal ni terminado."""

    def test_no_is_state_terminal_nor_finished(self) -> None:
        from typing import get_args

        from inaki.kernel.domain.background_task import (
            FinishedBackgroundTaskStatus,
            LiveBackgroundTaskStatus,
        )

        assert "awaiting_input" in get_args(LiveBackgroundTaskStatus)
        assert "awaiting_input" not in get_args(FinishedBackgroundTaskStatus)

    def test_cancel_can_report_awaiting_input_as_state_task(self) -> None:
        res = CancelOutcome(outcome="dismissed", task_id="bg-1", status="awaiting_input")

        assert res.status == "awaiting_input"
