"""End-to-end integration tests for SchedulerService + SQLiteSchedulerRepo."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from freezegun import freeze_time

from inaki.scheduler.adapters.sqlite_repo import SQLiteSchedulerRepo
from inaki.scheduler.domain.task import (
    AgentSendPayload,
    ConsolidateMemoryPayload,
    ScheduledTask,
    TaskKind,
    TaskStatus,
    TriggerType,
)
from inaki.kernel.domain.channel_router import parse_target
from inaki.scheduler.service import SchedulerService


def _make_dispatch(llm_output: str = "agent-result") -> MagicMock:
    dispatch = MagicMock()
    dispatch.channel_sender = AsyncMock()
    # Default channel: its history scope is the target's own chat_id (like telegram).
    dispatch.channel_sender.history_scope = AsyncMock(
        side_effect=lambda target, agent_id=None: parse_target(target)
    )
    dispatch.llm_dispatcher = AsyncMock(return_value=llm_output)
    dispatch.consolidator = AsyncMock()
    dispatch.consolidator.consolidate_all = AsyncMock(return_value="ok")
    return dispatch


@pytest.fixture()
async def repo(tmp_path: Path) -> SQLiteSchedulerRepo:
    r = SQLiteSchedulerRepo(str(tmp_path / "sched.db"))
    await r.ensure_schema()
    return r


@pytest.fixture()
def dispatch() -> MagicMock:
    return _make_dispatch()


@pytest.fixture()
def service(repo: SQLiteSchedulerRepo, dispatch: MagicMock) -> SchedulerService:
    # max_retries=0: sin reintentos para velocidad en tests
    return SchedulerService(repo=repo, dispatch=dispatch, max_retries=0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _oneshot_past() -> ScheduledTask:
    return ScheduledTask(
        id=0,
        name="oneshot",
        task_kind=TaskKind.ONESHOT,
        trigger_type=TriggerType.CONSOLIDATE_MEMORY,
        trigger_payload=ConsolidateMemoryPayload(),
        schedule="2025-06-01T10:00:00+00:00",
        next_run=datetime(2025, 6, 1, 10, 0, 0, tzinfo=timezone.utc),
    )


def _recurrent_past(executions_remaining: int | None = None) -> ScheduledTask:
    return ScheduledTask(
        id=0,
        name="recurrent",
        task_kind=TaskKind.RECURRENT,
        trigger_type=TriggerType.CONSOLIDATE_MEMORY,
        trigger_payload=ConsolidateMemoryPayload(),
        schedule="0 * * * *",  # every hour
        next_run=datetime(2025, 6, 1, 10, 0, 0, tzinfo=timezone.utc),
        executions_remaining=executions_remaining,
    )


# ---------------------------------------------------------------------------
# Oneshot completes after one execution
# ---------------------------------------------------------------------------


@freeze_time("2025-06-01 12:00:00")
async def test_oneshot_completes_after_execution(
    service: SchedulerService,
    repo: SQLiteSchedulerRepo,
    dispatch: MagicMock,
) -> None:
    task = await repo.save_task(_oneshot_past())
    # Patch dispatch trigger to succeed immediately
    service._dispatch_trigger = AsyncMock(return_value=(None, None))  # type: ignore[method-assign]

    await service._run_once()

    saved = await repo.get_task(task.id)
    assert saved is not None
    assert saved.status == TaskStatus.COMPLETED


# ---------------------------------------------------------------------------
# Recurrent recomputes next_run after execution
# ---------------------------------------------------------------------------


@freeze_time("2025-06-01 12:00:00")
async def test_recurrent_recomputes_next_run(
    service: SchedulerService,
    repo: SQLiteSchedulerRepo,
) -> None:
    task = await repo.save_task(_recurrent_past())
    service._dispatch_trigger = AsyncMock(return_value=("output", None))  # type: ignore[method-assign]

    await service._run_once()

    saved = await repo.get_task(task.id)
    assert saved is not None
    # next_run should now be in the future (13:00 UTC, next hour)
    assert saved.next_run is not None
    assert saved.next_run > datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Countdown hits 0 → COMPLETED
# ---------------------------------------------------------------------------


@freeze_time("2025-06-01 12:00:00")
async def test_recurrent_countdown_hits_zero_then_completed(
    service: SchedulerService,
    repo: SQLiteSchedulerRepo,
) -> None:
    task = await repo.save_task(_recurrent_past(executions_remaining=1))
    service._dispatch_trigger = AsyncMock(return_value=(None, None))  # type: ignore[method-assign]

    await service._run_once()

    saved = await repo.get_task(task.id)
    assert saved is not None
    assert saved.status == TaskStatus.COMPLETED


# ---------------------------------------------------------------------------
# Missed oneshot on restart → MISSED
# ---------------------------------------------------------------------------


@freeze_time("2025-06-01 12:00:00")
async def test_missed_oneshot_on_restart_marked_missed(
    service: SchedulerService,
    repo: SQLiteSchedulerRepo,
) -> None:
    task = await repo.save_task(_oneshot_past())

    await service._recover_on_startup()

    saved = await repo.get_task(task.id)
    assert saved is not None
    assert saved.status == TaskStatus.MISSED


# ---------------------------------------------------------------------------
# AgentSend with no output_channel → output stored in task_logs
# ---------------------------------------------------------------------------


@freeze_time("2025-06-01 12:00:00")
async def test_agent_send_no_output_channel_stores_output(
    service: SchedulerService,
    repo: SQLiteSchedulerRepo,
    dispatch: MagicMock,
) -> None:
    dispatch.llm_dispatcher.dispatch = AsyncMock(return_value="agent output")
    task = ScheduledTask(
        id=0,
        name="agent-task",
        task_kind=TaskKind.ONESHOT,
        trigger_type=TriggerType.AGENT_SEND,
        trigger_payload=AgentSendPayload(
            agent_id="general",
            task="do something",
            output_channel=None,
        ),
        schedule="2025-06-01T10:00:00+00:00",
        next_run=datetime(2025, 6, 1, 10, 0, 0, tzinfo=timezone.utc),
    )
    saved_task = await repo.save_task(task)

    await service._run_once()

    # Check that a task_log was written with the output
    import aiosqlite

    async with aiosqlite.connect(repo._db_path) as conn:
        conn.row_factory = aiosqlite.Row
        rows = list(
            await conn.execute_fetchall(
                "SELECT * FROM task_logs WHERE task_id = ?", (saved_task.id,)
            )
        )
    assert len(rows) >= 1
    success_logs = [r for r in rows if r["status"] == "success"]
    assert len(success_logs) == 1
    assert success_logs[0]["output"] == "agent output"


# ---------------------------------------------------------------------------
# AgentSend with output_channel → llm_dispatcher receives channel/chat_id
# parseados del target. Así execute() persiste el intercambio en el bucket
# del canal destino y el agente conserva contexto cuando el usuario itera.
# ---------------------------------------------------------------------------


@freeze_time("2025-06-01 12:00:00")
async def test_agent_send_with_output_channel_propagates_bucket(
    service: SchedulerService,
    repo: SQLiteSchedulerRepo,
    dispatch: MagicMock,
) -> None:
    dispatch.llm_dispatcher.dispatch = AsyncMock(return_value="síntesis del día")
    dispatch.channel_sender.send_message = AsyncMock(
        return_value=MagicMock(original_target="telegram:12345", resolved_target="telegram:12345")
    )
    dispatch.channel_sender.build_intermediate_sink = MagicMock(return_value=None)

    task = ScheduledTask(
        id=0,
        name="daily-synth",
        task_kind=TaskKind.ONESHOT,
        trigger_type=TriggerType.AGENT_SEND,
        trigger_payload=AgentSendPayload(
            agent_id="general",
            task="generá la síntesis diaria",
            output_channel="telegram:12345",
        ),
        schedule="2025-06-01T10:00:00+00:00",
        next_run=datetime(2025, 6, 1, 10, 0, 0, tzinfo=timezone.utc),
    )
    await repo.save_task(task)

    await service._run_once()

    dispatch.llm_dispatcher.dispatch.assert_awaited_once()
    kwargs = dispatch.llm_dispatcher.dispatch.call_args.kwargs
    assert kwargs["channel"] == "telegram"
    assert kwargs["chat_id"] == "12345"


# ---------------------------------------------------------------------------
# AgentSend + __SKIP__ → el turno autónomo optó por silencio: NO se envía nada
# al canal y se reporta skipped en el metadata (queda en task_logs).
# ---------------------------------------------------------------------------


@freeze_time("2025-06-01 12:00:00")
async def test_agent_send_skip_marker_suppresses_send(
    service: SchedulerService,
    repo: SQLiteSchedulerRepo,
    dispatch: MagicMock,
) -> None:
    # El LLM emite el marcador (con pre-amble, para validar detección tolerante).
    dispatch.llm_dispatcher.dispatch = AsyncMock(return_value="Sin novedades relevantes. __SKIP__")
    dispatch.channel_sender.send_message = AsyncMock()
    dispatch.channel_sender.build_intermediate_sink = MagicMock(return_value=None)

    task = ScheduledTask(
        id=0,
        name="silent-check",
        task_kind=TaskKind.ONESHOT,
        trigger_type=TriggerType.AGENT_SEND,
        trigger_payload=AgentSendPayload(
            agent_id="general",
            task="comprobá X y no me digas nada si no hay nada importante",
            output_channel="telegram:12345",
        ),
        schedule="2025-06-01T10:00:00+00:00",
        next_run=datetime(2025, 6, 1, 10, 0, 0, tzinfo=timezone.utc),
    )
    saved_task = await repo.save_task(task)

    await service._run_once()

    # El dispatch recibió el skip_marker → execute() descarta persistencia.
    kwargs = dispatch.llm_dispatcher.dispatch.call_args.kwargs
    assert kwargs["skip_marker"] == "__SKIP__"
    # NO se envió nada al canal.
    dispatch.channel_sender.send_message.assert_not_awaited()

    # El metadata del log reporta el skip.
    import aiosqlite

    async with aiosqlite.connect(repo._db_path) as conn:
        conn.row_factory = aiosqlite.Row
        rows = list(
            await conn.execute_fetchall(
                "SELECT * FROM task_logs WHERE task_id = ?", (saved_task.id,)
            )
        )
    success_logs = [r for r in rows if r["status"] == "success"]
    assert len(success_logs) == 1
    assert '"skipped": true' in (success_logs[0]["metadata"] or "").lower()
