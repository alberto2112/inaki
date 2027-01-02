"""Unit tests para BackgroundDelegationQueueAdapter (REQ-BGD-1..8 + REQ-DG-11).

El adapter implementa IBackgroundDelegationQueue; estos tests lo corren SIN store (modo en
memoria: ids ``bg-m{N}``). La integración con el store durable vive en
``test_background_queue_persistence.py``.
- enqueue: registra task, devuelve bg-N en <50ms (REQ-BGD-2)
- snapshot_inflight: lista tasks queued/running del caller (REQ-BGD-4)
- start/stop: ciclo del consumer (REQ-BGD-1, 8)
- consumer: ejecuta one-shot bajo Semaphore(3) + dispatch con marker (REQ-BGD-3,5)
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

from inaki.agents.delegation.background_queue import (
    BackgroundDelegationQueueAdapter,
)
from inaki.shared.message import MessageOrigin
from inaki.shared.skip_marker import SKIP_MARKER

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_adapter(
    *,
    one_shot_for: dict | None = None,
    dispatcher: MagicMock | None = None,
    max_concurrent: int = 3,
    result_sender: MagicMock | None = None,
    conversational_channels: frozenset[str] = frozenset(),
) -> tuple[BackgroundDelegationQueueAdapter, MagicMock]:
    """Construye un adapter con dispatcher mockeado.

    ``one_shot_for`` es un dict ``{target_agent_id: one_shot_use_case_mock}`` que
    se resuelve via callable. Si una key no existe, el resolver devuelve None
    (simulando un target desconocido).
    """
    one_shot_for = one_shot_for or {}
    dispatcher = dispatcher or MagicMock()
    dispatcher.dispatch = AsyncMock(return_value="")

    def resolver(caller_id: str, target_id: str, reach):
        return one_shot_for.get(target_id)

    adapter = BackgroundDelegationQueueAdapter(
        dispatcher=dispatcher,
        one_shot_resolver=resolver,
        max_concurrent=max_concurrent,
        result_sender=result_sender,
    )
    # Los canales conversacionales los decide el router (``is_conversational``);
    # el sender mock responde según el set que el test declara.
    if result_sender is not None:
        result_sender.is_conversational = MagicMock(
            side_effect=lambda channel, agent_id: channel in conversational_channels
        )
    return adapter, dispatcher


def _build_sender(*, sink: object | None = None) -> MagicMock:
    """Sender mock que satisface ``IChannelSender`` estructuralmente."""
    sender = MagicMock()
    sender.send_message = AsyncMock()
    sender.build_intermediate_sink = MagicMock(return_value=sink)
    return sender


# ---------------------------------------------------------------------------
# 2.1 — enqueue + snapshot_inflight
# ---------------------------------------------------------------------------


class TestEnqueue:
    async def test_enqueue_returns_bg_m1_first_time(self) -> None:
        """Sin store el id es en memoria (``bg-m{N}``): no se confunde con un id durable."""
        adapter, _ = _build_adapter()

        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="researcher",
                prompt="investigá X",
                system_prompt=None,
                channel="telegram",
                chat_id="42",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id

        assert task_id == "bg-m1"

    async def test_enqueue_counter_monotonic(self) -> None:
        """Triangulación: cada llamada incrementa el counter (REQ-BGD-2)."""
        adapter, _ = _build_adapter()

        id1 = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="r",
                prompt="a",
                system_prompt=None,
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        id2 = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="r",
                prompt="b",
                system_prompt=None,
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        id3 = (
            await adapter.enqueue(
                caller_agent_id="otro",
                target_agent_id="r",
                prompt="c",
                system_prompt=None,
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id

        assert (id1, id2, id3) == ("bg-m1", "bg-m2", "bg-m3")

    async def test_enqueue_completes_in_under_50ms(self) -> None:
        """REQ-BGD-2: latencia <50ms (no espera al hijo)."""
        adapter, _ = _build_adapter()

        start = time.perf_counter()
        await adapter.enqueue(
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="x",
            system_prompt=None,
            channel="",
            chat_id="",
            max_iterations=5,
            timeout_seconds=30,
        )
        elapsed = time.perf_counter() - start

        assert elapsed < 0.050, f"enqueue tardó {elapsed * 1000:.2f}ms (>50ms)"


class TestSnapshotInflight:
    async def test_snapshot_initially_empty(self) -> None:
        adapter, _ = _build_adapter()

        assert adapter.snapshot_inflight("inaki") == []

    async def test_snapshot_contains_just_enqueued_task(self) -> None:
        adapter, _ = _build_adapter()

        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="researcher",
                prompt="investigá el saldo de Galicia",
                system_prompt=None,
                channel="telegram",
                chat_id="42",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id

        snap = adapter.snapshot_inflight("inaki")
        assert len(snap) == 1
        assert snap[0].id == task_id
        assert snap[0].target_agent_id == "researcher"
        assert snap[0].status in {"queued", "running"}
        assert "investigá el saldo de Galicia" in snap[0].prompt_preview

    async def test_snapshot_isolates_by_caller(self) -> None:
        """Triangulación: snapshot de un caller no incluye tasks de otros."""
        adapter, _ = _build_adapter()

        await adapter.enqueue(
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="a",
            system_prompt=None,
            channel="",
            chat_id="",
            max_iterations=5,
            timeout_seconds=30,
        )
        await adapter.enqueue(
            caller_agent_id="alberto",
            target_agent_id="r",
            prompt="b",
            system_prompt=None,
            channel="",
            chat_id="",
            max_iterations=5,
            timeout_seconds=30,
        )

        snap_inaki = adapter.snapshot_inflight("inaki")
        snap_alberto = adapter.snapshot_inflight("alberto")
        assert len(snap_inaki) == 1
        assert len(snap_alberto) == 1
        assert snap_inaki[0].id != snap_alberto[0].id

    async def test_snapshot_for_caller_without_tasks_is_empty_list(self) -> None:
        adapter, _ = _build_adapter()

        await adapter.enqueue(
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="a",
            system_prompt=None,
            channel="",
            chat_id="",
            max_iterations=5,
            timeout_seconds=30,
        )

        assert adapter.snapshot_inflight("otro") == []


# ---------------------------------------------------------------------------
# 2.2 — Lifecycle: start / stop / in-flight abandoned
# ---------------------------------------------------------------------------


def _json_ok(summary: str) -> str:
    """Respuesta del hijo que respeta el footer: bloque JSON de éxito (REQ-BGD-5)."""
    return (
        '```json\n{"status": "success", "summary": "' + summary + '", '
        '"details": null, "reason": null}\n```'
    )


def _one_shot_returning(value: str) -> MagicMock:
    """One-shot mock que devuelve ``value`` cuando se invoca .execute(...)."""
    mock = MagicMock()
    mock.system_prompt = "Sos el hijo."
    mock.execute = AsyncMock(return_value=value)
    return mock


def _one_shot_sleeping(seconds: float, value: str = "done") -> MagicMock:
    """One-shot mock que duerme antes de devolver — para forzar overlap."""

    async def slow(**_kw):
        await asyncio.sleep(seconds)
        return value

    mock = MagicMock()
    mock.system_prompt = "Sos el hijo."
    mock.execute = AsyncMock(side_effect=slow)
    return mock


class TestLifecycle:
    async def test_start_launches_consumer_task(self) -> None:
        adapter, _ = _build_adapter()

        await adapter.start()

        assert adapter._consumer_task is not None
        assert not adapter._consumer_task.done()

        await adapter.stop()

    async def test_start_is_idempotent(self) -> None:
        """Segunda llamada a start() no debe crear un consumer adicional."""
        adapter, _ = _build_adapter()

        await adapter.start()
        primer_task = adapter._consumer_task
        await adapter.start()

        assert adapter._consumer_task is primer_task
        await adapter.stop()

    async def test_stop_cancels_consumer(self) -> None:
        adapter, _ = _build_adapter()
        await adapter.start()
        consumer = adapter._consumer_task

        await asyncio.wait_for(adapter.stop(), timeout=5.0)

        assert consumer is not None and consumer.done()
        assert adapter._consumer_task is None

    async def test_stop_before_start_is_no_op(self) -> None:
        adapter, _ = _build_adapter()

        # No debe lanzar
        await adapter.stop()

    async def test_stop_abandons_in_flight_tasks_without_dispatching(self) -> None:
        """REQ-BGD-8: stop() durante una task in-flight NO debe dispatchar el
        resultado (la task se abandona)."""
        slow_one_shot = _one_shot_sleeping(10.0)
        adapter, dispatcher = _build_adapter(one_shot_for={"r": slow_one_shot})

        await adapter.start()
        await adapter.enqueue(
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="x",
            system_prompt=None,
            channel="",
            chat_id="",
            max_iterations=5,
            timeout_seconds=30,
        )
        # Dejar que el consumer la levante y la lance
        await asyncio.sleep(0.05)
        await asyncio.wait_for(adapter.stop(), timeout=2.0)

        dispatcher.dispatch.assert_not_called()


# ---------------------------------------------------------------------------
# 2.3 — Semaphore(3) + FIFO
# ---------------------------------------------------------------------------


class TestSemaphoreAndFIFO:
    async def test_fourth_task_stays_queued_while_3_run(self) -> None:
        """REQ-BGD-3: solo 3 tasks pueden estar ``running`` simultáneamente."""
        slow = _one_shot_sleeping(0.2)
        adapter, _ = _build_adapter(one_shot_for={"r": slow})

        await adapter.start()
        for _ in range(4):
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="r",
                prompt="x",
                system_prompt=None,
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )

        # Dar tiempo al consumer a tomar 3 y arrancar la 4ta (queue)
        await asyncio.sleep(0.05)
        snap = adapter.snapshot_inflight("inaki")
        running = [t for t in snap if t.status == "running"]
        queued = [t for t in snap if t.status == "queued"]

        assert len(running) == 3
        assert len(queued) == 1

        await adapter.stop()

    async def test_dispatch_fifo_order(self) -> None:
        """REQ-BGD-3: las tasks completan en el mismo orden que se encolaron."""
        fast = _one_shot_sleeping(0.02)
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": fast},
            max_concurrent=1,  # serializa para orden estricto
        )

        await adapter.start()
        ids = []
        for letter in ["a", "b", "c"]:
            ids.append(
                (
                    await adapter.enqueue(
                        caller_agent_id="inaki",
                        target_agent_id="r",
                        prompt=letter,
                        system_prompt=None,
                        channel="",
                        chat_id="",
                        max_iterations=5,
                        timeout_seconds=30,
                    )
                ).task_id
            )

        # Esperar a que las 3 terminen
        await asyncio.sleep(0.2)
        await adapter.stop()

        # Orden de calls al dispatcher coincide con orden de enqueue
        dispatched_prompts = [call.kwargs["prompt"] for call in dispatcher.dispatch.await_args_list]
        # Cada uno empieza con [bg-N] — verifico orden por N
        assert len(dispatched_prompts) == 3
        for idx, expected_id in enumerate(ids):
            assert dispatched_prompts[idx].startswith(f"[{expected_id}] ")


# ---------------------------------------------------------------------------
# 2.4 — Happy path: dispatch con marker + purge tras dispatch exitoso
# ---------------------------------------------------------------------------


class TestHappyPathDispatch:
    async def test_dispatch_invoked_with_marker_and_result(self) -> None:
        """REQ-BGD-5 + REQ-DG-11: prompt dispatcheado tiene formato [bg-N] <result>."""
        one_shot = _one_shot_returning(_json_ok("Saldo $5.420"))
        adapter, dispatcher = _build_adapter(one_shot_for={"researcher": one_shot})

        await adapter.start()
        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="researcher",
                prompt="dame el saldo",
                system_prompt=None,
                channel="telegram",
                chat_id="42",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        await asyncio.sleep(0.05)
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once_with(
            agent_id="inaki",
            prompt=f"[{task_id}] success: Saldo $5.420",
            intermediate_sink=None,  # sin sender → sin live sink
            channel="telegram",
            chat_id="42",
            skip_marker=SKIP_MARKER,
            skip_routing=True,  # un [bg-N] es un resultado, no una intención del usuario
            origin=MessageOrigin.BACKGROUND,  # no lo escribió la persona
            discard_input_on_failure=True,  # si falla se repite: que no deje otra copia
        )

    async def test_each_task_runs_with_its_caller_budget(self) -> None:
        """La cola es una sola para el arnés: el presupuesto viaja con la task.

        Si la cola usara un presupuesto propio, el ``delegation`` per-agente se
        ignoraría en el camino por defecto (``wait=false``).
        """
        one_shot = _one_shot_returning("ok")
        adapter, _ = _build_adapter(one_shot_for={"r": one_shot})

        await adapter.start()
        for caller, iterations, timeout in (("rapido", 2, 15), ("paciente", 20, 600)):
            await adapter.enqueue(
                caller_agent_id=caller,
                target_agent_id="r",
                prompt="x",
                system_prompt=None,
                channel="telegram",
                chat_id="42",
                max_iterations=iterations,
                timeout_seconds=timeout,
            )
        await asyncio.sleep(0.05)
        await adapter.stop()

        budgets = sorted(
            (c.kwargs["max_iterations"], c.kwargs["timeout_seconds"])
            for c in one_shot.execute.await_args_list
        )
        assert budgets == [(2, 15), (20, 600)]

    async def test_dispatch_propagates_original_channel_and_chat_id(self) -> None:
        """Triangulación: el resultado vuelve al scope ORIGINAL, no al default."""
        one_shot = _one_shot_returning("ok")
        adapter, dispatcher = _build_adapter(one_shot_for={"r": one_shot})

        await adapter.start()
        await adapter.enqueue(
            caller_agent_id="alberto",
            target_agent_id="r",
            prompt="x",
            system_prompt=None,
            channel="cli",
            chat_id="local",
            max_iterations=5,
            timeout_seconds=30,
        )
        await asyncio.sleep(0.05)
        await adapter.stop()

        kwargs = dispatcher.dispatch.await_args.kwargs
        assert kwargs["agent_id"] == "alberto"
        assert kwargs["channel"] == "cli"
        assert kwargs["chat_id"] == "local"

    async def test_task_purged_after_successful_dispatch(self) -> None:
        """FIX silent-death: la task se purga DESPUÉS de un dispatch exitoso.

        En el momento del dispatch la task TODAVÍA está en `_tasks` (aún no se
        sabe si la entrega va a tener éxito); una vez que dispatch retorna sin
        error, la task se elimina. Verificamos ambas mitades.
        """
        one_shot = _one_shot_returning("ok")
        adapter, dispatcher = _build_adapter(one_shot_for={"r": one_shot})

        captured: dict = {}

        async def capture_and_return(**kw) -> str:
            # Snapshot del estado del adapter EN el momento del dispatch
            captured["snap"] = list(adapter._tasks.keys())
            return ""

        dispatcher.dispatch.side_effect = capture_and_return

        await adapter.start()
        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="r",
                prompt="x",
                system_prompt=None,
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        await asyncio.sleep(0.05)
        await adapter.stop()

        # Durante el dispatch la task todavía estaba presente...
        assert task_id in captured["snap"]
        # ...y tras un dispatch exitoso se purgó.
        assert task_id not in adapter._tasks

    async def test_task_not_purged_if_dispatch_fails(self) -> None:
        """FIX silent-death: si el dispatch falla en todos los intentos, la task
        NO se purga — queda visible en snapshot para que el agente no la dé por
        perdida ni la relance a ciegas.
        """
        one_shot = _one_shot_returning(_json_ok("ok"))
        adapter, dispatcher = _build_adapter(one_shot_for={"r": one_shot})
        # Todos los intentos de dispatch fallan.
        dispatcher.dispatch.side_effect = RuntimeError("dispatch boom")

        await adapter.start()
        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="r",
                prompt="x",
                system_prompt=None,
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        # Esperar a que se agoten los reintentos (3 intentos con backoff 0.5*n).
        await asyncio.sleep(2.0)
        await adapter.stop()

        # La task sigue viva y aparece en el snapshot del caller — como
        # delivery_failed (NO como running: el hijo ya terminó), con el error.
        assert task_id in adapter._tasks
        snap = adapter.snapshot_inflight("inaki")
        view = next(v for v in snap if v.id == task_id)
        assert view.status == "delivery_failed"
        assert view.error == "RuntimeError: dispatch boom"
        # El resultado del hijo NO se pierde: queda guardado en la task.
        assert adapter._tasks[task_id].result == f"[{task_id}] success: ok"

    async def test_dispatch_retries_and_eventually_delivers(self) -> None:
        """FIX silent-death: un fallo transitorio de dispatch se reintenta; si un
        intento posterior tiene éxito, la task se entrega y se purga.
        """
        one_shot = _one_shot_returning("ok")
        adapter, dispatcher = _build_adapter(one_shot_for={"r": one_shot})

        attempts = {"n": 0}

        async def fails_once(**kw) -> str:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("transient")
            return ""

        dispatcher.dispatch.side_effect = fails_once

        await adapter.start()
        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="r",
                prompt="x",
                system_prompt=None,
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        await asyncio.sleep(1.0)
        await adapter.stop()

        assert attempts["n"] >= 2  # hubo al menos un reintento
        assert task_id not in adapter._tasks  # se entregó y purgó


# ---------------------------------------------------------------------------
# 2.5 — Error path: exception → "[bg-N] failed: ..." + purge igual
# ---------------------------------------------------------------------------


class TestErrorPath:
    async def test_exception_in_one_shot_is_serialized_in_marker(self) -> None:
        """REQ-BGD-5 / REQ-BGP-5: cualquier exception del hijo se reporta como
        `[bg-N] failed (exception): ...` con tipo y mensaje (nunca texto vacío)."""
        broken = MagicMock()
        broken.execute = AsyncMock(side_effect=RuntimeError("boom"))
        adapter, dispatcher = _build_adapter(one_shot_for={"r": broken})

        await adapter.start()
        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="r",
                prompt="x",
                system_prompt=None,
                channel="cli",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        await asyncio.sleep(0.05)
        await adapter.stop()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.startswith(f"[{task_id}] failed (exception)")
        assert "RuntimeError: boom" in prompt

    async def test_unknown_target_reports_unknown_target_agent(self) -> None:
        """Triangulación: si el resolver devuelve None, el adapter no crashea —
        reporta el fallo via dispatch con un mensaje específico."""
        adapter, dispatcher = _build_adapter(one_shot_for={})  # sin targets

        await adapter.start()
        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="fantasma",
                prompt="x",
                system_prompt=None,
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        await asyncio.sleep(0.05)
        await adapter.stop()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert (
            prompt == f"[{task_id}] failed (unknown_target): 'fantasma' is not a known sub-agent."
        )

    async def test_purge_happens_even_if_one_shot_raises(self) -> None:
        """El path de error también se purga: el fallo del hijo se serializa en el
        marker `[bg-N] failed: ...`, se dispatcha con éxito (mock) y la task se
        purga igual que en el happy path."""
        broken = MagicMock()
        broken.execute = AsyncMock(side_effect=ValueError("nope"))
        adapter, _ = _build_adapter(one_shot_for={"r": broken})

        await adapter.start()
        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="r",
                prompt="x",
                system_prompt=None,
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        await asyncio.sleep(0.05)
        await adapter.stop()

        assert task_id not in adapter._tasks


# ---------------------------------------------------------------------------
# 2.6 — FIX bg-result-delivery: la respuesta del padre llega al canal
# ---------------------------------------------------------------------------


async def _enqueue_and_run(
    adapter: BackgroundDelegationQueueAdapter,
    *,
    channel: str = "telegram",
    chat_id: str = "42",
) -> str:
    """Encola una task, deja correr el consumer y detiene el adapter."""
    await adapter.start()
    task_id = (
        await adapter.enqueue(
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="investigá X",
            system_prompt=None,
            channel=channel,
            chat_id=chat_id,
            max_iterations=5,
            timeout_seconds=30,
        )
    ).task_id
    await asyncio.sleep(0.05)
    await adapter.stop()
    return task_id


class TestResultDelivery:
    async def test_parent_reply_is_sent_to_original_channel(self) -> None:
        """FIX bg-result-delivery: el return del dispatch (la respuesta digerida
        del padre) se entrega al ``channel:chat_id`` original — antes se
        descartaba y el usuario nunca veía el anuncio."""
        sender = _build_sender()
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": _one_shot_returning("hallazgos crudos")},
            result_sender=sender,
            conversational_channels=frozenset({"telegram"}),
        )
        dispatcher.dispatch.return_value = "Listo: el informe quedó en estudios/informe.md"

        task_id = await _enqueue_and_run(adapter)

        sender.send_message.assert_awaited_once_with(
            "telegram:42",
            "Listo: el informe quedó en estudios/informe.md",
            agent_id="inaki",
            record_history=False,
        )
        assert task_id not in adapter._tasks

    async def test_skip_response_is_not_sent(self) -> None:
        """El padre puede optar por silencio deliberado: una respuesta __SKIP__
        (aun con preámbulo, detección tolerante) no se entrega al canal."""
        sender = _build_sender()
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": _one_shot_returning("ok")},
            result_sender=sender,
            conversational_channels=frozenset({"telegram"}),
        )
        dispatcher.dispatch.return_value = "Entendido, no aviso. __SKIP__"

        task_id = await _enqueue_and_run(adapter)

        sender.send_message.assert_not_called()
        assert task_id not in adapter._tasks  # el turno SÍ se dispatchó y purgó

    async def test_empty_reply_is_not_sent(self) -> None:
        sender = _build_sender()
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": _one_shot_returning("ok")},
            result_sender=sender,
            conversational_channels=frozenset({"telegram"}),
        )
        dispatcher.dispatch.return_value = "   "

        await _enqueue_and_run(adapter)

        sender.send_message.assert_not_called()

    async def test_non_conversational_channel_does_not_send(self) -> None:
        """Scope de origen CLI/REST (canal fuera de los sinks nativos): el
        dispatch corre igual (historial) pero no hay entrega a canal."""
        sender = _build_sender()
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": _one_shot_returning("ok")},
            result_sender=sender,
            conversational_channels=frozenset({"telegram"}),
        )
        dispatcher.dispatch.return_value = "respuesta"

        await _enqueue_and_run(adapter, channel="cli", chat_id="local")

        dispatcher.dispatch.assert_awaited_once()
        sender.send_message.assert_not_called()
        sender.build_intermediate_sink.assert_not_called()

    async def test_reply_without_target_leaves_warning(self, caplog) -> None:
        """FIX bg-scope-del-turno: una respuesta que no llega a nadie no puede
        salir en silencio. El bug del scope ("", "") no dejó ni una línea."""
        sender = _build_sender()
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": _one_shot_returning(_json_ok("ok"))},
            result_sender=sender,
            conversational_channels=frozenset({"telegram"}),
        )
        dispatcher.dispatch.return_value = "La investigación terminó"

        with caplog.at_level("WARNING", logger="inaki.agents.delegation.background_queue"):
            task_id = await _enqueue_and_run(adapter, channel="", chat_id="")

        sender.send_message.assert_not_called()
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert task_id in warnings[0].getMessage()
        assert "nadie la recibe" in warnings[0].getMessage()

    async def test_live_sink_passed_to_dispatch_in_conversational_channel(self) -> None:
        """La narración intermedia del turno fluye en vivo por el sink del
        sender (mismo patrón que agent_send en el scheduler)."""
        sink_sentinel = object()
        sender = _build_sender(sink=sink_sentinel)
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": _one_shot_returning("ok")},
            result_sender=sender,
            conversational_channels=frozenset({"telegram"}),
        )

        await _enqueue_and_run(adapter)

        sender.build_intermediate_sink.assert_called_once_with("telegram:42", agent_id="inaki")
        assert dispatcher.dispatch.await_args.kwargs["intermediate_sink"] is sink_sentinel

    async def test_send_failure_does_not_block_purge(self) -> None:
        """La entrega es best-effort: si el send falla, la respuesta ya quedó en
        el historial — la task se purga igual (reintentar re-correría el turno
        del LLM y duplicaría historial)."""
        sender = _build_sender()
        sender.send_message.side_effect = RuntimeError("telegram down")
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": _one_shot_returning("ok")},
            result_sender=sender,
            conversational_channels=frozenset({"telegram"}),
        )
        dispatcher.dispatch.return_value = "respuesta"

        task_id = await _enqueue_and_run(adapter)

        dispatcher.dispatch.assert_awaited_once()  # sin reintento del turno
        assert task_id not in adapter._tasks


# ---------------------------------------------------------------------------
# bg-stuck-task — cancel / dismiss
# ---------------------------------------------------------------------------


async def _enqueue(adapter: BackgroundDelegationQueueAdapter, caller: str = "inaki") -> str:
    return (
        await adapter.enqueue(
            caller_agent_id=caller,
            target_agent_id="r",
            prompt="x",
            system_prompt=None,
            channel="",
            chat_id="",
            max_iterations=5,
            timeout_seconds=30,
        )
    ).task_id


class TestCancel:
    async def test_cancels_running_task_without_dispatching(self) -> None:
        adapter, dispatcher = _build_adapter(one_shot_for={"r": _one_shot_sleeping(10.0)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)
        assert adapter.snapshot_inflight("inaki")[0].status == "running"

        res = await adapter.cancel(task_id, "inaki")
        await asyncio.sleep(0.05)
        await adapter.stop()

        assert res.outcome == "cancelled"
        assert adapter.snapshot_inflight("inaki") == []
        assert task_id not in adapter._handles
        dispatcher.dispatch.assert_not_called()

    async def test_cancel_running_releases_semaphore_slot(self) -> None:
        """Con max_concurrent=1, cancelar la que corre deja pasar a la encolada."""
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": _one_shot_sleeping(10.0)}, max_concurrent=1
        )
        await adapter.start()
        first = await _enqueue(adapter)
        second = await _enqueue(adapter)
        await asyncio.sleep(0.05)
        statuses = {v.id: v.status for v in adapter.snapshot_inflight("inaki")}
        assert statuses == {first: "running", second: "queued"}

        await adapter.cancel(first, "inaki")
        await asyncio.sleep(0.05)
        statuses = {v.id: v.status for v in adapter.snapshot_inflight("inaki")}
        await adapter.stop()

        assert statuses == {second: "running"}

    async def test_cancels_queued_task_before_start(self) -> None:
        """Una task que todavía no levantó el consumer tampoco debe correr."""
        one_shot = _one_shot_returning("ok")
        adapter, dispatcher = _build_adapter(one_shot_for={"r": one_shot})
        task_id = await _enqueue(adapter)

        res = await adapter.cancel(task_id, "inaki")
        await adapter.start()
        await asyncio.sleep(0.05)
        await adapter.stop()

        assert res.outcome == "cancelled"
        one_shot.execute.assert_not_called()
        dispatcher.dispatch.assert_not_called()

    async def test_discards_delivery_failed_returning_the_result(self) -> None:
        adapter, dispatcher = _build_adapter(
            one_shot_for={"r": _one_shot_returning(_json_ok("informe"))}
        )
        dispatcher.dispatch.side_effect = RuntimeError("provider caído")
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(2.0)  # agota los reintentos (0.5 + 1.0)

        res = await adapter.cancel(task_id, "inaki")
        await adapter.stop()

        assert res.outcome == "dismissed"
        assert res.result == f"[{task_id}] success: informe"
        assert res.error == "RuntimeError: provider caído"
        assert adapter.snapshot_inflight("inaki") == []

    async def test_does_not_cancel_while_delivering(self) -> None:
        """``delivering`` corre un turno del padre: cortarlo lo dejaría a mitad."""
        adapter, dispatcher = _build_adapter(one_shot_for={"r": _one_shot_returning("ok")})
        release = asyncio.Event()

        async def slow_dispatch(**_kw) -> str:
            await release.wait()
            return ""

        dispatcher.dispatch.side_effect = slow_dispatch
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)

        res = await adapter.cancel(task_id, "inaki")
        status = adapter.snapshot_inflight("inaki")[0].status
        release.set()
        await asyncio.sleep(0.05)
        await adapter.stop()

        assert res.outcome == "delivering"
        assert status == "delivering"
        assert task_id not in adapter._tasks  # la entrega terminó y se purgó

    async def test_other_caller_cannot_cancel(self) -> None:
        adapter, _ = _build_adapter(one_shot_for={"r": _one_shot_sleeping(10.0)})
        task_id = await _enqueue(adapter, caller="inaki")

        res = await adapter.cancel(task_id, "anacleto")

        assert res.outcome == "not_found"
        assert [v.id for v in adapter.snapshot_inflight("inaki")] == [task_id]

    async def test_unknown_id_is_not_found(self) -> None:
        adapter, _ = _build_adapter()

        assert (await adapter.cancel("bg-99", "inaki")).outcome == "not_found"


class TestInspectWithoutStore:
    """Sin store (modo en memoria) ``inspect`` solo conoce lo que está vivo, y lo dice."""

    async def test_live_task_is_inspected_without_transcript(self) -> None:
        adapter, _ = _build_adapter(one_shot_for={"r": _one_shot_sleeping(10.0)})
        task_id = await _enqueue(adapter)

        insp = await adapter.inspect(task_id, "inaki", last_n=10)

        assert insp is not None
        assert insp.persisted is False
        assert insp.messages == []
        assert insp.task.status == "queued"

    async def test_task_of_other_caller_or_nonexistent_is_none(self) -> None:
        adapter, _ = _build_adapter(one_shot_for={"r": _one_shot_sleeping(10.0)})
        task_id = await _enqueue(adapter)

        assert await adapter.inspect(task_id, "otro", last_n=10) is None
        assert await adapter.inspect("bg-m99", "inaki", last_n=10) is None
