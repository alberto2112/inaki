"""Hook ``on_startup`` de la cola de background: avisa lo que el reinicio cortó.

Se COMPONE con el de ``config set`` (``post_startup_warnings``) y nunca lo reemplaza. El
runner lo espera ANTES de levantar las tareas de los canales, así que lo único que puede
hacer es programar el aviso y volver: el aviso real dispara un turno del LLM padre y
esperarlo dejaría al bot sordo.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.agents.delegation.background_queue import BackgroundDelegationQueueAdapter
from inaki.agents.delegation.sqlite_task_store import SQLiteBackgroundTaskStore
from inaki.app import bootstrap as bootstrap_mod
from inaki.app.bootstrap import background_warnings, compose_on_startup
from inaki.kernel.domain.background_task import BackgroundTask


async def test_hook_only_schedules_queue_notice() -> None:
    runtime = MagicMock()

    await background_warnings()(runtime)

    runtime.background_queue.schedule_post_startup_warnings.assert_called_once_with()


async def test_with_queue_real_hook_returns_immediately_even_if_parent_late(
    tmp_path: Path,
) -> None:
    """El dispatch del aviso (un turno del LLM) puede tardar minutos: el hook NO lo espera."""
    store = SQLiteBackgroundTaskStore(tmp_path / "bg.db")
    await store.open()
    task_id = await store.create(
        BackgroundTask(
            id="",
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="investigá X",
            system_prompt=None,
            channel="telegram",
            chat_id="42",
            max_iterations=5,
            timeout_seconds=30,
            started_at=datetime.now(timezone.utc),
            status="queued",
        )
    )
    await store.update(task_id, status="running", run_started_at=datetime.now(timezone.utc))
    dispatcher = MagicMock()
    hung_turn = asyncio.Event()

    async def slow_dispatch(**_kw):
        await hung_turn.wait()  # el padre "piensa" para siempre
        return ""

    dispatcher.dispatch = AsyncMock(side_effect=slow_dispatch)
    tail = BackgroundDelegationQueueAdapter(
        dispatcher=dispatcher, one_shot_resolver=lambda _c, _t: None, store=store
    )
    await tail.start()  # el barrido deja la task `interrupted` sin avisar
    runtime = MagicMock(background_queue=tail)
    try:
        await asyncio.wait_for(background_warnings()(runtime), timeout=1.0)
        await asyncio.sleep(0.05)  # deja arrancar la tarea del aviso
        # El hook ya volvió y el aviso sigue en vuelo, esperando al padre.
        dispatcher.dispatch.assert_awaited_once()
        assert tail._warning_task is not None and not tail._warning_task.done()
    finally:
        await tail.stop()  # corta el aviso en vuelo


async def test_with_queue_real_hook_forwards_question_pending_child_paused(
    tmp_path: Path,
) -> None:
    """Una `awaiting_input` sin notificar (el daemon murió antes del dispatch) se avisa al
    arrancar, agrupada con el resto de la conversación."""
    store = SQLiteBackgroundTaskStore(tmp_path / "bg.db")
    await store.open()
    task_id = await store.create(
        BackgroundTask(
            id="",
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="investigá X",
            system_prompt=None,
            channel="telegram",
            chat_id="42",
            max_iterations=5,
            timeout_seconds=30,
            started_at=datetime.now(timezone.utc),
            status="queued",
        )
    )
    now_ts = datetime.now(timezone.utc)
    await store.update(
        task_id,
        status="awaiting_input",
        run_started_at=now_ts,
        finished_at=now_ts,
        result=f"[{task_id}] needs_input: ¿Qué cuenta uso?",
        result_status="needs_input",
        notified=False,
    )
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock(return_value="")
    tail = BackgroundDelegationQueueAdapter(
        dispatcher=dispatcher, one_shot_resolver=lambda _c, _t: None, store=store
    )
    await tail.start()
    try:
        await background_warnings()(MagicMock(background_queue=tail))
        assert tail._warning_task is not None
        await asyncio.wait_for(asyncio.shield(tail._warning_task), timeout=5)

        dispatcher.dispatch.assert_awaited_once()
        assert dispatcher.dispatch.await_args is not None
        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert f"[{task_id}] needs_input: ¿Qué cuenta uso?" in prompt
        assert "Re-sent after a daemon restart" in prompt
        row = await store.get(task_id, "inaki")
        assert row is not None and row.notified is True
    finally:
        await tail.stop()


async def test_compose_runs_hooks_in_order() -> None:
    order: list[str] = []

    def hook(name: str):
        async def runs(_runtime) -> None:
            order.append(name)

        return runs

    await compose_on_startup(hook("config"), hook("background"))(MagicMock())

    assert order == ["config", "background"]


async def test_if_first_fails_second_runs_anyway(caplog: pytest.LogCaptureFixture) -> None:
    """Un aviso de config roto no puede dejar sin aviso a las delegaciones cortadas."""
    ran: list[str] = []

    async def broken(_runtime) -> None:
        raise RuntimeError("el aviso de config reventó")

    async def healthy(_runtime) -> None:
        ran.append("background")

    with caplog.at_level(logging.ERROR):
        await compose_on_startup(broken, healthy)(MagicMock())

    assert ran == ["background"]
    assert "el aviso de config reventó" in caplog.text


async def test_each_hook_receives_runtime() -> None:
    runtime = MagicMock()
    seen: list[object] = []

    async def hook(r) -> None:
        seen.append(r)

    await compose_on_startup(hook, hook)(runtime)

    assert seen == [runtime, runtime]


def test_run_daemon_mode_passes_runner_two_notices_composed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """El runner recibe UN hook que corre el aviso de config Y el de background."""
    monkeypatch.setattr("inaki.config.ensure_user_channel_dirs", lambda *_a, **_k: None)
    monkeypatch.setattr("inaki.app.assembly.assemble", lambda *_a, **_k: MagicMock())
    captured: dict = {}

    async def _run_daemon(bootstrap_fn, initial, **kwargs):
        captured["al_arrancar"] = kwargs["on_startup"]

    monkeypatch.setattr("inaki.app.runner.run_daemon", _run_daemon)

    bootstrap_mod.run_daemon_mode(Path("/cfg"), Path("/cfg/agents"), MagicMock(), MagicMock())

    runtime = MagicMock()
    runtime.get_agent.side_effect = AssertionError("no hay avisos de config pendientes")
    asyncio.run(captured["al_arrancar"](runtime))

    runtime.background_queue.schedule_post_startup_warnings.assert_called_once_with()
