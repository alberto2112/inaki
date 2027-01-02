"""Tests de ``SQLiteBackgroundTaskStore`` (SQLite real en ``tmp_path``).

Cubre REQ-BGP-1 (ids durables), -2 (transcript incremental y pareo crudo), -3 (cap
cabeza+cola), -4 (estados y resultado persistido) y -7 (retención en TASKS con dos
cotas simultáneas). El store es un adapter aislado: acá no hay cola ni agentes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import pytest_asyncio

from inaki.agents.delegation.ports import PruneResult, NonResumableTranscript
from inaki.agents.delegation.sqlite_task_store import (
    MESSAGE_CAP_CHARS,
    RETENTION_DAYS,
    RETENTION_LAST,
    SQLiteBackgroundTaskStore,
    was_bounded,
)
from inaki.kernel.domain.background_task import (
    BackgroundTask,
    DelegationFailure,
    InFlightToolCall,
)
from inaki.shared.message import Message, Role

_NOW = datetime(2026, 10, 25, 12, 0, 0, tzinfo=timezone.utc)


def _task(*, caller: str = "inaki", prompt: str = "investigá X", status: str = "queued"):
    return BackgroundTask(
        id="",  # el id lo asigna el store
        caller_agent_id=caller,
        target_agent_id="researcher",
        prompt=prompt,
        system_prompt="Sos un investigador.",
        channel="telegram",
        chat_id="42",
        max_iterations=10,
        timeout_seconds=300,
        started_at=_NOW - timedelta(minutes=1),
        status=status,  # type: ignore[arg-type]
    )


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    s = SQLiteBackgroundTaskStore(tmp_path / "background_tasks.db")
    await s.open()
    yield s
    await s.close()


async def _create(
    store: SQLiteBackgroundTaskStore,
    *,
    caller: str = "inaki",
    status: str = "delivered",
    ago: timedelta = timedelta(hours=1),
    notified: bool = True,
) -> str:
    """Crea una task y la deja en ``status`` terminada ``hace`` tiempo."""
    task_id = await store.create(_task(caller=caller))
    await store.update(task_id, status=status, finished_at=_NOW - ago, notified=notified)
    return task_id


async def _ids_of(store: SQLiteBackgroundTaskStore, *statuses: str) -> set[str]:
    return {t.id for t in await store.list_by_status(statuses)}


_ALL = (
    "queued",
    "running",
    "delivering",
    "delivery_failed",
    "delivered",
    "cancelled",
    "dismissed",
    "interrupted",
)


# ---------------------------------------------------------------------------
# REQ-BGP-1 — ids durables
# ---------------------------------------------------------------------------


class TestIds:
    async def test_first_task_of_new_db_is_bg_1000_and_second_bg_1001(self, store) -> None:
        assert await store.create(_task()) == "bg-1000"
        assert await store.create(_task()) == "bg-1001"

    async def test_reopening_db_does_not_reseed_counter(self, tmp_path: Path) -> None:
        """REQ-BGP-1 S2: tras un restart el siguiente id continúa, no vuelve a 1000."""
        path = tmp_path / "bg.db"
        s1 = SQLiteBackgroundTaskStore(path)
        await s1.open()
        for expected in ("bg-1000", "bg-1001", "bg-1002"):
            assert await s1.create(_task()) == expected
        await s1.close()

        s2 = SQLiteBackgroundTaskStore(path)
        await s2.open()
        try:
            assert await s2.create(_task()) == "bg-1003"
        finally:
            await s2.close()

    async def test_pruned_id_is_not_reused_even_after_pruning_all_and_reopening(
        self, tmp_path: Path
    ) -> None:
        """REQ-BGP-1 S3: la tabla vacía NO es una tabla nueva (no se re-siembra)."""
        path = tmp_path / "bg.db"
        s1 = SQLiteBackgroundTaskStore(path)
        await s1.open()
        for _ in range(3):
            await _create(s1, ago=timedelta(days=30))
        assert (await s1.prune(_NOW)).deleted == 3
        assert await s1.list_by_status(_ALL) == []
        await s1.close()

        s2 = SQLiteBackgroundTaskStore(path)
        await s2.open()
        try:
            assert await s2.create(_task()) == "bg-1003"
        finally:
            await s2.close()

    async def test_open_is_idempotent(self, store) -> None:
        await store.open()

        assert await store.create(_task()) == "bg-1000"


# ---------------------------------------------------------------------------
# Esquema: WAL, claves foráneas, persistencia de campos
# ---------------------------------------------------------------------------


class TestSchemaAndFields:
    async def test_db_stays_in_wal(self, store, tmp_path: Path) -> None:
        with_ = sqlite3.connect(tmp_path / "background_tasks.db")
        try:
            assert with_.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        finally:
            with_.close()

    async def test_roundtrip_of_newly_created_task(self, store) -> None:
        task_id = await store.create(_task(prompt="investigá el saldo"))

        task = await store.get(task_id, "inaki")

        assert task is not None
        assert task.id == task_id
        assert task.status == "queued"
        assert task.caller_agent_id == "inaki"
        assert task.target_agent_id == "researcher"
        assert task.prompt == "investigá el saldo"
        assert task.system_prompt == "Sos un investigador."
        assert (task.channel, task.chat_id) == ("telegram", "42")
        assert (task.max_iterations, task.timeout_seconds) == (10, 300)
        assert task.started_at == _NOW - timedelta(minutes=1)
        assert task.notified is True
        assert task.result is None

    async def test_system_prompt_none_is_kept_as_none(self, store) -> None:
        t = _task()
        t.system_prompt = None
        task_id = await store.create(t)

        assert (await store.get(task_id, "inaki")).system_prompt is None  # type: ignore[union-attr]

    async def test_update_persists_timeline_and_outcome_fields(self, store) -> None:
        task_id = await store.create(_task())
        start = _NOW - timedelta(seconds=40)

        await store.update(
            task_id,
            status="delivery_failed",
            run_started_at=start,
            finished_at=_NOW,
            iterations_used=4,
            result="[bg-1000] success: listo",
            result_status="success",
            result_parse_error=True,
            error="RuntimeError: provider caído",
            notified=False,
        )

        task = await store.get(task_id, "inaki")
        assert task is not None
        assert task.status == "delivery_failed"
        assert task.run_started_at == start
        assert task.finished_at == _NOW
        assert task.iterations_used == 4
        assert task.result == "[bg-1000] success: listo"
        assert task.result_status == "success"
        assert task.result_parse_error is True
        assert task.error == "RuntimeError: provider caído"
        assert task.notified is False

    async def test_update_is_idempotent(self, store) -> None:
        task_id = await store.create(_task())

        await store.update(task_id, status="running", iterations_used=2)
        await store.update(task_id, status="running", iterations_used=2)

        task = await store.get(task_id, "inaki")
        assert task is not None
        assert (task.status, task.iterations_used) == ("running", 2)

    async def test_update_with_unknown_field_fails_loudly(self, store) -> None:
        task_id = await store.create(_task())

        with pytest.raises(ValueError, match="color"):
            await store.update(task_id, color="rojo")

    async def test_classified_failure_does_full_roundtrip(self, store) -> None:
        task_id = await store.create(_task())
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

        await store.update(task_id, failure=failure)

        task = await store.get(task_id, "inaki")
        assert task is not None
        assert task.failure == failure

    async def test_update_failure_none_deletes_the_failure(self, store) -> None:
        task_id = await store.create(_task())
        await store.update(task_id, failure=DelegationFailure(kind="exception", detail="X: y"))

        await store.update(task_id, failure=None)

        assert (await store.get(task_id, "inaki")).failure is None  # type: ignore[union-attr]

    async def test_save_outcome_persists_status_result_and_failure_together(self, store) -> None:
        """REQ-BGP-4 S1: el resultado queda guardado ANTES del dispatch, completo."""
        task_id = await store.create(_task())
        task = await store.get(task_id, "inaki")
        assert task is not None
        result = "[bg-1000] success: " + "x" * 100_000  # nunca se recorta
        task.status = "delivering"
        task.result = result
        task.result_status = "success"
        task.iterations_used = 5
        task.finished_at = _NOW
        task.failure = DelegationFailure(kind="exception", detail="OSError: x")

        await store.save_outcome(task)

        read_back = await store.get(task_id, "inaki")
        assert read_back is not None
        assert read_back.status == "delivering"
        assert read_back.result == result
        assert read_back.result_status == "success"
        assert read_back.iterations_used == 5
        assert read_back.finished_at == _NOW
        assert read_back.failure is not None
        assert read_back.failure.kind == "exception"


# ---------------------------------------------------------------------------
# get / list_by_status
# ---------------------------------------------------------------------------


class TestReads:
    async def test_get_of_other_caller_is_none_same_as_nonexistent(self, store) -> None:
        task_id = await store.create(_task(caller="inaki"))

        assert await store.get(task_id, "anacleto") is None
        assert await store.get("bg-9999", "inaki") is None

    @pytest.mark.parametrize("odd", ["bg-m1", "bg-", "bg-abc", "1000", "", "bg-1000; DROP TABLE"])
    async def test_get_with_non_durable_ids_is_none_without_raising(self, store, odd: str) -> None:
        await store.create(_task())

        assert await store.get(odd, "inaki") is None

    async def test_list_by_status_filters_and_sorts_by_id(self, store) -> None:
        a = await _create(store, status="delivered")
        b = await _create(store, status="delivery_failed")
        c = await _create(store, status="delivered")

        tasks = await store.list_by_status(["delivered"])

        assert [t.id for t in tasks] == [a, c]
        assert b not in {t.id for t in tasks}

    async def test_list_by_status_empty_returns_empty_list(self, store) -> None:
        await _create(store, status="delivered")

        assert await store.list_by_status([]) == []

    async def test_pending_notices_are_the_unwarned_interrupted(self, store) -> None:
        unwarned = await _create(store, status="interrupted", notified=False)
        await _create(store, status="interrupted", notified=True)
        await _create(store, status="delivered", notified=False)

        pending = await store.pending_notices()

        assert [t.id for t in pending] == [unwarned]

    async def test_mark_notified_removes_them_from_pending(self, store) -> None:
        a = await _create(store, status="interrupted", notified=False)
        b = await _create(store, status="interrupted", notified=False)
        c = await _create(store, status="interrupted", notified=False)

        await store.mark_notified([a, b, "bg-m7", "basura"])

        assert [t.id for t in await store.pending_notices()] == [c]
        assert (await store.get(a, "inaki")).notified is True  # type: ignore[union-attr]

    async def test_mark_notified_with_empty_list_is_noop(self, store) -> None:
        a = await _create(store, status="interrupted", notified=False)

        await store.mark_notified([])

        assert [t.id for t in await store.pending_notices()] == [a]


# ---------------------------------------------------------------------------
# REQ-BGP-2 — transcript incremental
# ---------------------------------------------------------------------------


def _call(call_id: str, name: str, args: str = "{}") -> Message:
    return Message(
        role=Role.ASSISTANT,
        content="voy a mirar",
        tool_calls=[{"id": call_id, "function": {"name": name, "arguments": args}}],
    )


class TestTranscript:
    async def test_each_message_stays_in_order_with_its_seq(self, store) -> None:
        task_id = await store.create(_task())
        rec = store.transcript(task_id)

        await rec.record(Message(role=Role.USER, content="investigá X"))
        await rec.record(_call("c1", "web_fetch"))
        await rec.record(Message(role=Role.TOOL, content="<html>", tool_call_id="c1"))
        await rec.record(Message(role=Role.ASSISTANT, content="listo"))

        steps, total = await store.messages(task_id, last_n=50)
        assert total == 4
        assert [p.seq for p in steps] == [1, 2, 3, 4]
        assert [p.role for p in steps] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]
        assert steps[1].tool_calls == [
            {"id": "c1", "function": {"name": "web_fetch", "arguments": "{}"}}
        ]
        assert steps[2].tool_call_id == "c1"
        assert steps[3].content == "listo"
        assert all(p.created_at.tzinfo is not None for p in steps)

    async def test_trace_starts_empty_and_is_own_list_of_recorder(self, store) -> None:
        a = store.transcript(await store.create(_task()))
        b = store.transcript(await store.create(_task()))

        a.trace.append(Message(role=Role.USER, content="x"))

        assert len(a.trace) == 1
        assert b.trace == []

    async def test_last_n_returns_the_last_in_order_and_the_total(self, store) -> None:
        task_id = await store.create(_task())
        rec = store.transcript(task_id)
        for i in range(1, 8):
            await rec.record(Message(role=Role.ASSISTANT, content=f"paso {i}"))

        steps, total = await store.messages(task_id, last_n=3)

        assert total == 7
        assert [p.content for p in steps] == ["paso 5", "paso 6", "paso 7"]
        assert [p.seq for p in steps] == [5, 6, 7]

    async def test_task_without_messages(self, store) -> None:
        task_id = await store.create(_task())

        steps, total = await store.messages(task_id, last_n=10)

        assert steps == []
        assert total == 0

    async def test_transcript_of_one_task_is_not_mixed_with_another(self, store) -> None:
        a = await store.create(_task())
        b = await store.create(_task())
        await store.transcript(a).record(Message(role=Role.USER, content="de A"))
        await store.transcript(b).record(Message(role=Role.USER, content="de B"))

        steps_a, total_a = await store.messages(a, last_n=10)

        assert total_a == 1
        assert steps_a[0].content == "de A"

    async def test_sigkill_keeps_steps_and_tool_call_without_response(self, tmp_path: Path) -> None:
        """REQ-BGP-2 S1/S2: reabrir SIN haber cerrado (kill -9) trae los 3 pasos en orden,
        y el tool_call ``c2`` figura sin su resultado."""
        path = tmp_path / "bg.db"
        dead = SQLiteBackgroundTaskStore(path)
        await dead.open()
        task_id = await dead.create(_task())
        rec = dead.transcript(task_id)
        try:
            await rec.record(Message(role=Role.USER, content="investigá X"))
            await rec.record(_call("c1", "web_fetch"))
            await rec.record(Message(role=Role.TOOL, content="ok", tool_call_id="c1"))
            await rec.record(_call("c2", "shell_exec", '{"cmd": "sleep 999"}'))

            # NO se cierra `muerto`: es el SIGKILL. Otro proceso reabre el mismo fichero.
            revived = SQLiteBackgroundTaskStore(path)
            await revived.open()
            try:
                steps, total = await revived.messages(task_id, last_n=50)
            finally:
                await revived.close()
        finally:
            await dead.close()

        assert total == 4
        assert [p.seq for p in steps] == [1, 2, 3, 4]
        paired = {p.tool_call_id for p in steps if p.role is Role.TOOL}
        requested = [
            tc["id"]
            for p in steps
            if p.role is Role.ASSISTANT and p.tool_calls
            for tc in p.tool_calls
        ]
        assert requested == ["c1", "c2"]
        assert paired == {"c1"}  # c2 quedó sin respuesta

    async def test_cancelling_child_mid_record_does_not_lose_last_message(
        self, tmp_path: Path
    ) -> None:
        """El ``wait_for`` del timeout cancela al hijo justo en el ``await`` de la escritura:
        el ``asyncio.shield`` hace que el último tool result llegue igual al disco."""
        path = tmp_path / "bg.db"
        s = SQLiteBackgroundTaskStore(path)
        await s.open()
        task_id = await s.create(_task())
        rec = s.transcript(task_id)

        writer = asyncio.create_task(
            rec.record(Message(role=Role.TOOL, content="resultado clave", tool_call_id="c1"))
        )
        await asyncio.sleep(0)  # el record ya despachó la escritura y espera su fin
        writer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await writer
        await s.close()  # espera las escrituras en vuelo

        reread = SQLiteBackgroundTaskStore(path)
        await reread.open()
        try:
            steps, total = await reread.messages(task_id, last_n=5)
        finally:
            await reread.close()
        assert total == 1
        assert steps[0].content == "resultado clave"

    async def test_recorder_of_non_durable_id_is_usage_error(self, store) -> None:
        with pytest.raises(ValueError):
            store.transcript("bg-m1")


# ---------------------------------------------------------------------------
# REQ-BGP-3 — cap por mensaje, cabeza 40% / cola 60%
# ---------------------------------------------------------------------------


class TestCapPerMessage:
    async def _save_tool(self, store, content: str):
        task_id = await store.create(_task())
        await store.transcript(task_id).record(
            Message(role=Role.TOOL, content=content, tool_call_id="c1")
        )
        steps, _ = await store.messages(task_id, last_n=1)
        return steps[0]

    async def test_cap_is_12450(self) -> None:
        assert MESSAGE_CAP_CHARS == 12450

    async def test_50000_chars_keep_4980_head_and_7470_tail_with_marker(self, store) -> None:
        head, middle, tail = "A" * 4980, "m" * (50_000 - 4980 - 7470), "Z" * 7470
        step = await self._save_tool(store, head + middle + tail)

        assert step.content.startswith(head)
        assert step.content.endswith(tail)
        assert "m" not in step.content.replace("omitted", "").replace("characters", "")
        assert "37550 characters omitted" in step.content
        assert step.original_chars == 50_000

    async def test_exactly_12450_saved_intact_without_marker(self, store) -> None:
        text = "x" * 12_450

        step = await self._save_tool(store, text)

        assert step.content == text
        assert step.original_chars is None

    async def test_one_extra_character_already_trims_and_says_how_many(self, store) -> None:
        text = "a" * 4980 + "-" + "b" * 7470

        step = await self._save_tool(store, text)

        assert step.content != text
        assert "1 characters omitted" in step.content
        assert step.content.startswith("a" * 4980)
        assert step.content.endswith("b" * 7470)
        assert step.original_chars == 12_451

    async def test_short_message_is_untouched(self, store) -> None:
        step = await self._save_tool(store, "ok")

        assert step.content == "ok"
        assert step.original_chars is None

    async def test_small_tool_calls_saved_as_is(self, store) -> None:
        task_id = await store.create(_task())
        msg = _call("c1", "write_file", '{"path": "a.txt"}')
        await store.transcript(task_id).record(msg)

        steps, _ = await store.messages(task_id, last_n=1)

        assert steps[0].tool_calls == msg.tool_calls

    async def test_huge_tool_calls_trim_arguments_and_json_stays_valid(
        self, store, tmp_path: Path
    ) -> None:
        huge = "q" * 30_000
        task_id = await store.create(_task())
        msg = _call("c1", "write_file", json.dumps({"content": huge}))
        await store.transcript(task_id).record(msg)

        steps, _ = await store.messages(task_id, last_n=1)

        tc = steps[0].tool_calls
        assert tc is not None
        assert tc[0]["id"] == "c1"
        assert tc[0]["function"]["name"] == "write_file"
        args = tc[0]["function"]["arguments"]
        assert isinstance(args, str)
        assert len(args) < 30_000
        assert "characters omitted" in args
        # el JSON de la columna completa sigue siendo válido (lo leyó pydantic arriba), y
        # el mensaje original NO se mutó: el trace en memoria conserva todo.
        assert msg.tool_calls is not None
        assert len(msg.tool_calls[0]["function"]["arguments"]) > 30_000
        with_ = sqlite3.connect(tmp_path / "background_tasks.db")
        try:
            raw = with_.execute("SELECT tool_calls FROM bg_task_messages").fetchone()[0]
        finally:
            with_.close()
        assert json.loads(raw)[0]["id"] == "c1"

    # -- fue_acotado: el predicado del snapshot ES el del escritor (REQ-RES-2) ---------

    @pytest.mark.parametrize("long_text", [12_449, 12_450, 12_451, 50_000])
    async def test_was_bounded_matches_what_writer_bounds_in_content(
        self, store, long_text: int
    ) -> None:
        msg = Message(role=Role.TOOL, content="x" * long_text, tool_call_id="c1")

        step = await self._save_tool(store, msg.content)

        assert was_bounded(msg) is (step.original_chars is not None)
        assert was_bounded(msg) is (long_text > MESSAGE_CAP_CHARS)

    async def test_was_bounded_sees_huge_tool_calls_with_short_content(self, store) -> None:
        """REQ-RES-2 S2: el content corto no delata un ``write_file`` gigante."""
        huge = _call("c1", "write_file", json.dumps({"content": "q" * 30_000}))
        small = _call("c2", "write_file", json.dumps({"content": "q"}))
        task_id = await store.create(_task())
        rec = store.transcript(task_id)
        await rec.record(huge)
        await rec.record(small)

        steps, _ = await store.messages(task_id, last_n=2)

        # el escritor acotó los arguments del primero (sin tocar original_chars) y no el segundo
        assert "characters omitted" in steps[0].tool_calls[0]["function"]["arguments"]  # type: ignore[index]
        assert "characters omitted" not in steps[1].tool_calls[0]["function"]["arguments"]  # type: ignore[index]
        assert was_bounded(huge) is True
        assert was_bounded(small) is False

    async def test_was_bounded_message_without_tool_calls_or_long_content_is_not(self) -> None:
        assert was_bounded(Message(role=Role.USER, content="hola")) is False


# ---------------------------------------------------------------------------
# REQ-RES-2 — snapshot completo antes de pausar
# ---------------------------------------------------------------------------


async def _persist(store: SQLiteBackgroundTaskStore, task_id: str, *messages: Message):
    """Persiste ``mensajes`` como el use case one-shot: ``trace`` en memoria + ``record``."""
    rec = store.transcript(task_id)
    for m in messages:
        rec.trace.append(m)
        await rec.record(m)
    return rec


class _FailingConnection:
    """Envuelve la conexión REAL del store: anota cada sentencia y falla en el UPDATE n-ésimo.

    SQLite sigue siendo el real; el proxy solo permite (a) probar que el snapshot no abre
    transacciones y (b) cortar a mitad de la escritura, que un disco sano no deja hacer.
    """

    def __init__(self, real, *, fails_on_update: int | None = None) -> None:
        self._real = real
        self._fails_on_update = fails_on_update
        self._updates = 0
        self.statements: list[str] = []

    def execute(self, sql, params=()):
        self.statements.append(sql)
        if sql.lstrip().upper().startswith("UPDATE BG_TASK_MESSAGES"):
            self._updates += 1
            if self._updates == self._fails_on_update:
                raise sqlite3.OperationalError("disk I/O error (simulado)")
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


class TestFullSnapshot:
    async def test_tool_result_of_50000_stays_complete_and_without_original_chars(
        self, store
    ) -> None:
        """REQ-RES-2 S1."""
        task_id = await store.create(_task())
        huge = "".join(chr(65 + i % 26) for i in range(50_000))
        trace = [
            Message(role=Role.USER, content="investigá X"),
            _call("c1", "web_fetch"),
            Message(role=Role.TOOL, content=huge, tool_call_id="c1"),
            Message(role=Role.ASSISTANT, content="necesito un dato"),
        ]
        await _persist(store, task_id, *trace)
        before, _ = await store.messages(task_id, last_n=10)
        assert before[2].original_chars == 50_000  # el escritor lo acotó

        await store.full_snapshot(task_id, trace, from_seq=0)

        after, total = await store.messages(task_id, last_n=10)
        assert total == 4
        assert after[2].content == huge
        assert after[2].original_chars is None
        assert after[0].content == "investigá X"  # lo chico quedó como estaba
        assert after[3].content == "necesito un dato"

    async def test_assistant_with_huge_write_file_and_short_content_keeps_full_tool_calls(
        self, store
    ) -> None:
        """REQ-RES-2 S2: el acotado de tool_calls no deja ``original_chars``."""
        task_id = await store.create(_task())
        args = json.dumps({"path": "a.txt", "content": "q" * 30_000})
        trace = [
            Message(role=Role.USER, content="escribí"),
            _call("c1", "write_file", args),
            Message(role=Role.TOOL, content="ok", tool_call_id="c1"),
        ]
        await _persist(store, task_id, *trace)
        before, _ = await store.messages(task_id, last_n=10)
        assert before[1].original_chars is None
        assert "characters omitted" in before[1].tool_calls[0]["function"]["arguments"]  # type: ignore[index]

        await store.full_snapshot(task_id, trace, from_seq=0)

        after, _ = await store.messages(task_id, last_n=10)
        assert after[1].tool_calls == trace[1].tool_calls
        assert after[1].tool_calls[0]["function"]["arguments"] == args  # type: ignore[index]

    async def test_rows_of_segment_1_are_not_touched(self, store) -> None:
        """REQ-RES-2 S3: solo se reescribe seq > desde_seq."""
        task_id = await store.create(_task())
        huge_1, huge_2 = "a" * 20_000, "b" * 20_000
        trace = [
            Message(role=Role.USER, content="x"),
            Message(role=Role.ASSISTANT, content=huge_1),  # seq 2: tramo 1
            Message(role=Role.USER, content="respuesta"),
            Message(role=Role.ASSISTANT, content=huge_2),  # seq 4: tramo 2
        ]
        await _persist(store, task_id, *trace)

        await store.full_snapshot(task_id, trace, from_seq=2)

        steps, _ = await store.messages(task_id, last_n=10)
        assert steps[1].original_chars == 20_000  # tramo 1: sigue acotado
        assert len(steps[1].content) < 20_000
        assert steps[3].content == huge_2  # tramo 2: completo
        assert steps[3].original_chars is None

    async def test_nothing_bounded_writes_nothing_and_is_idempotent(self, store) -> None:
        task_id = await store.create(_task())
        trace = [Message(role=Role.USER, content="x"), Message(role=Role.ASSISTANT, content="y")]
        await _persist(store, task_id, *trace)
        proxy = _FailingConnection(store._db)
        store._db = proxy  # type: ignore[assignment]

        await store.full_snapshot(task_id, trace, from_seq=0)
        await store.full_snapshot(task_id, trace, from_seq=0)

        assert not [q for q in proxy.statements if q.lstrip().upper().startswith("UPDATE")]
        steps, _ = await store.messages(task_id, last_n=10)
        assert [p.content for p in steps] == ["x", "y"]

    async def test_update_failing_midway_raises_without_transaction_and_leaves_done_work_complete(
        self, store
    ) -> None:
        """REQ-RES-2 S4: sin BEGIN/COMMIT/ROLLBACK (la conexión es compartida y autocommit);
        las filas ya reescritas quedan completas (inocuo)."""
        task_id = await store.create(_task())
        g1, g2, g3 = "1" * 20_000, "2" * 20_000, "3" * 20_000
        trace = [
            Message(role=Role.USER, content="x"),
            Message(role=Role.ASSISTANT, content=g1),
            Message(role=Role.USER, content=g2),
            Message(role=Role.ASSISTANT, content=g3),
        ]
        await _persist(store, task_id, *trace)
        proxy = _FailingConnection(store._db, fails_on_update=2)
        store._db = proxy  # type: ignore[assignment]

        with pytest.raises(sqlite3.OperationalError):
            await store.full_snapshot(task_id, trace, from_seq=0)

        statements = [q.lstrip().upper() for q in proxy.statements]
        assert not [q for q in statements if q.startswith(("BEGIN", "COMMIT", "ROLLBACK"))]
        steps, _ = await store.messages(task_id, last_n=10)
        assert steps[1].content == g1 and steps[1].original_chars is None  # ya reescrita
        assert steps[2].original_chars == 20_000  # falló acá: sigue acotada
        assert steps[3].original_chars == 20_000  # ni se intentó

    async def test_if_max_seq_does_not_match_trace_raises_before_writing(self, store) -> None:
        """REQ-RES-2 S5: el trace en memoria tiene un mensaje que el disco no vio."""
        task_id = await store.create(_task())
        huge = "z" * 20_000
        persisted = [
            Message(role=Role.USER, content="x"),
            Message(role=Role.ASSISTANT, content=huge),
        ]
        await _persist(store, task_id, *persisted)
        trace = [*persisted, Message(role=Role.ASSISTANT, content="nunca llegó al disco")]
        proxy = _FailingConnection(store._db)
        store._db = proxy  # type: ignore[assignment]

        with pytest.raises(ValueError, match="trace"):
            await store.full_snapshot(task_id, trace, from_seq=0)

        assert not [q for q in proxy.statements if q.lstrip().upper().startswith("UPDATE")]
        steps, _ = await store.messages(task_id, last_n=10)
        assert steps[1].original_chars == 20_000  # intacta

    async def test_non_durable_id_is_usage_error(self, store) -> None:
        with pytest.raises(ValueError):
            await store.full_snapshot("bg-m1", [], from_seq=0)


# ---------------------------------------------------------------------------
# REQ-RES-9 / REQ-BGP-9 — reapertura verificada del transcript
# ---------------------------------------------------------------------------


def _paused_trace() -> list[Message]:
    """Siete mensajes que terminan en un cierre ASSISTANT limpio: lo que deja una pausa."""
    return [
        Message(role=Role.USER, content="investigá X"),
        _call("c1", "web_fetch"),
        Message(role=Role.TOOL, content="<html>", tool_call_id="c1"),
        _call("c2", "shell_exec", '{"cmd": "ls"}'),
        Message(role=Role.TOOL, content="a.txt", tool_call_id="c2"),
        Message(role=Role.ASSISTANT, content="hmm, falta algo"),
        Message(role=Role.ASSISTANT, content='{"status": "needs_input"}'),
    ]


async def _remove_row(store: SQLiteBackgroundTaskStore, task_id: str, seq: int) -> None:
    await store._conn().execute(
        "DELETE FROM bg_task_messages WHERE task_id = ? AND seq = ?",
        (int(task_id.removeprefix("bg-")), seq),
    )


class TestReopening:
    async def test_brings_preloaded_trace_and_first_new_message_is_seq_n_plus_1(
        self, store
    ) -> None:
        """REQ-RES-5 S1: sin re-INSERT, y la numeración sigue donde quedó."""
        task_id = await store.create(_task())
        original = _paused_trace()
        await _persist(store, task_id, *original)

        rec = await store.reopen_transcript(task_id)

        assert len(rec.trace) == 7
        assert [(m.role, m.content, m.tool_calls, m.tool_call_id) for m in rec.trace] == [
            (m.role, m.content, m.tool_calls, m.tool_call_id) for m in original
        ]
        _, total = await store.messages(task_id, last_n=1)
        assert total == 7  # reabrir no escribió nada
        await rec.record(Message(role=Role.USER, content="la respuesta"))
        steps, total = await store.messages(task_id, last_n=2)
        assert total == 8
        assert [p.seq for p in steps] == [7, 8]
        assert steps[1].content == "la respuesta"
        assert rec.incomplete is False  # type: ignore[attr-defined]

    async def test_reopened_trace_is_own_to_each_reopening(self, store) -> None:
        task_id = await store.create(_task())
        await _persist(store, task_id, *_paused_trace())

        a = await store.reopen_transcript(task_id)
        b = await store.reopen_transcript(task_id)
        a.trace.append(Message(role=Role.USER, content="solo en A"))

        assert len(a.trace) == 8
        assert len(b.trace) == 7

    async def test_non_contiguous_seq_not_resumable(self, store) -> None:
        """REQ-RES-9 S1: falta la fila seq=5."""
        task_id = await store.create(_task())
        await _persist(store, task_id, *_paused_trace())
        await _remove_row(store, task_id, 5)

        with pytest.raises(NonResumableTranscript) as exc:
            await store.reopen_transcript(task_id)

        assert "contiguo" in exc.value.reason

    async def test_empty_transcript_not_resumable(self, store) -> None:
        task_id = await store.create(_task())

        with pytest.raises(NonResumableTranscript):
            await store.reopen_transcript(task_id)

    async def test_if_last_is_assistant_with_tool_calls_not_resumable(self, store) -> None:
        """REQ-RES-9 S3: no es una respuesta final, el hijo estaba a mitad de un paso."""
        task_id = await store.create(_task())
        await _persist(
            store,
            task_id,
            Message(role=Role.USER, content="x"),
            _call("c1", "web_fetch"),
        )

        await store.update(task_id, status="awaiting_input")

        with pytest.raises(NonResumableTranscript) as exc:
            await store.reopen_transcript(task_id)

        assert "assistant" in exc.value.reason

    async def test_if_last_is_not_assistant_not_resumable(self, store) -> None:
        task_id = await store.create(_task())
        await _persist(
            store,
            task_id,
            Message(role=Role.USER, content="x"),
            Message(role=Role.ASSISTANT, content="y"),
            Message(role=Role.TOOL, content="z", tool_call_id="c1"),
        )

        await store.update(task_id, status="awaiting_input")

        with pytest.raises(NonResumableTranscript):
            await store.reopen_transcript(task_id)

    async def test_tool_call_without_result_in_the_middle_not_resumable(self, store) -> None:
        """REQ-RES-9 S2: ``c1`` quedó en vuelo y después el hijo siguió igual."""
        task_id = await store.create(_task())
        await _persist(
            store,
            task_id,
            Message(role=Role.USER, content="x"),
            _call("c1", "shell_exec"),
            Message(role=Role.ASSISTANT, content="cierre"),
        )

        with pytest.raises(NonResumableTranscript) as exc:
            await store.reopen_transcript(task_id)

        assert "c1" in exc.value.reason or "shell_exec" in exc.value.reason

    async def test_if_first_message_is_not_user_not_resumable(self, store) -> None:
        """REQ-RES-9 S4."""
        task_id = await store.create(_task())
        await _persist(
            store,
            task_id,
            Message(role=Role.ASSISTANT, content="arranqué solo"),
            Message(role=Role.ASSISTANT, content="cierre"),
        )

        with pytest.raises(NonResumableTranscript) as exc:
            await store.reopen_transcript(task_id)

        assert "user" in exc.value.reason

    async def test_row_with_original_chars_not_resumable_until_snapshot_completes_it(
        self, store
    ) -> None:
        """REQ-RES-9 S5, y su par feliz: el snapshot (2.2) es lo que habilita reabrir."""
        task_id = await store.create(_task())
        trace = [
            Message(role=Role.USER, content="x"),
            _call("c1", "web_fetch"),
            Message(role=Role.TOOL, content="t" * 50_000, tool_call_id="c1"),
            Message(role=Role.ASSISTANT, content="cierre"),
        ]
        await _persist(store, task_id, *trace)

        with pytest.raises(NonResumableTranscript) as exc:
            await store.reopen_transcript(task_id)
        assert "acotad" in exc.value.reason

        await store.full_snapshot(task_id, trace, from_seq=0)
        rec = await store.reopen_transcript(task_id)

        assert rec.trace[2].content == "t" * 50_000

    async def test_unreadable_row_not_resumable_instead_of_crashing_with_other_exception(
        self, store
    ) -> None:
        task_id = await store.create(_task())
        await _persist(store, task_id, *_paused_trace())
        await store._conn().execute(
            "UPDATE bg_task_messages SET tool_calls = '{no es json' WHERE seq = 2"
        )

        with pytest.raises(NonResumableTranscript) as exc:
            await store.reopen_transcript(task_id)

        assert "ilegible" in exc.value.reason

    async def test_store_error_is_not_an_inconsistency(self, tmp_path: Path) -> None:
        """REQ-RES-9 S6: con el store caído lanza otra cosa, que la cola trata como reintentable."""
        s = SQLiteBackgroundTaskStore(tmp_path / "bg.db")
        await s.open()
        task_id = await s.create(_task())
        await s.close()

        with pytest.raises(Exception) as exc:
            await s.reopen_transcript(task_id)

        assert not isinstance(exc.value, NonResumableTranscript)

    async def test_non_durable_id_is_usage_error(self, store) -> None:
        with pytest.raises(ValueError):
            await store.reopen_transcript("bg-m1")

    async def test_previous_db_with_rows_opens_without_migrating_and_reopens(
        self, tmp_path: Path
    ) -> None:
        """REQ-BGP-9 S1: el esquema no cambió; una DB escrita antes sigue siendo legible."""
        path = tmp_path / "previa.db"
        old = SQLiteBackgroundTaskStore(path)
        await old.open()
        task_id = await old.create(_task())
        await _persist(old, task_id, *_paused_trace())
        await old.close()

        new_value = SQLiteBackgroundTaskStore(path)
        await new_value.open()
        try:
            rec = await new_value.reopen_transcript(task_id)
        finally:
            await new_value.close()

        assert len(rec.trace) == 7
        with_ = sqlite3.connect(path)
        try:
            columns = [f[1] for f in with_.execute("PRAGMA table_info(bg_task_messages)")]
        finally:
            with_.close()
        assert columns == [
            "task_id",
            "seq",
            "role",
            "content",
            "tool_calls",
            "tool_call_id",
            "original_chars",
            "created_at",
        ]


# ---------------------------------------------------------------------------
# REQ-BGP-7 — retención en TASKS (dos cotas simultáneas)
# ---------------------------------------------------------------------------


class TestRetention:
    async def test_constants_are_14_days_and_20_tasks(self) -> None:
        assert RETENTION_DAYS == 14
        assert RETENTION_LAST == 20

    async def test_25_finished_leave_20_most_recent_with_all_their_messages(self, store) -> None:
        """REQ-BGP-7 S1: se cuentan TASKS, no filas — da igual cuántos mensajes tengan."""
        ids = []
        for i in range(25):
            task_id = await _create(store, ago=timedelta(hours=25 - i))  # i=24 → la más reciente
            # La más vieja con MUCHOS mensajes, las demás con uno: no cambia el conteo.
            rec = store.transcript(task_id)
            for _ in range(30 if i == 24 else 1):
                await rec.record(Message(role=Role.USER, content="x"))
            ids.append(task_id)

        deleted = (await store.prune(_NOW)).deleted

        assert deleted == 5
        assert await _ids_of(store, "delivered") == set(ids[5:])
        _, total = await store.messages(ids[24], last_n=1)
        assert total == 30  # la más reciente conserva TODOS sus mensajes

    async def test_finished_one_from_15_days_ago_is_pruned_even_if_the_only_one(
        self, store
    ) -> None:
        """REQ-BGP-7 S2."""
        old = await _create(store, ago=timedelta(days=15))

        assert (await store.prune(_NOW)).deleted == 1
        assert await store.get(old, "inaki") is None

    async def test_one_of_13_days_is_kept(self, store) -> None:
        recent = await _create(store, ago=timedelta(days=13, hours=23))

        assert (await store.prune(_NOW)).deleted == 0
        assert await store.get(recent, "inaki") is not None

    async def test_both_bounds_apply_at_once(self, store) -> None:
        """22 recientes + 3 viejas: las viejas caen por edad Y las recientes se recortan a 20."""
        old_ones = [await _create(store, ago=timedelta(days=20 + i)) for i in range(3)]
        recents = [await _create(store, ago=timedelta(hours=1 + i)) for i in range(22)]

        deleted = (await store.prune(_NOW)).deleted

        # 3 por edad + las 2 más viejas de las 22 por rango.
        assert deleted == 5
        assert await _ids_of(store, "delivered") == set(recents[:20])
        assert not (set(old_ones) & await _ids_of(store, "delivered"))

    async def test_delivery_failed_of_30_days_is_not_pruned(self, store) -> None:
        """REQ-BGP-7 S3: es la única copia de un resultado que el padre nunca recibió."""
        id_ = await _create(store, status="delivery_failed", ago=timedelta(days=30))

        assert (await store.prune(_NOW)).deleted == 0
        assert (await store.get(id_, "inaki")) is not None

    @pytest.mark.parametrize("status", ["queued", "running", "delivering", "delivery_failed"])
    async def test_live_ones_are_never_pruned_even_when_very_old(self, store, status: str) -> None:
        id_ = await _create(store, status=status, ago=timedelta(days=60))

        assert (await store.prune(_NOW)).deleted == 0
        assert (await store.get(id_, "inaki")) is not None

    async def test_live_ones_do_not_count_toward_the_20_finished(self, store) -> None:
        alive = [await _create(store, status="running") for _ in range(5)]
        finished = [await _create(store, ago=timedelta(hours=1 + i)) for i in range(20)]

        assert (await store.prune(_NOW)).deleted == 0
        assert await _ids_of(store, "running") == set(alive)
        assert await _ids_of(store, "delivered") == set(finished)

    async def test_interrupted_unwarned_only_falls_by_age(self, store) -> None:
        old = await _create(store, status="interrupted", notified=False, ago=timedelta(days=30))
        recent = await _create(store, status="interrupted", notified=False, ago=timedelta(days=1))

        assert (await store.prune(_NOW)).deleted == 1
        assert await store.get(old, "inaki") is None
        assert await store.get(recent, "inaki") is not None

    async def test_many_recent_unwarned_interrupted_are_not_pruned_by_rank(self, store) -> None:
        ids = [
            await _create(store, status="interrupted", notified=False, ago=timedelta(hours=1 + i))
            for i in range(25)
        ]

        assert (await store.prune(_NOW)).deleted == 0
        assert await _ids_of(store, "interrupted") == set(ids)

    async def test_interrupted_already_warned_counts_as_finished(self, store) -> None:
        ids = [
            await _create(store, status="interrupted", notified=True, ago=timedelta(hours=1 + i))
            for i in range(22)
        ]

        assert (await store.prune(_NOW)).deleted == 2
        assert await _ids_of(store, "interrupted") == set(ids[:20])

    async def test_count_is_independent_per_caller(self, store) -> None:
        from_a = [
            await _create(store, caller="inaki", ago=timedelta(hours=1 + i)) for i in range(25)
        ]
        from_b = [
            await _create(store, caller="anacleto", ago=timedelta(hours=1 + i)) for i in range(3)
        ]

        assert (await store.prune(_NOW)).deleted == 5

        assert await _ids_of(store, "delivered") == set(from_a[:20]) | set(from_b)

    async def test_prune_deletes_messages_in_cascade(self, store, tmp_path: Path) -> None:
        old = await _create(store, ago=timedelta(days=20))
        old_rec = store.transcript(old)
        for _ in range(3):
            await old_rec.record(Message(role=Role.USER, content="x"))
        kept = await _create(store, ago=timedelta(hours=1))
        await store.transcript(kept).record(Message(role=Role.USER, content="y"))

        await store.prune(_NOW)

        with_ = sqlite3.connect(tmp_path / "background_tasks.db")
        try:
            rows = with_.execute("SELECT task_id FROM bg_task_messages").fetchall()
        finally:
            with_.close()
        assert rows == [(int(kept.removeprefix("bg-")),)]

    # -- awaiting_input: se poda SOLO por edad y no compite en el ranking ----------------

    async def test_awaiting_input_does_not_take_a_slot_in_the_20_finished(self, store) -> None:
        """REQ-BGP-7 (base): con 20 terminadas más recientes, una pausa más vieja no
        desplaza a nadie ni es desplazada."""
        pause = await _create(store, status="awaiting_input", ago=timedelta(days=1))
        finished = [await _create(store, ago=timedelta(hours=1 + i)) for i in range(20)]

        assert (await store.prune(_NOW)).deleted == 0
        assert await _ids_of(store, "awaiting_input") == {pause}
        assert await _ids_of(store, "delivered") == set(finished)

    async def test_pause_of_1_day_with_25_later_finished_is_not_pruned(self, store) -> None:
        """REQ-BGP-7 S5: en el ranking sería la 26.ª y caería; por edad, no."""
        pause = await _create(store, status="awaiting_input", ago=timedelta(days=1))
        finished = [await _create(store, ago=timedelta(hours=1 + i)) for i in range(25)]

        deleted = (await store.prune(_NOW)).deleted

        assert deleted == 5  # el ranking sigue recortando las terminadas a 20
        assert await _ids_of(store, "awaiting_input") == {pause}
        assert await _ids_of(store, "delivered") == set(finished[:20])

    async def test_pause_of_15_days_pruned_with_its_messages_and_workdir(
        self, store, tmp_path: Path
    ) -> None:
        """REQ-BGP-7 S6."""
        old = await _create_with_workdir(
            store, "/ws/dwss/pausa000", status="awaiting_input", ago=timedelta(days=15)
        )
        await _persist(store, old, Message(role=Role.USER, content="x"))
        await _persist(store, old, Message(role=Role.ASSISTANT, content="y"))
        recent = await _create_with_workdir(
            store, "/ws/dwss/pausa111", status="awaiting_input", ago=timedelta(days=1)
        )

        result = await store.prune(_NOW)

        assert result.deleted == 1
        assert result.workdirs == [(old, "/ws/dwss/pausa000")]
        assert await store.get(old, "inaki") is None
        assert await store.get(recent, "inaki") is not None
        with_ = sqlite3.connect(tmp_path / "background_tasks.db")
        try:
            rows = with_.execute("SELECT task_id FROM bg_task_messages").fetchall()
        finally:
            with_.close()
        assert rows == []  # cascade

    async def test_pause_of_13_days_is_kept(self, store) -> None:
        pause = await _create(store, status="awaiting_input", ago=timedelta(days=13, hours=23))

        assert (await store.prune(_NOW)).deleted == 0
        assert await store.get(pause, "inaki") is not None

    async def test_resumed_pause_does_not_enter_age_clause(self, store) -> None:
        """REQ-BGP-7 S7: al reanudar, ``finished_at`` vuelve a NULL y el estado a ``queued``."""
        task = _task()
        task.started_at = _NOW - timedelta(days=20)  # creada hace 20 días, pausada hace 1
        task_id = await store.create(task)
        await store.update(task_id, status="awaiting_input", finished_at=_NOW - timedelta(days=1))
        await store.update(task_id, status="queued", finished_at=None)

        assert (await store.prune(_NOW)).deleted == 0
        assert await store.get(task_id, "inaki") is not None

    async def test_pause_without_finished_at_falls_back_to_creation_date(self, store) -> None:
        """Defensa: el ``COALESCE`` de la cláusula de edad cubre una fila sin ``finished_at``."""
        task = _task()
        task.started_at = _NOW - timedelta(days=20)
        task_id = await store.create(task)
        await store.update(task_id, status="awaiting_input")

        assert (await store.prune(_NOW)).deleted == 1
        assert await store.get(task_id, "inaki") is None

    async def test_pause_clause_does_not_drag_delivery_failed_or_unwarned_interrupted(
        self, store
    ) -> None:
        """REQ-BGP-7 S3 junto a la pausa vieja: solo ella cae."""
        failed = await _create(store, status="delivery_failed", ago=timedelta(days=30))
        interrupted = await _create(
            store, status="interrupted", notified=False, ago=timedelta(days=1)
        )
        old_pause = await _create(store, status="awaiting_input", ago=timedelta(days=15))

        assert (await store.prune(_NOW)).deleted == 1
        assert await store.get(old_pause, "inaki") is None
        assert await store.get(failed, "inaki") is not None
        assert await store.get(interrupted, "inaki") is not None


# ---------------------------------------------------------------------------
# REQ-BGP-8 — el recorder nunca lanza, y avisa en ERROR la capacidad perdida
# ---------------------------------------------------------------------------


class TestRecorderDegradation:
    async def test_record_on_closed_store_does_not_raise_and_logs_error_once(
        self, tmp_path: Path, caplog
    ) -> None:
        s = SQLiteBackgroundTaskStore(tmp_path / "bg.db")
        await s.open()
        task_id = await s.create(_task())
        rec = s.transcript(task_id)
        await s.close()  # el disco "se cae" a mitad de la delegación

        with caplog.at_level(logging.WARNING, logger="inaki.agents.delegation.sqlite_task_store"):
            await rec.record(Message(role=Role.USER, content="a"))
            await rec.record(Message(role=Role.ASSISTANT, content="b"))
            await rec.record(Message(role=Role.ASSISTANT, content="c"))

        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        assert "transcript/durable state unavailable" in errors[0].getMessage()
        assert task_id in errors[0].getMessage()
        assert rec.incomplete is True  # type: ignore[attr-defined]

    async def test_healthy_recorder_is_not_incomplete(self, store) -> None:
        rec = store.transcript(await store.create(_task()))

        await rec.record(Message(role=Role.USER, content="a"))

        assert rec.incomplete is False  # type: ignore[attr-defined]

    async def test_broken_recorder_does_not_affect_other_tasks(self, tmp_path: Path) -> None:
        s = SQLiteBackgroundTaskStore(tmp_path / "bg.db")
        await s.open()
        try:
            healthy = s.transcript(await s.create(_task()))
            await healthy.record(Message(role=Role.USER, content="a"))
            _, total = await s.messages("bg-1000", last_n=10)
            assert total == 1
        finally:
            await s.close()

    async def test_open_in_impossible_directory_raises(self, tmp_path: Path) -> None:
        """El store no traga el fallo de apertura: la cola decide cómo degradar."""
        file_path = tmp_path / "es_un_archivo"
        file_path.write_text("no soy un directorio")
        s = SQLiteBackgroundTaskStore(file_path / "bg.db")

        with pytest.raises(Exception):
            await s.open()

    async def test_operating_without_open_fails_explicitly(self, tmp_path: Path) -> None:
        s = SQLiteBackgroundTaskStore(tmp_path / "bg.db")

        with pytest.raises(RuntimeError, match="open"):
            await s.create(_task())

    async def test_close_is_idempotent(self, tmp_path: Path) -> None:
        s = SQLiteBackgroundTaskStore(tmp_path / "bg.db")
        await s.open()

        await s.close()
        await s.close()


# ---------------------------------------------------------------------------
# REQ-BGW-3 / REQ-BGW-6 / REQ-BGW-14 — workdir e input_files en la fila
# ---------------------------------------------------------------------------


async def _create_with_workdir(
    store: SQLiteBackgroundTaskStore,
    path: str | None,
    *,
    caller: str = "inaki",
    status: str = "delivered",
    ago: timedelta = timedelta(hours=1),
    input_files: list[str] | None = None,
) -> str:
    task = _task(caller=caller)
    task.workdir = path
    task.input_files = input_files or []
    task_id = await store.create(task)
    await store.update(task_id, status=status, finished_at=_NOW - ago)
    return task_id


class TestWorkdirInRow:
    async def test_absolute_path_does_roundtrip(self, store) -> None:
        """REQ-BGW-3 S1."""
        task = _task()
        task.workdir = "/home/pi/ws/dwss/x7k2p9qa"
        task_id = await store.create(task)

        read_back = await store.get(task_id, "inaki")

        assert read_back is not None
        assert read_back.workdir == "/home/pi/ws/dwss/x7k2p9qa"

    async def test_without_workdir_or_inputs_row_returns_them_empty(self, store) -> None:
        task_id = await store.create(_task())

        read_back = await store.get(task_id, "inaki")

        assert read_back is not None
        assert read_back.workdir is None
        assert read_back.input_files == []

    async def test_inputs_do_roundtrip_in_order(self, store) -> None:
        """REQ-BGW-14 S2: la fila conserva ``["a.md","b.csv"]``."""
        task = _task()
        task.workdir = "/ws/dwss/abcd1234"
        task.input_files = ["a.md", "b.csv"]
        task_id = await store.create(task)

        read_back = await store.get(task_id, "inaki")

        assert read_back is not None
        assert read_back.input_files == ["a.md", "b.csv"]

    async def test_inputs_with_non_ascii_characters_survive(self, store) -> None:
        task = _task()
        task.input_files = ["informe-año.md"]
        task_id = await store.create(task)

        read_back = await store.get(task_id, "inaki")

        assert read_back is not None
        assert read_back.input_files == ["informe-año.md"]

    async def test_workdir_and_inputs_survive_reopening_db(self, tmp_path: Path) -> None:
        path = tmp_path / "bg.db"
        s1 = SQLiteBackgroundTaskStore(path)
        await s1.open()
        task = _task()
        task.workdir = "/ws/dwss/abcd1234"
        task.input_files = ["a.md"]
        task_id = await s1.create(task)
        await s1.close()

        s2 = SQLiteBackgroundTaskStore(path)
        await s2.open()
        try:
            read_back = await s2.get(task_id, "inaki")
        finally:
            await s2.close()

        assert read_back is not None
        assert (read_back.workdir, read_back.input_files) == ("/ws/dwss/abcd1234", ["a.md"])

    async def test_list_by_status_also_returns_workdir(self, store) -> None:
        await _create_with_workdir(store, "/ws/dwss/abcd1234", status="delivery_failed")

        (only_one,) = await store.list_by_status(["delivery_failed"])

        assert only_one.workdir == "/ws/dwss/abcd1234"

    @pytest.mark.parametrize("field", ["workdir", "input_files"])
    async def test_workdir_and_inputs_are_immutable_update_fails_loudly(
        self, store, field: str
    ) -> None:
        task_id = await store.create(_task())

        with pytest.raises(ValueError, match=field):
            await store.update(task_id, **{field: "x"})

    async def test_referenced_workdirs_returns_paths_of_every_row_with_workdir(self, store) -> None:
        await _create_with_workdir(store, "/ws1/dwss/aaaaaaaa", status="running")
        await _create_with_workdir(store, "/ws2/dwss/bbbbbbbb", status="delivered")
        await _create_with_workdir(store, None)

        assert await store.referenced_workdirs() == {
            "/ws1/dwss/aaaaaaaa",
            "/ws2/dwss/bbbbbbbb",
        }

    async def test_referenced_workdirs_empty_without_rows(self, store) -> None:
        assert await store.referenced_workdirs() == set()


class TestIncompleteTranscriptInRow:
    """El flag de transcript cortado se persiste: tiene que sobrevivir a un reinicio."""

    async def test_new_task_is_born_complete(self, store) -> None:
        task_id = await store.create(_task())

        assert (await store.get(task_id, "inaki")).transcript_incomplete is False  # type: ignore[union-attr]

    async def test_update_marks_it_and_mark_survives_reopening(self, tmp_path: Path) -> None:
        path = tmp_path / "bg.db"
        s1 = SQLiteBackgroundTaskStore(path)
        await s1.open()
        try:
            task_id = await s1.create(_task())
            await s1.update(task_id, transcript_incomplete=True)
        finally:
            await s1.close()

        s2 = SQLiteBackgroundTaskStore(path)
        await s2.open()
        try:
            read_back = await s2.get(task_id, "inaki")
            other = await s2.create(_task())
            healthy = await s2.get(other, "inaki")
        finally:
            await s2.close()

        assert read_back is not None and read_back.transcript_incomplete is True
        assert healthy is not None and healthy.transcript_incomplete is False

    async def test_list_by_status_also_returns_it(self, store) -> None:
        task_id = await store.create(_task())
        await store.update(task_id, status="delivery_failed", transcript_incomplete=True)

        (only_one,) = await store.list_by_status(["delivery_failed"])

        assert only_one.transcript_incomplete is True


class TestPruneReturnsWorkdirs:
    async def test_returns_prune_result_with_id_and_path_of_what_was_deleted(self, store) -> None:
        """REQ-BGW-6 (contrato): la ruta sale en el MISMO statement que borra la fila."""
        old = await _create_with_workdir(store, "/ws/dwss/viejaaaa", ago=timedelta(days=20))

        result = await store.prune(_NOW)

        assert isinstance(result, PruneResult)
        assert result.deleted == 1
        assert result.workdirs == [(old, "/ws/dwss/viejaaaa")]

    async def test_only_returns_paths_of_deleted_rows(self, store) -> None:
        old = await _create_with_workdir(store, "/ws/dwss/viejaaaa", ago=timedelta(days=20))
        await _create_with_workdir(store, "/ws/dwss/reciente", ago=timedelta(hours=1))
        await _create_with_workdir(
            store, "/ws/dwss/viva0000", status="delivery_failed", ago=timedelta(days=60)
        )

        result = await store.prune(_NOW)

        assert result.deleted == 1
        assert result.workdirs == [(old, "/ws/dwss/viejaaaa")]
        assert "/ws/dwss/viva0000" in await store.referenced_workdirs()

    async def test_rows_without_workdir_count_but_contribute_no_path(self, store) -> None:
        await _create_with_workdir(store, None, ago=timedelta(days=20))
        with_ = await _create_with_workdir(store, "/ws/dwss/conconcon", ago=timedelta(days=21))

        result = await store.prune(_NOW)

        assert result.deleted == 2
        assert result.workdirs == [(with_, "/ws/dwss/conconcon")]

    async def test_prune_by_rank_also_returns_the_paths(self, store) -> None:
        """REQ-BGP-7 S1 + workdirs: las 5 fuera de las últimas 20 traen su ruta."""
        ids = [
            await _create_with_workdir(store, f"/ws/dwss/t{i:07d}", ago=timedelta(hours=1 + i))
            for i in range(25)
        ]

        result = await store.prune(_NOW)

        assert result.deleted == 5
        assert {i for i, _ in result.workdirs} == set(ids[20:])
        assert {r for _, r in result.workdirs} == {f"/ws/dwss/t{i:07d}" for i in range(20, 25)}

    async def test_nothing_to_prune_returns_zero_and_empty_list(self, store) -> None:
        await _create_with_workdir(store, "/ws/dwss/abcd1234")

        result = await store.prune(_NOW)

        assert result == PruneResult(deleted=0, workdirs=[])

    async def test_row_is_gone_when_path_is_returned(self, store) -> None:
        """Orden W6: la fila se borra PRIMERO; quien recibe la ruta borra el dir DESPUÉS."""
        old = await _create_with_workdir(store, "/ws/dwss/viejaaaa", ago=timedelta(days=20))

        await store.prune(_NOW)

        assert await store.get(old, "inaki") is None
        assert await store.referenced_workdirs() == set()
