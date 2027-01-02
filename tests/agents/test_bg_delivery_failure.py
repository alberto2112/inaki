"""Entrega de un ``[bg-N]`` con el LLM del padre caído: ni copias ni silencio.

Incidente 2026-12-28: tres delegaciones fallaron por un 429 y su entrega también. Cada intento
dejó otra copia del ``[bg-N]`` en el historial (nueve filas) y a la persona no le llegó nada.

Cableado real: cola → ``LLMDispatcherAdapter`` → ``RunAgentUseCase`` → history y store en
SQLite. Solo el LLM, el canal y los repos ajenos al caso están simulados.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.agents.delegation import background_queue
from inaki.agents.delegation.background_queue import BackgroundDelegationQueueAdapter
from inaki.agents.delegation.sqlite_task_store import SQLiteBackgroundTaskStore
from inaki.agents.dispatcher import LLMDispatcherAdapter
from inaki.kernel.domain.agent_settings import RunAgentSettings
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.errors import LLMError
from inaki.shared.message import Message, Role

_RATE_LIMITED = LLMError(
    "Custom HTTP 429: organization 5b8d5907 over its limit", status_code=429, retry_after=12.0
)
_CHILD_OK = '```json\n{"status": "success", "summary": "informe listo"}\n```'


class _Rig:
    def __init__(self, queue, history, llm, sender, store, waits) -> None:
        self.queue = queue
        self.history = history
        self.llm = llm
        self.sender = sender
        self.store = store
        self.waits: list[float] = waits
        self.child: AsyncMock | None = None

    async def run(self, channel: str = "telegram") -> str:
        """Encola una delegación, espera a que se cierre y devuelve su id."""
        await self.queue.start()
        enqueued = await self.queue.enqueue(
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="investigá",
            system_prompt=None,
            channel=channel,
            chat_id="42",
            max_iterations=5,
            timeout_seconds=30,
        )
        for _ in range(500):
            if not self.queue._handles and self.queue._queue.empty():
                break
            await asyncio.sleep(0.01)
        return enqueued.task_id

    async def rows(self) -> list[Message]:
        return await self.history.load("inaki", channel="telegram", chat_id="42")

    def notices(self) -> list[str]:
        return [c.args[1] for c in self.sender.send_message.call_args_list]


@pytest.fixture
async def rig(
    tmp_path: Path, monkeypatch, mock_llm, mock_memory, mock_embedder, mock_skills, mock_tools
):
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = []
    history = SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "history.db")))
    run_agent = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=history,
        tools=mock_tools,
        settings=RunAgentSettings(agent_id="inaki"),
    )
    agent = MagicMock()
    agent.run_agent = run_agent
    one_shot = MagicMock()
    one_shot.system_prompt = "Sos el hijo."
    one_shot.execute = AsyncMock(return_value=_CHILD_OK)
    sender = MagicMock()
    sender.send_message = AsyncMock()
    sender.build_intermediate_sink = MagicMock(return_value=None)
    sender.is_conversational = MagicMock(side_effect=lambda channel, agent_id: channel != "")
    store = SQLiteBackgroundTaskStore(tmp_path / "background_tasks.db")

    waits: list[float] = []
    real_delay = background_queue._retry_delay

    def record_delay(exc: Exception, attempt: int) -> float:
        waits.append(real_delay(exc, attempt))
        return 0.0

    monkeypatch.setattr(background_queue, "_retry_delay", record_delay)
    queue = BackgroundDelegationQueueAdapter(
        dispatcher=LLMDispatcherAdapter({"inaki": agent}),
        one_shot_resolver=lambda caller, target, reach: one_shot,
        result_sender=sender,
        store=store,
    )
    built = _Rig(queue, history, mock_llm, sender, store, waits)
    built.child = one_shot.execute
    yield built
    await queue.stop()


def _results(rows: list[Message]) -> list[Message]:
    return [m for m in rows if m.role is Role.USER and m.content.startswith("[bg-")]


async def test_a_retried_delivery_leaves_a_single_copy(rig) -> None:
    rig.llm.complete.side_effect = [_RATE_LIMITED, _RATE_LIMITED, LLMResponse.of_text("Resumen.")]

    task_id = await rig.run()

    rows = await rig.rows()
    assert len(_results(rows)) == 1
    assert rows[-1].content == "Resumen."
    assert rig.notices() == ["Resumen."]
    assert rig.waits == [12.0, 12.0]  # la espera que pidió el proveedor
    assert task_id not in rig.queue._tasks


async def test_an_undelivered_result_is_kept_once_and_the_user_is_told(rig) -> None:
    rig.llm.complete.side_effect = _RATE_LIMITED

    task_id = await rig.run()

    assert len(_results(await rig.rows())) == 1
    assert len(rig.notices()) == 1
    notice = rig.notices()[0]
    assert task_id in notice and "terminó" in notice and "límite de uso" in notice
    assert "5b8d5907" not in notice  # nada del cuerpo del error
    # Queda en el historial: el agente sabe que lo mandó.
    assert rig.sender.send_message.call_args.kwargs.get("record_history", True) is True
    row = await rig.store.get(task_id, "inaki")
    assert row is not None and row.status == "delivery_failed" and row.notified


async def test_if_the_notice_fails_too_the_next_start_warns(rig) -> None:
    rig.llm.complete.side_effect = _RATE_LIMITED
    rig.sender.send_message.side_effect = RuntimeError("canal caído")

    task_id = await rig.run()

    row = await rig.store.get(task_id, "inaki")
    assert row is not None and row.status == "delivery_failed" and not row.notified

    rig.llm.complete.side_effect = None
    rig.llm.complete.return_value = LLMResponse.of_text("Quedó algo pendiente.")
    rig.sender.send_message.side_effect = None
    rig.queue.schedule_post_startup_warnings()
    await rig.queue._warning_task

    assert rig.notices()[-1] == "Quedó algo pendiente."
    row = await rig.store.get(task_id, "inaki")
    assert row is not None and row.notified


async def test_without_a_channel_nobody_is_notified(rig) -> None:
    rig.llm.complete.side_effect = _RATE_LIMITED

    task_id = await rig.run(channel="")

    rig.sender.send_message.assert_not_called()
    row = await rig.store.get(task_id, "inaki")
    assert row is not None and row.status == "delivery_failed" and row.notified


async def test_a_failed_user_turn_still_keeps_the_question(rig) -> None:
    """El turno normal no cambia: si el LLM falla, lo que escribió la persona queda."""
    rig.llm.complete.side_effect = _RATE_LIMITED
    agent = rig.queue._dispatcher._agents["inaki"]

    with pytest.raises(LLMError):
        await agent.run_agent.execute("hola", channel="telegram", chat_id="42")

    assert [m.content for m in await rig.rows()] == ["hola"]


async def test_startup_warning_that_fails_leaves_no_copies(rig) -> None:
    """El próximo arranque lo vuelve a mandar entero: guardarlo ahora lo duplicaría."""
    rig.llm.complete.side_effect = _RATE_LIMITED
    rig.sender.send_message.side_effect = RuntimeError("canal caído")
    await rig.run()
    before = len(await rig.rows())

    rig.queue.schedule_post_startup_warnings()
    await rig.queue._warning_task

    assert len(await rig.rows()) == before


async def test_an_undelivered_question_is_told_and_resent_at_startup(rig) -> None:
    rig.child.return_value = (
        '```json\n{"status": "needs_input", "summary": "a medias", "question": "¿A o B?"}\n```'
    )
    rig.llm.complete.side_effect = _RATE_LIMITED

    task_id = await rig.run()

    assert len(rig.notices()) == 1
    assert "necesita una respuesta" in rig.notices()[0]
    row = await rig.store.get(task_id, "inaki")
    assert row is not None and row.status == "awaiting_input" and not row.notified

    rig.llm.complete.side_effect = None
    rig.llm.complete.return_value = LLMResponse.of_text("El hijo pregunta: ¿A o B?")
    rig.queue.schedule_post_startup_warnings()
    await rig.queue._warning_task

    assert len(_results(await rig.rows())) == 1


async def test_a_stop_between_attempts_keeps_the_result_and_warns_at_startup(
    rig, monkeypatch
) -> None:
    waiting = asyncio.Event()

    def long_wait(exc: Exception, attempt: int) -> float:  # noqa: ARG001
        waiting.set()
        return 60.0

    monkeypatch.setattr(background_queue, "_retry_delay", long_wait)
    rig.llm.complete.side_effect = _RATE_LIMITED
    running = asyncio.create_task(rig.run())
    await asyncio.wait_for(waiting.wait(), 5)
    await rig.queue.stop()
    task_id = await running

    rig.llm.complete.side_effect = None
    rig.llm.complete.return_value = LLMResponse.of_text("Aviso.")
    await rig.queue.start()
    row = await rig.store.get(task_id, "inaki")
    assert row is not None and row.status == "delivery_failed" and not row.notified
    assert "informe listo" in row.result

    rig.queue.schedule_post_startup_warnings()
    await rig.queue._warning_task

    warning = _results(await rig.rows())
    assert len(warning) == 1
    assert task_id in warning[0].content and "cancel" in warning[0].content
    assert rig.notices() == ["Aviso."]


async def test_a_failed_child_is_reported_as_failed(rig) -> None:
    rig.child.side_effect = _RATE_LIMITED
    rig.llm.complete.side_effect = _RATE_LIMITED

    await rig.run()

    assert "falló" in rig.notices()[0]
