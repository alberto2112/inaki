"""Tests de BackgroundTasksTool: list/cancel/inspect sobre la cola de delegaciones async.

La cola se mockea: acá se verifica el contrato de la tool (acciones, mensajes que
lee el LLM, ligado al caller), no la mecánica de cancelación (eso vive en
``test_background_queue.py``).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from inaki.agents.delegation.background_tasks_tool import BackgroundTasksTool
from inaki.kernel.domain.background_task import (
    BackgroundTask,
    BackgroundTaskView,
    CancelOutcome,
    DelegationFailure,
    InFlightToolCall,
    TaskInspection,
    TranscriptEntry,
    WorkdirEntry,
    WorkdirState,
)
from inaki.shared.message import Role


def _tool(
    *,
    snapshot=None,
    cancel_outcome: CancelOutcome | None = None,
    inspection: TaskInspection | None = None,
):
    queue = MagicMock()
    queue.snapshot_inflight = MagicMock(return_value=snapshot or [])
    queue.cancel = AsyncMock(return_value=cancel_outcome)
    queue.inspect = AsyncMock(return_value=inspection)
    return BackgroundTasksTool(queue=queue, caller_agent_id="inaki"), queue


class TestList:
    async def test_list_tasks_caller(self) -> None:
        view = BackgroundTaskView(
            id="bg-2",
            target_agent_id="researcher",
            prompt_preview="investigá X",
            elapsed_seconds=21600,
            status="delivery_failed",
            error="RuntimeError: boom",
        )
        tool, queue = _tool(snapshot=[view])

        res = await tool.execute(action="list")

        assert res.success
        queue.snapshot_inflight.assert_called_once_with("inaki")
        tasks = json.loads(res.output)["tasks"]
        assert tasks[0]["id"] == "bg-2"
        assert tasks[0]["status"] == "delivery_failed"
        assert tasks[0]["error"] == "RuntimeError: boom"

    async def test_list_empty_explains_per_no_there_is_nothing(self) -> None:
        tool, _ = _tool()

        res = await tool.execute(action="list")

        payload = json.loads(res.output)
        assert payload["tasks"] == []
        # REQ-BGD-8 S2: la cola es durable, la nota ya no dice que un restart pierde tasks.
        assert "restart" not in payload["note"]
        assert "lost" not in payload["note"]
        assert "inspect" in payload["note"]


class TestCancel:
    async def test_cancel_require_task_id(self) -> None:
        tool, queue = _tool()

        res = await tool.execute(action="cancel")

        assert not res.success
        queue.cancel.assert_not_called()

    async def test_cancel_bind_task_caller(self) -> None:
        tool, queue = _tool(cancel_outcome=CancelOutcome(outcome="cancelled", task_id="bg-2"))

        res = await tool.execute(action="cancel", task_id="bg-2")

        assert res.success
        queue.cancel.assert_called_once_with("bg-2", "inaki")
        assert json.loads(res.output)["outcome"] == "cancelled"

    async def test_dismiss_return_result_error(self) -> None:
        tool, _ = _tool(
            cancel_outcome=CancelOutcome(
                outcome="dismissed",
                task_id="bg-2",
                result="[bg-2] el informe completo",
                error="RuntimeError: boom",
            )
        )

        res = await tool.execute(action="cancel", task_id="bg-2")

        payload = json.loads(res.output)
        assert res.success
        assert payload["result"] == "[bg-2] el informe completo"
        assert payload["delivery_error"] == "RuntimeError: boom"

    async def test_not_found_no_claim_never_existed(self) -> None:
        """Invariante search-history-retention-horizon: "no la tengo" no es "no existe" — el
        mensaje nombra las causas posibles (REQ-BGD-8 S3)."""
        tool, _ = _tool(cancel_outcome=CancelOutcome(outcome="not_found", task_id="bg-9"))

        res = await tool.execute(action="cancel", task_id="bg-9")

        assert not res.success
        assert "already delivered" in res.output
        assert "cancelled" in res.output
        assert "pruned" in res.output
        assert "does not exist" not in res.output
        assert "in-memory" not in res.output
        assert "restart" not in res.output

    async def test_cancel_finished_say_state_ends_up(self) -> None:
        tool, _ = _tool(
            cancel_outcome=CancelOutcome(outcome="finished", task_id="bg-5", status="delivered")
        )

        res = await tool.execute(action="cancel", task_id="bg-5")

        payload = json.loads(res.output)
        assert res.success
        assert payload["outcome"] == "finished"
        assert payload["status"] == "delivered"
        assert "nothing to cancel" in payload["message"]
        assert "inspect" in payload["message"]

    async def test_discard_interrupted_no_pretend_was_result(self) -> None:
        """Una ``interrupted`` no tiene resultado: el mensaje no dice que "había terminado"."""
        tool, _ = _tool(
            cancel_outcome=CancelOutcome(outcome="dismissed", task_id="bg-5", status="interrupted")
        )

        res = await tool.execute(action="cancel", task_id="bg-5")

        payload = json.loads(res.output)
        assert res.success
        assert payload["outcome"] == "dismissed"
        assert "interrupted" in payload["message"]
        assert "had finished" not in payload["message"]
        assert payload["result"] is None

    async def test_delivering_no_cancel(self) -> None:
        tool, _ = _tool(cancel_outcome=CancelOutcome(outcome="delivering", task_id="bg-2"))

        res = await tool.execute(action="cancel", task_id="bg-2")

        assert not res.success
        assert "being delivered" in res.output

    async def test_action_unknown(self) -> None:
        tool, _ = _tool()

        res = await tool.execute(action="purge")

        assert not res.success
        assert "list, cancel, inspect" in res.output


# ---------------------------------------------------------------------------
# inspect (REQ-BGI-1 / REQ-BGI-3)
# ---------------------------------------------------------------------------

_T0 = datetime(2026, 10, 25, 12, 0, 0, tzinfo=timezone.utc)


def _task(**fields) -> BackgroundTask:
    base: dict[str, Any] = dict(
        id="bg-1003",
        caller_agent_id="inaki",
        target_agent_id="researcher",
        prompt="investigá X",
        system_prompt=None,
        channel="telegram",
        chat_id="42",
        max_iterations=10,
        timeout_seconds=300,
        started_at=_T0,
        status="delivered",
    )
    base.update(fields)
    return BackgroundTask(**base)


def _step(seq: int, role: Role = Role.ASSISTANT, content: str = "hola", **extra) -> TranscriptEntry:
    return TranscriptEntry(seq=seq, role=role, content=content, created_at=_T0, **extra)


def _inspection(task: BackgroundTask | None = None, **fields) -> TaskInspection:
    base: dict[str, Any] = dict(task=task or _task(), messages=[], messages_total=0, persisted=True)
    base.update(fields)
    return TaskInspection(**base)


class TestInspect:
    async def test_require_task_id(self) -> None:
        tool, queue = _tool()

        res = await tool.execute(action="inspect")

        assert not res.success
        assert res.error == "task_id is required for action=inspect."
        queue.inspect.assert_not_called()

    async def test_bind_query_caller_use_10_steps_per_default(self) -> None:
        tool, queue = _tool(inspection=_inspection())

        res = await tool.execute(action="inspect", task_id="bg-1003")

        assert res.success
        queue.inspect.assert_awaited_once_with("bg-1003", "inaki", last_n=10)

    async def test_last_n_respected_capped_50(self) -> None:
        tool, queue = _tool(inspection=_inspection())

        await tool.execute(action="inspect", task_id="bg-1003", last_n=3)
        await tool.execute(action="inspect", task_id="bg-1003", last_n=500)
        await tool.execute(action="inspect", task_id="bg-1003", last_n=0)

        assert [c.kwargs["last_n"] for c in queue.inspect.await_args_list] == [3, 50, 1]

    async def test_last_n_no_number_error_clear(self) -> None:
        tool, queue = _tool(inspection=_inspection())

        res = await tool.execute(action="inspect", task_id="bg-1003", last_n="muchos")

        assert not res.success
        assert "last_n" in res.output
        queue.inspect.assert_not_called()

    async def test_task_no_found_say_no_have_without_claiming_nonexistence(
        self,
    ) -> None:
        """REQ-BGI-3 S1 + invariante search-history-retention-horizon."""
        tool, _ = _tool(inspection=None)

        res = await tool.execute(action="inspect", task_id="bg-1001")

        assert not res.success
        assert "I no longer have bg-1001" in res.output
        assert "14 days" in res.output
        assert "last 20" in res.output
        assert "not one of your tasks" in res.output
        for forbidden in ("doesn't exist", "does not exist", "never existed"):
            assert forbidden not in res.output

    async def test_show_state_times_budget_result(self) -> None:
        start = datetime(2026, 10, 25, 12, 0, 5, tzinfo=timezone.utc)
        fin = datetime(2026, 10, 25, 12, 1, 0, tzinfo=timezone.utc)
        task = _task(
            run_started_at=start,
            finished_at=fin,
            iterations_used=4,
            result_status="success",
            result_parse_error=False,
        )
        tool, _ = _tool(inspection=_inspection(task, messages=[_step(1)], messages_total=1))

        res = await tool.execute(action="inspect", task_id="bg-1003")

        d = json.loads(res.output)
        assert d["task_id"] == "bg-1003"
        assert d["status"] == "delivered"
        assert d["target_agent_id"] == "researcher"
        assert d["prompt"] == "investigá X"
        assert d["created_at"] == _T0.isoformat()
        assert d["run_started_at"] == start.isoformat()
        assert d["finished_at"] == fin.isoformat()
        assert d["budget"] == {"timeout_seconds": 300, "max_iterations": 10}
        assert d["iterations_used"] == 4
        assert d["outcome"] == {"result_status": "success", "result_parse_error": False}
        assert d["failure"] is None
        assert d["persisted"] is True
        assert d["messages_total"] == 1
        assert d["messages_omitted"] == 0

    async def test_task_without_outcome_still_no_invent_outcome(self) -> None:
        tool, _ = _tool(inspection=_inspection(_task(status="running")))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["status"] == "running"
        assert d["outcome"] is None
        assert d["run_started_at"] is None

    async def test_failure_expose_kind_detail_last_step_tool_flight(self) -> None:
        """REQ-BGI-1 S1: timeout con la tool sin par visible."""
        failure = DelegationFailure(
            kind="timeout",
            detail="TimeoutError (no message)",
            iterations_used=3,
            elapsed_seconds=300,
            last_step="called shell_exec",
            in_flight_tool=InFlightToolCall(
                tool_call_id="c1", name="shell_exec", arguments_preview='{"cmd": "make"}'
            ),
            not_started_tools=["write_file"],
        )
        tool, _ = _tool(inspection=_inspection(_task(status="delivered", failure=failure)))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["failure"]["kind"] == "timeout"
        assert d["failure"]["detail"] == "TimeoutError (no message)"
        assert d["failure"]["last_step"] == "called shell_exec"
        assert d["failure"]["in_flight_tool"] == {
            "name": "shell_exec",
            "tool_call_id": "c1",
            "arguments_preview": '{"cmd": "make"}',
        }
        assert d["failure"]["not_started_tools"] == ["write_file"]
        assert d["budget"]["timeout_seconds"] == 300

    async def test_error_deliver_travels_if_there_is(self) -> None:
        task = _task(status="delivery_failed", error="RuntimeError: boom")
        tool, _ = _tool(inspection=_inspection(task))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["delivery_error"] == "RuntimeError: boom"

    async def test_steps_carry_role_content_and_tool_call_pairing(self) -> None:
        steps = [
            _step(1, Role.USER, "investigá X"),
            _step(
                2,
                Role.ASSISTANT,
                "",
                tool_calls=[
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "web_fetch", "arguments": '{"url": "http://x"}'},
                    }
                ],
            ),
            _step(3, Role.TOOL, "<html>", tool_call_id="c1"),
        ]
        tool, _ = _tool(inspection=_inspection(messages=steps, messages_total=3))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert [m["seq"] for m in d["messages"]] == [1, 2, 3]
        assert d["messages"][0] == {
            "seq": 1,
            "role": "user",
            "content": "investigá X",
            "tool_calls": None,
            "tool_call_id": None,
            "truncated_from": None,
        }
        assert d["messages"][1]["tool_calls"] == [
            {"id": "c1", "name": "web_fetch", "arguments": '{"url": "http://x"}'}
        ]
        assert d["messages"][2]["tool_call_id"] == "c1"

    async def test_tool_call_without_reply_see_without_tool_message(self) -> None:
        """REQ-BGP-2 S2 visto desde el tool: el assistant con tool_call c1 y nada después."""
        steps = [
            _step(
                1,
                Role.ASSISTANT,
                "",
                tool_calls=[
                    {"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}
                ],
            )
        ]
        tool, _ = _tool(inspection=_inspection(messages=steps, messages_total=1))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["messages"][0]["tool_calls"][0]["id"] == "c1"
        assert all(m["role"] != "tool" for m in d["messages"])

    async def test_count_steps_omitted(self) -> None:
        tool, _ = _tool(inspection=_inspection(messages=[_step(9), _step(10)], messages_total=10))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["messages_total"] == 10
        assert d["messages_omitted"] == 8

    async def test_content_long_capped_1500_with_head_tail(self) -> None:
        long_text = "A" * 3000 + "FIN-DEL-TRACEBACK"
        tool, _ = _tool(
            inspection=_inspection(messages=[_step(1, content=long_text)], messages_total=1)
        )

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        content = d["messages"][0]["content"]
        assert content.startswith("A" * 100)
        assert content.endswith("FIN-DEL-TRACEBACK")
        assert "characters omitted" in content
        assert len(content) < 1700

    async def test_content_short_leave_intact(self) -> None:
        tool, _ = _tool(
            inspection=_inspection(messages=[_step(1, content="x" * 1500)], messages_total=1)
        )

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["messages"][0]["content"] == "x" * 1500

    async def test_trim_store_reported_as_truncated_from(self) -> None:
        step = _step(1, content="recortado", original_chars=50000)
        tool, _ = _tool(inspection=_inspection(messages=[step], messages_total=1))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["messages"][0]["truncated_from"] == 50000

    async def test_arguments_long_tool_call_capped(self) -> None:
        huge = '{"content": "' + "Z" * 5000 + '"}'
        step = _step(
            1,
            tool_calls=[
                {"id": "c1", "type": "function", "function": {"name": "w", "arguments": huge}}
            ],
        )
        tool, _ = _tool(inspection=_inspection(messages=[step], messages_total=1))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert len(d["messages"][0]["tool_calls"][0]["arguments"]) < 1700

    async def test_prompt_capped_500(self) -> None:
        tool, _ = _tool(inspection=_inspection(_task(prompt="p" * 2000)))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert len(d["prompt"]) <= 501

    async def test_without_transcript_durable_declare_note(self) -> None:
        """REQ-BGP-8: ``bg-m*`` o store caído → ``persisted=False``, y el tool lo dice."""
        tool, _ = _tool(
            inspection=_inspection(_task(id="bg-m3", status="running"), persisted=False)
        )

        d = json.loads((await tool.execute(action="inspect", task_id="bg-m3")).output)

        assert d["persisted"] is False
        assert d["messages"] == []
        assert "no durable transcript" in d["note"]

    async def test_transcript_incomplete_declare_note(self) -> None:
        tool, _ = _tool(inspection=_inspection(transcript_incomplete=True))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["persisted"] is True
        assert "incomplete" in d["note"]

    async def test_transcript_complete_no_carry_note(self) -> None:
        tool, _ = _tool(inspection=_inspection())

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert "note" not in d


class TestToolSchema:
    def test_inspect_action_enum_last_n_param(self) -> None:
        tool, _ = _tool()
        props = tool.parameters_schema["properties"]

        assert "inspect" in props["action"]["enum"]
        assert props["last_n"]["type"] == "integer"
        assert "max 50" in props["last_n"]["description"]

    def test_description_mention_inspect_no_say_restart_loses_tasks(self) -> None:
        tool, _ = _tool()
        texts = (tool.description, json.dumps(tool.parameters_schema))

        assert "inspect" in tool.description
        for t in texts:
            assert "restart" not in t
            assert "lost" not in t
            assert "in-memory" not in t


class TestInspectWorkdirAndInputs:
    """REQ-BGW-9 / REQ-BGW-14: ``workdir`` e ``input_files`` en el JSON de ``inspect``."""

    async def test_without_workdir_null_inputs_list_empty(self) -> None:
        tool, _ = _tool(inspection=_inspection())

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["workdir"] is None
        assert d["input_files"] == []

    async def test_with_workdir_show_path_relative_absolute_listing(self) -> None:
        status = WorkdirState(
            path="/ws/dwss/x7k2p9qa",
            relative_path="dwss/x7k2p9qa/",
            exists=True,
            entries=[
                WorkdirEntry(name="informe.md", kind="file", size_bytes=120),
                WorkdirEntry(name="grafs", kind="dir"),
            ],
            entries_total=2,
        )
        tool, _ = _tool(inspection=_inspection(workdir=status))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["workdir"] == {
            "path": "dwss/x7k2p9qa/",
            "absolute_path": "/ws/dwss/x7k2p9qa",
            "exists": True,
            "entries": [
                {"name": "informe.md", "type": "file", "size_bytes": 120},
                {"name": "grafs", "type": "dir", "size_bytes": None},
            ],
            "entries_total": 2,
            "entries_omitted": 0,
        }

    async def test_listing_capped_reported_how_many_entries_were_left_out(self) -> None:
        status = WorkdirState(
            path="/ws/dwss/x7k2p9qa",
            relative_path="dwss/x7k2p9qa/",
            exists=True,
            entries=[WorkdirEntry(name=f"f{i}", kind="file", size_bytes=1) for i in range(20)],
            entries_total=35,
        )
        tool, _ = _tool(inspection=_inspection(workdir=status))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["workdir"]["entries_total"] == 35
        assert d["workdir"]["entries_omitted"] == 15
        assert len(d["workdir"]["entries"]) == 20

    async def test_workdir_deleted_say_no_exist_no_list_nothing(self) -> None:
        status = WorkdirState(
            path="/ws/dwss/x7k2p9qa",
            relative_path="dwss/x7k2p9qa/",
            exists=False,
            entries=[],
            entries_total=0,
            note="workdir no longer exists",
        )
        tool, _ = _tool(inspection=_inspection(workdir=status))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["workdir"]["exists"] is False
        assert d["workdir"]["note"] == "workdir no longer exists"
        assert d["workdir"]["entries"] == []

    async def test_inputs_listed_per_basename(self) -> None:
        tool, _ = _tool(inspection=_inspection(_task(input_files=["a.md", "b.csv"])))

        d = json.loads((await tool.execute(action="inspect", task_id="bg-1003")).output)

        assert d["input_files"] == ["a.md", "b.csv"]


# ---------------------------------------------------------------------------
# awaiting_input: list / inspect / cancel (REQ-BGI-1 S5, REQ-BGI-6)
# ---------------------------------------------------------------------------

_LONG_QUESTION = "¿Qué rango de fechas querés? " + "detalle " * 60


def _paused(**fields) -> BackgroundTask:
    return _task(
        status="awaiting_input",
        result="[bg-1003] needs_input: ...",
        result_status="needs_input",
        question=_LONG_QUESTION,
        **fields,
    )


class TestAwaitingInput:
    async def test_list_show_question_truncated_as_resume(self) -> None:
        view = BackgroundTaskView.from_task(_paused(), now=_T0)
        tool, _ = _tool(snapshot=[view])

        res = await tool.execute(action="list")

        payload = json.loads(res.output)
        task = payload["tasks"][0]
        assert task["status"] == "awaiting_input"
        assert task["question_preview"].endswith("…")
        assert len(task["question_preview"]) <= 120
        assert task["resumable"] is True
        assert 'delegate(resume="bg-N", task=' in payload["note"]
        assert "action=cancel" in payload["note"]

    async def test_list_without_paused_no_add_note_resume(self) -> None:
        view = BackgroundTaskView(
            id="bg-2",
            target_agent_id="researcher",
            prompt_preview="x",
            elapsed_seconds=3,
            status="running",
        )
        tool, _ = _tool(snapshot=[view])

        res = await tool.execute(action="list")

        assert "note" not in json.loads(res.output)

    async def test_inspect_show_question_complete_as_resume(self) -> None:
        tool, _ = _tool(inspection=_inspection(_paused()))

        res = await tool.execute(action="inspect", task_id="bg-1003")

        payload = json.loads(res.output)
        assert res.success
        assert payload["status"] == "awaiting_input"
        assert payload["pending_question"] == _LONG_QUESTION
        assert payload["resumable"] is True
        assert 'delegate(resume="bg-1003", task=' in payload["how_to_resume"]
        assert "action=cancel" in payload["how_to_resume"]

    async def test_inspect_pause_no_resumable_only_offer_cancel(self) -> None:
        tool, _ = _tool(inspection=_inspection(_paused(transcript_incomplete=True)))

        res = await tool.execute(action="inspect", task_id="bg-1003")

        payload = json.loads(res.output)
        assert payload["resumable"] is False
        assert "pending_question" in payload
        assert "delegate(resume" not in payload["how_to_resume"]
        assert "cannot be resumed" in payload["how_to_resume"]
        assert "delegate again including the answer" in payload["how_to_resume"]

    async def test_inspect_pause_without_question_memory_no_invent(self) -> None:
        task = _task(status="awaiting_input", result="[bg-1003] needs_input: ...")
        tool, _ = _tool(inspection=_inspection(task))

        res = await tool.execute(action="inspect", task_id="bg-1003")

        payload = json.loads(res.output)
        assert payload["pending_question"] is None

    async def test_inspect_other_states_no_carry_fields_pause(self) -> None:
        tool, _ = _tool(inspection=_inspection(_task(status="delivered")))

        res = await tool.execute(action="inspect", task_id="bg-1003")

        payload = json.loads(res.output)
        for field in ("pending_question", "resumable", "how_to_resume"):
            assert field not in payload

    async def test_cancel_awaiting_input_use_own_text_return_question(
        self,
    ) -> None:
        tool, _ = _tool(
            cancel_outcome=CancelOutcome(
                outcome="dismissed",
                task_id="bg-5",
                status="awaiting_input",
                result="[bg-5] needs_input: ¿qué fechas?",
            )
        )

        res = await tool.execute(action="cancel", task_id="bg-5")

        payload = json.loads(res.output)
        assert res.success
        assert payload["outcome"] == "dismissed"
        assert payload["message"] == (
            "The child was waiting for your answer; the task is dismissed and will not continue."
        )
        assert payload["result"] == "[bg-5] needs_input: ¿qué fechas?"
        assert "had finished" not in payload["message"]
        assert "delivery_error" not in payload

    def test_description_mention_awaiting_input_resume(self) -> None:
        tool, _ = _tool()

        assert "awaiting_input" in tool.description
        assert "resume" in tool.description
        assert "\n" not in tool.description
