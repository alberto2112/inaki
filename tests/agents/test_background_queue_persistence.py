"""Tests de la cola de delegaciones CON store durable (SQLite real en ``tmp_path``).

Cubre la integración cola ↔ store de ``bg-delegation-transcript``: ids durables, degradación
ruidosa cuando el disco falla (REQ-BGP-8, nivel ERROR por la decisión R1), persistencia del
resultado ANTES del dispatch (REQ-BGP-4), fallos honestos (REQ-BGP-5/6), cancelación y barrido
de arranque (REQ-BGD-8..10), workdirs (REQ-BGW-*) y aviso coalescido (REQ-BGD-11).

El store es el REAL; solo se rompe a propósito (``BrokenStore``) para probar la degradación.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from inaki.agents.delegation.background_queue import BackgroundDelegationQueueAdapter
from inaki.agents.delegation.result_contract import RESULT_FORMAT_FOOTER_PAUSABLE
from inaki.agents.delegation.sqlite_task_store import SQLiteBackgroundTaskStore
from inaki.agents.delegation.workdirs import WorkdirManager
from inaki.kernel.domain.background_task import BackgroundTask, EnqueuedTask, InputFilesRejected
from inaki.kernel.domain.agent_settings import OneShotSettings
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from inaki.kernel.ports.delegation_transcript_port import NullDelegationTranscript
from inaki.shared.errors import AgentNotFoundError, ToolLoopMaxIterationsError
from inaki.shared.message import Message, Role

_LOGGER = "inaki.agents.delegation.background_queue"
_CAPACITY = "background task transcript/durable state unavailable"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class BrokenStore(SQLiteBackgroundTaskStore):
    """Store real al que se le puede romper una operación a la vez (disco lleno, I/O)."""

    def __init__(self, path: Path, *, fail: tuple[str, ...] = ()) -> None:
        super().__init__(path)
        self.fail = set(fail)
        self.calls: Counter[str] = Counter()

    def _try(self, operation: str) -> None:
        self.calls[operation] += 1
        if operation in self.fail:
            raise sqlite3.OperationalError(f"disk I/O error ({operation})")

    async def open(self) -> None:
        self._try("open")
        await super().open()

    async def create(self, task):
        self._try("create")
        return await super().create(task)

    async def update(self, task_id, **fields):
        self._try("update")
        return await super().update(task_id, **fields)

    async def save_outcome(self, task):
        self._try("save_outcome")
        return await super().save_outcome(task)

    async def list_by_status(self, statuses):
        self._try("list_by_status")
        return await super().list_by_status(statuses)

    async def prune(self, now):
        self._try("prune")
        return await super().prune(now)

    async def referenced_workdirs(self):
        self._try("workdirs_referenciados")
        return await super().referenced_workdirs()

    async def pending_notices(self):
        self._try("pending_notices")
        return await super().pending_notices()

    async def mark_notified(self, task_ids):
        self._try("mark_notified")
        return await super().mark_notified(task_ids)

    async def full_snapshot(self, task_id, trace, *, from_seq):
        self._try("snapshot_completo")
        return await super().full_snapshot(task_id, trace, from_seq=from_seq)

    async def reopen_transcript(self, task_id):
        self._try("reabrir_transcript")
        return await super().reopen_transcript(task_id)


class StoreThatFailsOnPause(SQLiteBackgroundTaskStore):
    """Store real que rechaza SOLO la escritura de la transición a ``awaiting_input``: el resto
    del ciclo de vida (running, snapshot, delivering...) persiste con normalidad."""

    async def update(self, task_id, **fields):
        if fields.get("status") == "awaiting_input":
            raise sqlite3.OperationalError("disk I/O error (awaiting_input)")
        return await super().update(task_id, **fields)


def _one_shot(value: str = "ok", *, system_prompt: str = "Sos el hijo.") -> MagicMock:
    mock = MagicMock()
    mock.system_prompt = system_prompt
    mock.execute = AsyncMock(return_value=value)
    return mock


def _build(
    *,
    store=None,
    one_shot_for: dict | None = None,
    dispatcher: MagicMock | None = None,
    max_concurrent: int = 3,
    workdirs: WorkdirManager | None = None,
) -> tuple[BackgroundDelegationQueueAdapter, MagicMock]:
    dispatcher = dispatcher or MagicMock()
    if not isinstance(dispatcher.dispatch, AsyncMock):
        dispatcher.dispatch = AsyncMock(return_value="")
    pool = one_shot_for or {}
    adapter = BackgroundDelegationQueueAdapter(
        dispatcher=dispatcher,
        one_shot_resolver=lambda caller, target: pool.get(target),
        max_concurrent=max_concurrent,
        store=store,
        workdirs=workdirs,
    )
    return adapter, dispatcher


async def _enqueue_complete(
    adapter,
    *,
    caller: str = "inaki",
    target: str = "r",
    prompt: str = "investigá X",
    max_iterations: int = 5,
    timeout_seconds: int = 30,
    **extra,
) -> EnqueuedTask:
    return await adapter.enqueue(
        caller_agent_id=caller,
        target_agent_id=target,
        prompt=prompt,
        system_prompt=None,
        channel="telegram",
        chat_id="42",
        max_iterations=max_iterations,
        timeout_seconds=timeout_seconds,
        **extra,
    )


async def _enqueue(adapter, **kw) -> str:
    """Encola y devuelve solo el ``task_id`` (lo que usa la mayoría de los tests)."""
    return (await _enqueue_complete(adapter, **kw)).task_id


def _errors(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.ERROR]


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    s = SQLiteBackgroundTaskStore(tmp_path / "background_tasks.db")
    yield s
    await s.close()


# ---------------------------------------------------------------------------
# 4.1 — store opcional, ids, _transicionar, degradación ruidosa (REQ-BGP-1, REQ-BGP-8)
# ---------------------------------------------------------------------------


class TestIdsAndBasicPersistence:
    async def test_with_store_ids_are_durable_from_bg_1000(self, store) -> None:
        adapter, _ = _build(store=store)
        await adapter.start()

        first = await _enqueue(adapter)
        second = await _enqueue(adapter)
        await adapter.stop()

        assert (first, second) == ("bg-1000", "bg-1001")

    async def test_row_born_queued_with_scope_budget(self, store) -> None:
        adapter, _ = _build(store=store)
        await adapter.start()

        task_id = await _enqueue(adapter, prompt="investigá el saldo")
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row is not None
        assert (row.status, row.prompt) == ("queued", "investigá el saldo")
        assert (row.channel, row.chat_id) == ("telegram", "42")
        assert (row.max_iterations, row.timeout_seconds) == (5, 30)

    async def test_without_store_ids_are_bg_m_no_collide_with_durable(self) -> None:
        adapter, _ = _build(store=None)

        ids = [await _enqueue(adapter), await _enqueue(adapter), await _enqueue(adapter)]

        assert ids == ["bg-m1", "bg-m2", "bg-m3"]

    async def test_each_transition_arrives_row(self, store) -> None:
        """running y luego el estado terminal quedan en el store, no solo en el dict."""
        seen: dict = {}
        child = _one_shot()

        async def spy_on(**_kw):
            seen["fila"] = await store.get(seen["id"], "inaki")
            return "ok"

        child.execute = AsyncMock(side_effect=spy_on)
        adapter, _ = _build(store=store, one_shot_for={"r": child})
        await adapter.start()

        seen["id"] = await _enqueue(adapter)
        await asyncio.sleep(0.1)
        final = await store.get(seen["id"], "inaki")
        await adapter.stop()

        assert seen["fila"].status == "running"
        assert seen["fila"].run_started_at is not None
        assert final.status == "delivered"


class TestNoisyDegradation:
    """REQ-BGP-8 (R1): el disco es una dependencia externa; si falla, la delegación sigue,
    pero el log (ERROR) nombra la capacidad que se perdió."""

    async def test_open_fail_log_error_delegation_stay_memory(self, tmp_path: Path, caplog) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("open",))
        adapter, dispatcher = _build(store=broken, one_shot_for={"r": _one_shot()})

        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.1)
        await adapter.stop()

        assert task_id == "bg-m1"
        dispatcher.dispatch.assert_awaited_once()
        errors = _errors(caplog)
        assert len(errors) == 1
        assert _CAPACITY in errors[0].getMessage()
        assert "EN MEMORIA" in errors[0].getMessage()

    async def test_create_fail_use_id_memory_deliver(self, tmp_path: Path, caplog) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("create",))
        adapter, dispatcher = _build(store=broken, one_shot_for={"r": _one_shot()})
        await adapter.start()

        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.1)
        await adapter.stop()

        assert task_id == "bg-m1"
        assert f"[{task_id}]" in dispatcher.dispatch.await_args.kwargs["prompt"]
        errors = _errors(caplog)
        assert len(errors) == 1
        assert _CAPACITY in errors[0].getMessage()
        assert task_id in errors[0].getMessage()
        # Una task sin fila no intenta actualizar filas que no existen.
        assert broken.calls["update"] == 0

    async def test_update_fail_log_error_UNA_once_per_task_deliver(
        self, tmp_path: Path, caplog
    ) -> None:
        """Varias transiciones (running, delivering, delivered) → un solo ERROR para la task."""
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("update", "save_outcome"))
        adapter, dispatcher = _build(store=broken, one_shot_for={"r": _one_shot()})
        await adapter.start()

        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.1)
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()  # el resultado llegó desde memoria
        errors = _errors(caplog)
        assert len(errors) == 1
        assert _CAPACITY in errors[0].getMessage()
        assert task_id in errors[0].getMessage()
        assert broken.calls["update"] == 1  # tras el primer fallo se deja de intentar

    async def test_two_tasks_broken_log_each_error(self, tmp_path: Path, caplog) -> None:
        """Triangulación: 'una vez por task' no es 'una vez en total'."""
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("update", "save_outcome"))
        adapter, _ = _build(store=broken, one_shot_for={"r": _one_shot()})
        await adapter.start()

        a = await _enqueue(adapter)
        b = await _enqueue(adapter)
        await asyncio.sleep(0.15)
        await adapter.stop()

        messages = " ".join(r.getMessage() for r in _errors(caplog))
        assert len(_errors(caplog)) == 2
        assert a in messages and b in messages

    async def test_result_deliver_no_can_persisting_before_dispatch(self, tmp_path: Path) -> None:
        """REQ-BGP-8 S3: falla al persistir el resultado → igual se dispatcha desde memoria."""
        broken = BrokenStore(tmp_path / "bg.db", fail=("update", "save_outcome"))
        adapter, dispatcher = _build(
            store=broken, one_shot_for={"r": _one_shot('```json\n{"status":"success"}\n```')}
        )
        await adapter.start()

        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.1)
        await adapter.stop()

        assert dispatcher.dispatch.await_args.kwargs["prompt"].startswith(f"[{task_id}]")
        assert task_id not in adapter._tasks  # y se purgó como siempre


# ---------------------------------------------------------------------------
# 4.8 — workdir al ENCOLAR (REQ-BGW-1/2/3/5)
# ---------------------------------------------------------------------------


@pytest.fixture
def root(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _create(manager: WorkdirManager, caller: str = "inaki") -> Path:
    path = manager.create(caller)
    assert path is not None
    return path


def _manager(root: Path, *, with_flag: bool = True) -> WorkdirManager:
    return WorkdirManager(workspaces={"inaki": root}, with_workdir=["inaki"] if with_flag else [])


class TestWorkdirOnEnqueue:
    async def test_with_flag_create_directory_return_path(self, store, root: Path) -> None:
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()

        enqueued = await _enqueue_complete(adapter)
        await adapter.stop()

        assert enqueued.workdir is not None
        created = Path(enqueued.workdir)
        assert created.is_dir()
        assert created.parent == root.resolve() / "dwss"
        assert len(created.name) == 8
        assert enqueued.workdir_unavailable is False
        assert enqueued.input_files == []

    async def test_path_absolute_stay_row_survives_restart(self, store, root: Path) -> None:
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()
        enqueued = await _enqueue_complete(adapter)
        await adapter.stop()

        await store.open()  # "reinicio": se relee la fila desde el disco
        row = await store.get(enqueued.task_id, "inaki")

        assert row is not None
        assert row.workdir == enqueued.workdir

    async def test_two_delegations_receive_directories_distinct(self, store, root: Path) -> None:
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()

        a = await _enqueue_complete(adapter)
        b = await _enqueue_complete(adapter)
        await adapter.stop()

        assert a.workdir != b.workdir
        assert Path(a.workdir).is_dir() and Path(b.workdir).is_dir()  # type: ignore[arg-type]

    async def test_without_flag_no_create_nothing(self, store, root: Path) -> None:
        adapter, _ = _build(store=store, workdirs=_manager(root, with_flag=False))
        await adapter.start()

        enqueued = await _enqueue_complete(adapter)
        row = await store.get(enqueued.task_id, "inaki")
        await adapter.stop()

        assert enqueued.workdir is None
        assert enqueued.workdir_unavailable is False
        assert not (root / "dwss").exists()
        assert row is not None and row.workdir is None

    async def test_without_manager_injected_no_create_nothing(self, store, root: Path) -> None:
        adapter, _ = _build(store=store, workdirs=None)
        await adapter.start()

        enqueued = await _enqueue_complete(adapter)
        await adapter.stop()

        assert enqueued.workdir is None and enqueued.workdir_unavailable is False
        assert not (root / "dwss").exists()

    async def test_flag_per_caller(self, store, root: Path) -> None:
        """Triangulación: otro caller sin flag no recibe directorio aunque comparta cola."""
        manager = WorkdirManager(workspaces={"inaki": root, "otro": root}, with_workdir=["inaki"])
        adapter, _ = _build(store=store, workdirs=manager)
        await adapter.start()

        with_ = await _enqueue_complete(adapter, caller="inaki")
        without = await _enqueue_complete(adapter, caller="otro")
        await adapter.stop()

        assert with_.workdir is not None
        assert without.workdir is None

    async def test_dwss_no_writable_enqueue_without_workdir_log_error(
        self, store, root: Path, caplog
    ) -> None:
        """REQ-BGW-2 S4: sin ``input_files`` es degradación ruidosa, no abortar."""
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        (root / "dwss").write_text("soy un fichero, no un directorio")
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()

        enqueued = await _enqueue_complete(adapter)
        row = await store.get(enqueued.task_id, "inaki")
        await adapter.stop()

        assert enqueued.task_id == "bg-1000"  # la delegación SÍ se encoló
        assert enqueued.workdir is None
        assert enqueued.workdir_unavailable is True
        assert row is not None and row.workdir is None
        errors = [r.getMessage() for r in _errors(caplog)]
        assert len(errors) == 1
        assert "background task workdir unavailable" in errors[0]

    async def test_task_degraded_memory_keep_workdir(self, tmp_path: Path, root: Path) -> None:
        """REQ-BGW-3: una task ``bg-m*`` (sin fila) mantiene la ruta en memoria."""
        adapter, _ = _build(store=None, workdirs=_manager(root))

        enqueued = await _enqueue_complete(adapter)

        assert enqueued.task_id == "bg-m1"
        assert enqueued.workdir is not None
        assert adapter._tasks["bg-m1"].workdir == enqueued.workdir

    async def test_registration_creation_cleared_exist_row(self, store, root: Path) -> None:
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()

        await _enqueue_complete(adapter)
        await adapter.stop()

        assert adapter._being_created == set()


# ---------------------------------------------------------------------------
# 4.12 — input_files: copia ANTES de encolar, validación previa, rechazo sin efectos
# ---------------------------------------------------------------------------


def _inputs(root: Path) -> None:
    (root / "notas").mkdir()
    (root / "notas" / "a.md").write_text("# a\n")
    (root / "datos.csv").write_text("x,y\n1,2\n")


class TestInputFiles:
    async def test_files_are_workdir_BEFORE_creating_row(self, store, root: Path) -> None:
        """REQ-BGW-13 S1: el hijo los ve desde su primer paso; no hay carrera con el arranque."""
        _inputs(root)
        seen: dict = {}
        real_create = store.create

        async def spy_on(task):
            seen["workdir"] = task.workdir
            seen["contenido"] = sorted(p.name for p in Path(task.workdir).iterdir())
            seen["en_creacion"] = set(adapter._being_created)
            return await real_create(task)

        store.create = spy_on  # type: ignore[method-assign]
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()

        enqueued = await _enqueue_complete(adapter, input_files=["notas/a.md", "datos.csv"])
        await adapter.stop()

        assert seen["contenido"] == ["a.md", "datos.csv"]
        assert seen["workdir"] in seen["en_creacion"]  # protegido del barrido mientras tanto
        assert enqueued.workdir == seen["workdir"]
        assert enqueued.input_files == ["a.md", "datos.csv"]
        assert (Path(enqueued.workdir) / "a.md").read_text() == "# a\n"  # type: ignore[arg-type]
        assert (root / "notas" / "a.md").read_text() == "# a\n"  # el original no se toca

    async def test_row_save_basenames_survive_restart(self, store, root: Path) -> None:
        """REQ-BGW-14 S2."""
        _inputs(root)
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()
        enqueued = await _enqueue_complete(adapter, input_files=["notas/a.md", "datos.csv"])
        await adapter.stop()

        await store.open()
        row = await store.get(enqueued.task_id, "inaki")

        assert row is not None
        assert row.input_files == ["a.md", "datos.csv"]  # basenames, no las rutas pedidas
        assert row.workdir == enqueued.workdir

    async def test_copy_do_outside_event_loop(self, store, root: Path) -> None:
        """``prepare`` copia hasta 50 MiB de forma síncrona: nunca en el hilo del loop."""
        import threading

        _inputs(root)
        manager = _manager(root)
        threads: list[int] = []
        real_prepare = manager.prepare

        def spy_on(caller, input_files):
            threads.append(threading.get_ident())
            return real_prepare(caller, input_files)

        manager.prepare = spy_on  # type: ignore[method-assign]
        adapter, _ = _build(store=store, workdirs=manager)
        await adapter.start()

        await _enqueue_complete(adapter, input_files=["datos.csv"])
        await adapter.stop()

        assert len(threads) == 1
        assert threads[0] != threading.get_ident()

    async def test_creating_workdir_without_inputs_run_outside_event_loop(
        self, store, root: Path
    ) -> None:
        """``create`` hace mkdir + ``secrets`` (E/S): el camino sin ``input_files`` no puede
        bloquear el loop que atiende a todos los canales, igual que el de ``prepare``."""
        import threading

        manager = _manager(root)
        threads: list[int] = []
        real_create = manager.create

        def spy_on(caller):
            threads.append(threading.get_ident())
            return real_create(caller)

        manager.create = spy_on  # type: ignore[method-assign]
        adapter, _ = _build(store=store, workdirs=manager)
        await adapter.start()

        enqueued = await _enqueue_complete(adapter)
        await adapter.stop()

        assert len(threads) == 1
        assert threads[0] != threading.get_ident()
        assert enqueued.workdir is not None and Path(enqueued.workdir).is_dir()

    async def test_without_flag_reject_no_create_nor_enqueue_nothing(
        self, store, root: Path
    ) -> None:
        """REQ-BGW-11 S2."""
        _inputs(root)
        adapter, dispatcher = _build(store=store, workdirs=_manager(root, with_flag=False))
        await adapter.start()

        with pytest.raises(InputFilesRejected) as exc_info:
            await _enqueue_complete(adapter, input_files=["datos.csv"])
        rows = await store.list_by_status(["queued", "running"])
        await adapter.stop()

        assert exc_info.value.reason == "input_files_require_workdir"
        assert not (root / "dwss").exists()
        assert rows == []
        assert adapter._tasks == {} and adapter._queue.empty()

    async def test_without_manager_injected_reject(self, store, root: Path) -> None:
        _inputs(root)
        adapter, _ = _build(store=store, workdirs=None)
        await adapter.start()

        with pytest.raises(InputFilesRejected) as exc_info:
            await _enqueue_complete(adapter, input_files=["datos.csv"])
        await adapter.stop()

        assert exc_info.value.reason == "input_files_require_workdir"

    @pytest.mark.parametrize(
        ("requested_item", "reason"),
        [
            ("../../etc/passwd", "input_file_outside_workspace"),
            ("falta.md", "input_file_not_found"),
            ("notas", "input_file_not_a_file"),
        ],
    )
    async def test_input_invalid_reject_without_creating_dir_nor_row_nor_task(
        self, store, root: Path, requested_item: str, reason: str
    ) -> None:
        """REQ-BGW-12: la validación corre ANTES de crear nada."""
        _inputs(root)
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()

        with pytest.raises(InputFilesRejected) as exc_info:
            await _enqueue_complete(adapter, input_files=["datos.csv", requested_item])
        rows = await store.list_by_status(["queued"])
        await adapter.stop()

        assert exc_info.value.reason == reason
        assert exc_info.value.path == requested_item
        assert not (root / "dwss").exists()
        assert rows == [] and adapter._tasks == {}
        assert adapter._being_created == set()

    async def test_dwss_no_writable_with_inputs_reject_instead_of_degrade(
        self, store, root: Path
    ) -> None:
        """REQ-BGW-13 S3: con insumos NO se encola sin workdir (sería arrancar sin lo prometido)."""
        _inputs(root)
        (root / "dwss").write_text("soy un fichero, no un directorio")
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()

        with pytest.raises(InputFilesRejected) as exc_info:
            await _enqueue_complete(adapter, input_files=["datos.csv"])
        rows = await store.list_by_status(["queued"])
        await adapter.stop()

        assert exc_info.value.reason == "input_files_workdir_unavailable"
        assert rows == [] and adapter._tasks == {}

    async def test_abort_after_copying_no_leave_directory_orphan(self, store, root: Path) -> None:
        """Si el registro de la fila se cancela con los insumos ya copiados, el workdir se
        borra: no queda un directorio que nadie referencia."""
        _inputs(root)

        async def was_cancelled(task):
            raise asyncio.CancelledError

        store.create = was_cancelled  # type: ignore[method-assign]
        adapter, _ = _build(store=store, workdirs=_manager(root))
        await adapter.start()

        with pytest.raises(asyncio.CancelledError):
            await _enqueue_complete(adapter, input_files=["datos.csv"])
        await adapter.stop()

        assert list((root / "dwss").iterdir()) == []
        assert adapter._being_created == set()


# ---------------------------------------------------------------------------
# 4.2 — _run_task: recorder, footer, resultado estructurado, persistido ANTES del dispatch
# ---------------------------------------------------------------------------

_JSON_OK = '```json\n{"status": "success", "summary": "Saldo $5.420", "details": "cuenta 1: 5420", "reason": null}\n```'
_FAILURE_JSON = '```json\n{"status": "failed", "summary": "no pude entrar", "details": null, "reason": "login_denied"}\n```'


async def _run(adapter, **kw) -> str:
    """Start + encolar + dejar correr + stop. Devuelve el task_id.

    ``stop`` cierra el store; se lo reabre para que el test pueda leer las filas (equivale
    a mirar el fichero tras un reinicio)."""
    await adapter.start()
    task_id = await _enqueue(adapter, **kw)
    await asyncio.sleep(0.15)
    await adapter.stop()
    if adapter._store is not None:
        await adapter._store.open()
    return task_id


class TestRunTaskContract:
    async def test_child_receive_footer_over_prompt_caller(self, store) -> None:
        """REQ-BGD-5 / REQ-DG-11: el path async lleva el contrato JSON, en su variante pausable."""
        child = _one_shot(_JSON_OK)
        adapter, _ = _build(store=store, one_shot_for={"r": child})
        await adapter.start()
        await adapter.enqueue(
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="x",
            system_prompt="Prompt del caller.",
            channel="telegram",
            chat_id="42",
            max_iterations=5,
            timeout_seconds=30,
        )
        await asyncio.sleep(0.1)
        await adapter.stop()

        sent = child.execute.await_args.kwargs["system_prompt"]
        assert sent == "Prompt del caller.\n\n" + RESULT_FORMAT_FOOTER_PAUSABLE

    async def test_without_system_prompt_caller_footer_go_over_default_child(self, store) -> None:
        """REQ-BGD-5 S3."""
        child = _one_shot(_JSON_OK, system_prompt="Default del sub-agente.")
        adapter, _ = _build(store=store, one_shot_for={"r": child})

        await _run(adapter)

        sent = child.execute.await_args.kwargs["system_prompt"]
        assert sent == "Default del sub-agente.\n\n" + RESULT_FORMAT_FOOTER_PAUSABLE

    async def test_row_keep_system_prompt_caller_without_footer(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        task_id = (
            await adapter.enqueue(
                caller_agent_id="inaki",
                target_agent_id="r",
                prompt="x",
                system_prompt="Prompt del caller.",
                channel="",
                chat_id="",
                max_iterations=5,
                timeout_seconds=30,
            )
        ).task_id
        await adapter.stop()
        await store.open()

        assert (await store.get(task_id, "inaki")).system_prompt == "Prompt del caller."

    async def test_child_receive_recorder_bound_row(self, store) -> None:
        """REQ-BGP-2: lo que el hijo anota en el recorder queda en el transcript durable."""

        async def child_that_records(**kw):
            await kw["recorder"].record(Message(role=Role.USER, content="paso 1"))
            return _JSON_OK

        child = _one_shot()
        child.execute = AsyncMock(side_effect=child_that_records)
        adapter, _ = _build(store=store, one_shot_for={"r": child})
        task_id = await _run(adapter)

        steps, total = await store.messages(task_id, last_n=10)

        assert total == 1
        assert steps[0].content == "paso 1"

    async def test_without_store_recorder_null_but_child_run(self) -> None:
        child = _one_shot(_JSON_OK)
        adapter, dispatcher = _build(store=None, one_shot_for={"r": child})

        await _run(adapter)

        assert child.execute.await_args.kwargs["recorder"].trace == []
        dispatcher.dispatch.assert_awaited_once()


class TestStructuredResult:
    async def test_result_with_json_arrives_structured_parent(self, store) -> None:
        """REQ-BGD-5 S1."""
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})

        task_id = await _run(adapter)

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt == f"[{task_id}] success: Saldo $5.420\n\ncuenta 1: 5420"

    async def test_row_save_message_exact_status_child_closing(self, store) -> None:
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})

        task_id = await _run(adapter)
        row = await store.get(task_id, "inaki")

        assert row.status == "delivered"
        assert row.result == dispatcher.dispatch.await_args.kwargs["prompt"]
        assert row.result_status == "success"
        assert row.result_parse_error is False
        assert row.finished_at is not None
        assert row.run_started_at is not None and row.run_started_at <= row.finished_at

    async def test_failure_declared_per_child_deliver_as_such(self, store) -> None:
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _one_shot(_FAILURE_JSON)})

        task_id = await _run(adapter)

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.startswith(
            f"[{task_id}] failed (reported by the child, reason: login_denied): no pude entrar"
        )
        assert (await store.get(task_id, "inaki")).result_status == "failed"

    async def test_without_block_json_arrives_text_raw_marked_result_parse_error(
        self, store
    ) -> None:
        """REQ-BGD-5 S2: el trabajo del hijo no se pierde por no respetar el formato."""
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _one_shot("Te hice un informe largo.")}
        )

        task_id = await _run(adapter)
        row = await store.get(task_id, "inaki")

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.startswith(f"[{task_id}] completed, but without the required JSON")
        assert prompt.endswith("Te hice un informe largo.")
        assert row.result_parse_error is True
        assert row.result_status is None


class TestResultBeforeDispatch:
    async def test_when_run_dispatch_row_have_result(self, store) -> None:
        """REQ-BGP-4: si el daemon muere durante la entrega, el resultado ya está a salvo."""
        seen: dict = {}
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})

        async def spy_on(**kw):
            seen["fila"] = await store.get(seen["id"], "inaki")
            seen["prompt"] = kw["prompt"]
            return ""

        dispatcher.dispatch = AsyncMock(side_effect=spy_on)
        await adapter.start()
        seen["id"] = await _enqueue(adapter)
        await asyncio.sleep(0.15)
        await adapter.stop()

        assert seen["fila"].status == "delivering"
        assert seen["fila"].result == seen["prompt"]
        assert seen["fila"].result_status == "success"

    async def test_if_dispatch_fail_row_stay_delivery_failed_with_result(self, store) -> None:
        """REQ-BGP-4 S1 + bg-stuck-task: una entrega fallida no es ``running`` ni se pierde."""
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})
        dispatcher.dispatch = AsyncMock(side_effect=RuntimeError("provider caído"))
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(2.0)  # agota los 3 intentos (backoff 0.5 + 1.0)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivery_failed"
        assert row.error == "RuntimeError: provider caído"
        assert row.result == f"[{task_id}] success: Saldo $5.420\n\ncuenta 1: 5420"
        assert task_id in adapter._tasks  # sigue viva para el padre

    async def test_return_dispatch_deliver_channel(self, store) -> None:
        """El valor de retorno del dispatch NUNCA se descarta (bg-result-delivery)."""
        sender = MagicMock()
        sender.send_message = AsyncMock()
        sender.build_intermediate_sink = MagicMock(return_value=None)
        sender.is_conversational = MagicMock(return_value=True)
        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(return_value="Listo: el informe quedó guardado")
        adapter = BackgroundDelegationQueueAdapter(
            dispatcher=dispatcher,
            one_shot_resolver=lambda caller, target: _one_shot(_JSON_OK),
            result_sender=sender,
            store=store,
        )

        await _run(adapter)

        sender.send_message.assert_awaited_once_with(
            "telegram:42",
            "Listo: el informe quedó guardado",
            agent_id="inaki",
            record_history=False,
        )


# ---------------------------------------------------------------------------
# 4.9 — el hijo recibe la instrucción del workdir; el éxito la menciona (REQ-BGW-4/10/14)
# ---------------------------------------------------------------------------


class TestChildPromptWithWorkdir:
    async def test_message_task_carry_path_relative_absolute_inputs(
        self, store, root: Path
    ) -> None:
        _inputs(root)
        child = _one_shot(_JSON_OK)
        adapter, _ = _build(store=store, one_shot_for={"r": child}, workdirs=_manager(root))
        await adapter.start()

        enqueued = await _enqueue_complete(
            adapter, prompt="analizá los datos", input_files=["notas/a.md", "datos.csv"]
        )
        await asyncio.sleep(0.15)
        await adapter.stop()

        sent = child.execute.await_args.kwargs["task"]
        relative = f"dwss/{Path(enqueued.workdir).name}/"  # type: ignore[arg-type]
        assert sent.startswith("analizá los datos")
        assert f"`{relative}`" in sent
        assert f"`{enqueued.workdir}`" in sent
        assert "Input files provided for this task: a.md, datos.csv" in sent

    async def test_without_inputs_instruction_no_mention_input_files(
        self, store, root: Path
    ) -> None:
        child = _one_shot(_JSON_OK)
        adapter, _ = _build(store=store, one_shot_for={"r": child}, workdirs=_manager(root))

        await _run(adapter)

        sent = child.execute.await_args.kwargs["task"]
        assert "Working directory for this task" in sent
        assert "Input files provided" not in sent

    async def test_without_workdir_prompt_identical_today(self, store, root: Path) -> None:
        child = _one_shot(_JSON_OK)
        adapter, _ = _build(
            store=store, one_shot_for={"r": child}, workdirs=_manager(root, with_flag=False)
        )

        await _run(adapter, prompt="investigá X")

        assert child.execute.await_args.kwargs["task"] == "investigá X"

    async def test_row_save_prompt_original_without_instruction(self, store, root: Path) -> None:
        adapter, _ = _build(
            store=store, one_shot_for={"r": _one_shot(_JSON_OK)}, workdirs=_manager(root)
        )

        task_id = await _run(adapter, prompt="investigá X")

        assert (await store.get(task_id, "inaki")).prompt == "investigá X"

    async def test_success_mention_workdir_receive_parent(self, store, root: Path) -> None:
        """REQ-BGW-10 (SHOULD): el padre sabe dónde buscar lo que el hijo produjo."""
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _one_shot(_JSON_OK)}, workdirs=_manager(root)
        )

        task_id = await _run(adapter)

        row = await store.get(task_id, "inaki")
        relative = f"dwss/{Path(row.workdir).name}/"  # type: ignore[arg-type]
        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.endswith(
            f"\n\nWorking directory: {relative} (deleted when this task is pruned)."
        )
        assert row.result == prompt  # lo persistido es lo entregado

    async def test_result_without_json_mention_workdir(self, store, root: Path) -> None:
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _one_shot("prosa sin json")}, workdirs=_manager(root)
        )

        await _run(adapter)

        assert "Working directory: dwss/" in dispatcher.dispatch.await_args.kwargs["prompt"]

    async def test_without_workdir_result_no_mention_any_directory(self, store, root: Path) -> None:
        adapter, dispatcher = _build(
            store=store,
            one_shot_for={"r": _one_shot(_JSON_OK)},
            workdirs=_manager(root, with_flag=False),
        )

        await _run(adapter)

        assert "Working directory" not in dispatcher.dispatch.await_args.kwargs["prompt"]


# ---------------------------------------------------------------------------
# 4.3 — fallos clasificados y honestos (REQ-BGP-5/6)
# ---------------------------------------------------------------------------


def _child_that_raises(exc: BaseException) -> MagicMock:
    child = _one_shot()
    child.execute = AsyncMock(side_effect=exc)
    return child


class TestClassifiedFailures:
    async def test_exception_reported_with_type_message_hint_inspect(self, store) -> None:
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _child_that_raises(RuntimeError("boom"))}
        )

        task_id = await _run(adapter)

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.startswith(
            f"[{task_id}] failed (exception): the child agent stopped with an error."
        )
        assert "- error: RuntimeError: boom" in prompt
        assert f"background_tasks(action=inspect, task_id={task_id})" in prompt

    async def test_exception_without_message_never_leave_detail_empty(self, store) -> None:
        """REQ-BGP-5 S3: el bug original era ``failed: TimeoutError: `` con el texto en blanco."""
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _child_that_raises(RuntimeError(""))}
        )

        await _run(adapter)

        assert (
            "- error: RuntimeError (no message)" in dispatcher.dispatch.await_args.kwargs["prompt"]
        )

    async def test_timeout_classified_with_budget_spent(self, store) -> None:
        """REQ-BGP-5 S1."""
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _child_that_raises(TimeoutError(""))}
        )
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)
        await adapter.stop()
        await store.open()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.startswith(
            f"[{task_id}] failed (timeout): the child agent ran out of time (30s) before finishing."
        )
        assert "- budget: 30s / 5 iterations — used " in prompt
        row = await store.get(task_id, "inaki")
        assert row.failure is not None and row.failure.kind == "timeout"
        assert row.failure.detail == "TimeoutError (no message)"

    async def test_max_iterations_quote_last_said_child(self, store) -> None:
        """REQ-BGP-5 S2."""
        adapter, dispatcher = _build(
            store=store,
            one_shot_for={"r": _child_that_raises(ToolLoopMaxIterationsError("sigo buscando"))},
        )

        task_id = await _run(adapter)

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert (
            f"[{task_id}] failed (max_iterations): the child agent used all 5 iterations" in prompt
        )
        assert "last step: said: «sigo buscando»" in prompt
        row = await store.get(task_id, "inaki")
        assert row.failure.kind == "max_iterations"  # type: ignore[union-attr]
        assert row.failure.iterations_used == 5  # type: ignore[union-attr]

    async def test_failure_persist_classified_task_ends_delivered(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_raises(ValueError("nope"))})

        task_id = await _run(adapter)
        row = await store.get(task_id, "inaki")

        assert row.status == "delivered"
        assert row.failure is not None
        assert (row.failure.kind, row.failure.detail) == ("exception", "ValueError: nope")
        assert row.result_status is None  # no hubo respuesta del hijo que parsear
        assert row.result is not None and "failed (exception)" in row.result

    async def test_target_unknown_no_have_transcript_nor_hint_inspect(self, store) -> None:
        adapter, dispatcher = _build(store=store, one_shot_for={})
        await adapter.start()
        task_id = await _enqueue(adapter, target="fantasma")
        await asyncio.sleep(0.15)
        await adapter.stop()
        await store.open()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        row = await store.get(task_id, "inaki")
        assert (
            prompt == f"[{task_id}] failed (unknown_target): 'fantasma' is not a known sub-agent."
        )
        assert row.failure.kind == "unknown_target"  # type: ignore[union-attr]
        assert (await store.messages(task_id, last_n=10))[1] == 0

    async def test_cancellation_no_reported_as_failure(self, store) -> None:
        """``CancelledError`` no es un fallo del hijo: ``cancel`` no dispatcha nada."""
        child = _one_shot()

        async def eternal(**_kw):
            await asyncio.sleep(10)

        child.execute = AsyncMock(side_effect=eternal)
        adapter, dispatcher = _build(store=store, one_shot_for={"r": child})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)

        await adapter.cancel(task_id, "inaki")
        await asyncio.sleep(0.05)
        await adapter.stop()

        dispatcher.dispatch.assert_not_called()


def _tool_call(call_id: str, name: str) -> dict:
    return {"id": call_id, "function": {"name": name, "arguments": '{"command": "rm -rf /tmp/x"}'}}


def _real_child_hung_in_a_tool() -> RunAgentOneShotUseCase:
    """One-shot REAL (run_tool_loop incluido) cuyo LLM pide dos tools y la primera se cuelga."""
    llm = AsyncMock()
    llm.complete.return_value = LLMResponse(
        text_blocks=["voy a limpiar"],
        tool_calls=[_tool_call("c1", "shell_exec"), _tool_call("c2", "write_file")],
    )
    tools = MagicMock()
    tools.get_schemas.return_value = []
    tools.requires_operator.return_value = False

    async def hangs(*_a, **_kw):
        await asyncio.sleep(30)

    tools.execute = AsyncMock(side_effect=hangs)
    settings = OneShotSettings(
        agent_id="r",
        system_prompt="Sos el hijo.",
        circuit_breaker_threshold=2,
        request_delay_seconds=0.0,
    )
    return RunAgentOneShotUseCase(llm=llm, tools=tools, settings=settings)


class TestTimeoutMidTool:
    """REQ-BGP-6: el caso real que originó el cambio. El padre leyó ``TimeoutError`` sin
    mensaje y concluyó que no se había ejecutado nada; la tool SÍ había corrido."""

    async def test_report_name_tool_flight_say_effect_unknown(self, store) -> None:
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _real_child_hung_in_a_tool()})
        await adapter.start()
        task_id = await _enqueue(adapter, timeout_seconds=1)
        await asyncio.sleep(1.6)
        await adapter.stop()
        await store.open()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.startswith(f"[{task_id}] failed (timeout)")
        assert "tool call in flight: shell_exec(" in prompt
        assert "outcome unknown, it may have had side effects" in prompt
        assert "Verify before retrying" in prompt
        assert "- not started: write_file" in prompt
        assert "last step: called shell_exec, write_file" in prompt
        assert "did not run" not in prompt and "not executed" not in prompt

    async def test_transcript_durable_keep_tool_call_without_reply(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _real_child_hung_in_a_tool()})
        await adapter.start()
        task_id = await _enqueue(adapter, timeout_seconds=1)
        await asyncio.sleep(1.6)
        await adapter.stop()
        await store.open()

        steps, total = await store.messages(task_id, last_n=10)
        row = await store.get(task_id, "inaki")

        assert [p.role.value for p in steps] == ["user", "assistant"]
        assert [tc["id"] for tc in steps[1].tool_calls or []] == ["c1", "c2"]
        assert total == 2
        assert row.failure.in_flight_tool.name == "shell_exec"  # type: ignore[union-attr]
        assert row.failure.not_started_tools == ["write_file"]  # type: ignore[union-attr]

    async def test_without_store_report_come_out_honest_from_memory(self) -> None:
        """El reporte NO depende del disco: sale del ``trace`` en memoria."""
        adapter, dispatcher = _build(store=None, one_shot_for={"r": _real_child_hung_in_a_tool()})
        await adapter.start()
        await _enqueue(adapter, timeout_seconds=1)
        await asyncio.sleep(1.6)
        await adapter.stop()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert "tool call in flight: shell_exec(" in prompt
        assert "outcome unknown, it may have had side effects" in prompt


class TestFailureWithWorkdir:
    async def test_failure_task_with_workdir_mention(self, store, root: Path) -> None:
        """REQ-BGW-10 S1 de punta a punta: cola → clasificación → mensaje al padre."""
        adapter, dispatcher = _build(
            store=store,
            one_shot_for={"r": _child_that_raises(RuntimeError("boom"))},
            workdirs=_manager(root),
        )

        task_id = await _run(adapter)

        row = await store.get(task_id, "inaki")
        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert f"- workdir: dwss/{Path(row.workdir).name}/" in prompt  # type: ignore[arg-type]
        assert "partial outputs may be there" in prompt


# ---------------------------------------------------------------------------
# 4.4 — cancel async con persistencia (REQ-BGP-4 S2, REQ-BGD-10 S1/S2, REQ-BGD-8 S3)
# ---------------------------------------------------------------------------


def _slow_child(seconds: float = 10.0) -> MagicMock:
    child = _one_shot()

    async def slow(**_kw):
        await asyncio.sleep(seconds)
        return _JSON_OK

    child.execute = AsyncMock(side_effect=slow)
    return child


class TestPersistentCancel:
    async def test_cancel_queued_leave_cancelled_without_messages_nor_dispatch(self, store) -> None:
        """REQ-BGP-4 S2."""
        child = _slow_child()
        adapter, dispatcher = _build(store=store, one_shot_for={"r": child}, max_concurrent=1)
        await adapter.start()
        first = await _enqueue(adapter)
        second = await _enqueue(adapter)  # queda queued: el semáforo está tomado
        await asyncio.sleep(0.05)

        res = await adapter.cancel(second, "inaki")
        row = await store.get(second, "inaki")
        await adapter.cancel(first, "inaki")
        await asyncio.sleep(0.05)
        steps = await store.messages(second, last_n=10)
        await adapter.stop()

        assert res.outcome == "cancelled"
        assert row.status == "cancelled"
        assert row.finished_at is not None
        assert row.result is None and row.failure is None
        assert steps == ([], 0)
        dispatcher.dispatch.assert_not_called()
        assert child.execute.await_count == 1  # solo la primera llegó a correr

    async def test_cancel_running_persist_cancelled_no_dispatch(self, store) -> None:
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _slow_child()})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)
        assert (await store.get(task_id, "inaki")).status == "running"

        res = await adapter.cancel(task_id, "inaki")
        await asyncio.sleep(0.05)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert res.outcome == "cancelled"
        assert row.status == "cancelled"
        assert task_id not in adapter._tasks and task_id not in adapter._handles
        dispatcher.dispatch.assert_not_called()

    async def test_discard_delivery_failed_return_result_stay_dismissed(self, store) -> None:
        """REQ-BGD-10 S1."""
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})
        dispatcher.dispatch = AsyncMock(side_effect=RuntimeError("provider caído"))
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(2.0)

        res = await adapter.cancel(task_id, "inaki")
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert res.outcome == "dismissed"
        assert res.result == f"[{task_id}] success: Saldo $5.420\n\ncuenta 1: 5420"
        assert res.error == "RuntimeError: provider caído"
        assert row.status == "dismissed"
        assert row.result == res.result  # el resultado sigue en la fila (inspect)
        assert adapter.snapshot_inflight("inaki") == []

    async def test_while_deliver_no_cancel_row_stay_delivering(self, store) -> None:
        """REQ-BGD-10 S2."""
        release = asyncio.Event()
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})

        async def slow(**_kw):
            await release.wait()
            return ""

        dispatcher.dispatch = AsyncMock(side_effect=slow)
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.1)

        res = await adapter.cancel(task_id, "inaki")
        row = await store.get(task_id, "inaki")
        release.set()
        await asyncio.sleep(0.1)
        final = await store.get(task_id, "inaki")
        await adapter.stop()

        assert res.outcome == "delivering"
        assert row.status == "delivering"
        assert final.status == "delivered"

    async def test_cancel_delivered_respond_finished_delivered(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)  # termina y se entrega

        res = await adapter.cancel(task_id, "inaki")
        await adapter.stop()

        assert (res.outcome, res.status, res.task_id) == ("finished", "delivered", task_id)

    async def test_cancel_two_times_no_change_nothing_second(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _slow_child()})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)
        await adapter.cancel(task_id, "inaki")

        second = await adapter.cancel(task_id, "inaki")
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert (second.outcome, second.status) == ("finished", "cancelled")
        assert row.status == "cancelled"

    async def test_id_other_caller_indistinguishable_one_nonexistent(self, store) -> None:
        """No se revela la existencia de la task ajena, ni siquiera si ya terminó."""
        adapter, _ = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        task_id = await _enqueue(adapter, caller="inaki")
        await asyncio.sleep(0.15)  # termina y queda delivered en el store

        other_one = await adapter.cancel(task_id, "anacleto")
        nonexistent = await adapter.cancel("bg-4242", "anacleto")
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivered"
        assert other_one.outcome == nonexistent.outcome == "not_found"
        assert other_one.status is None and other_one.result is None

    async def test_id_memory_no_is_dict_not_found_without_touching_store(
        self, tmp_path: Path
    ) -> None:
        broken = BrokenStore(tmp_path / "bg.db")
        adapter, _ = _build(store=broken)
        await adapter.start()

        res = await adapter.cancel("bg-m7", "inaki")
        await adapter.stop()

        assert res.outcome == "not_found"

    async def test_without_store_finished_not_found(self) -> None:
        adapter, _ = _build(store=None, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.1)

        res = await adapter.cancel(task_id, "inaki")
        await adapter.stop()

        assert res.outcome == "not_found"

    async def test_decision_mutation_dict_happen_before_first_await(self, store) -> None:
        """Con el store bloqueado en el UPDATE, el dict ya refleja la cancelación: nadie puede
        verla viva ni cancelarla dos veces en la ventana de la escritura."""
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _slow_child()})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)
        release = asyncio.Event()
        update_real = store.update

        async def blocked_update(task_id_, **fields):
            await release.wait()
            return await update_real(task_id_, **fields)

        store.update = blocked_update  # type: ignore[method-assign]
        pending = asyncio.create_task(adapter.cancel(task_id, "inaki"))
        await asyncio.sleep(0)  # un solo turno del loop: cancel corrió hasta su primer await

        visible = adapter.snapshot_inflight("inaki")
        handle = adapter._handles.get(task_id)
        release.set()
        res = await pending
        await adapter.stop()

        assert visible == []
        assert res.outcome == "cancelled"
        assert handle is None or handle.cancelled() or handle.cancelling() > 0
        dispatcher.dispatch.assert_not_called()


# ---------------------------------------------------------------------------
# 4.5 — stop() / barrido de arranque (REQ-BGD-8 S1, REQ-BGD-9, REQ-BGD-10)
# ---------------------------------------------------------------------------

_STOP_DETAIL = "the daemon stopped (reload or shutdown)"
_STARTUP_DETAIL = "found unfinished at startup (crash or kill)"
_DELIVERY_CUT_OFF = "delivery interrupted by a daemon stop; it may or may not have reached you"


def _new_row(
    *, caller: str = "inaki", target: str = "r", prompt: str = "investigá X", chat_id: str = "42"
):
    return BackgroundTask(
        id="",
        caller_agent_id=caller,
        target_agent_id=target,
        prompt=prompt,
        system_prompt=None,
        channel="telegram",
        chat_id=chat_id,
        max_iterations=5,
        timeout_seconds=30,
        started_at=datetime.now(timezone.utc),
        status="queued",
    )


async def _seed(store, status: str, **fields) -> str:
    """Una fila tal como la dejaría un daemon que murió sin ``stop()`` (SIGKILL)."""
    await store.open()
    task_id = await store.create(
        _new_row(
            **{k: fields.pop(k) for k in ("caller", "target", "prompt", "chat_id") if k in fields}
        )
    )
    extra = dict(fields)
    if status in ("running", "delivering"):
        extra.setdefault("run_started_at", datetime.now(timezone.utc))
    await store.update(task_id, status=status, **extra)
    return task_id


async def _stop_and_read(adapter, store, task_id: str, caller: str = "inaki"):
    await adapter.stop()
    await store.open()
    return await store.get(task_id, caller)


class TestStopMarksInterrupted:
    async def test_stop_mark_interrupted_dict_BEFORE_cancel_child(self, store) -> None:
        """REQ-BGD-8 S1: lo primero que ve el hijo cortado es que su task ya es ``interrupted``."""
        seen: dict = {}
        child = _one_shot()

        async def hung(**_kw):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                seen["estado"] = adapter._tasks[seen["id"]].status
                raise

        child.execute = AsyncMock(side_effect=hung)
        adapter, dispatcher = _build(store=store, one_shot_for={"r": child})
        await adapter.start()
        seen["id"] = await _enqueue(adapter)
        await asyncio.sleep(0.05)

        await adapter.stop()

        assert seen["estado"] == "interrupted"
        dispatcher.dispatch.assert_not_called()

    async def test_stop_leave_row_interrupted_without_warn_with_reason(self, store) -> None:
        """REQ-BGD-9 S1."""
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _slow_child()})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)

        row = await _stop_and_read(adapter, store, task_id)

        assert row.status == "interrupted"
        assert row.notified is False
        assert row.finished_at is not None and row.run_started_at is not None
        assert row.failure is not None
        assert (row.failure.kind, row.failure.detail) == ("interrupted", _STOP_DETAIL)
        assert row.result is None
        dispatcher.dispatch.assert_not_called()

    async def test_queued_stay_interrupted_say_never_started(self, store) -> None:
        """REQ-BGD-9 S2."""
        adapter, _ = _build(store=store, one_shot_for={"r": _slow_child()}, max_concurrent=1)
        await adapter.start()
        await _enqueue(adapter)
        queued = await _enqueue(adapter)
        await asyncio.sleep(0.05)

        row = await _stop_and_read(adapter, store, queued)

        assert row.status == "interrupted"
        assert row.notified is False
        assert row.run_started_at is None
        assert row.failure.last_step == ""  # type: ignore[union-attr]

    async def test_cut_keep_last_step_tool_flight(self, store) -> None:
        """REQ-BGP-6 también para una interrupción: ``shell_exec`` quedó a medias."""
        adapter, _ = _build(store=store, one_shot_for={"r": _real_child_hung_in_a_tool()})
        await adapter.start()
        task_id = await _enqueue(adapter)  # timeout de 30 s: el que corta es stop()
        await asyncio.sleep(0.15)

        row = await _stop_and_read(adapter, store, task_id)

        assert row.failure.in_flight_tool.name == "shell_exec"  # type: ignore[union-attr]
        assert row.failure.not_started_tools == ["write_file"]  # type: ignore[union-attr]
        assert row.failure.last_step == "called shell_exec, write_file"  # type: ignore[union-attr]
        assert row.iterations_used == 1

    async def test_task_delivering_move_delivery_failed_keeping_result(self, store) -> None:
        """REQ-BGD-10 S1: no se re-dispatcha sola (duplicaría el turno del padre)."""
        entering = asyncio.Event()
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})

        async def hung_dispatch(**_kw):
            entering.set()
            await asyncio.sleep(10)

        dispatcher.dispatch = AsyncMock(side_effect=hung_dispatch)
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.wait_for(entering.wait(), timeout=2)

        row = await _stop_and_read(adapter, store, task_id)

        assert row.status == "delivery_failed"
        assert row.result == f"[{task_id}] success: Saldo $5.420\n\ncuenta 1: 5420"
        assert row.error == _DELIVERY_CUT_OFF
        assert row.notified is False
        assert dispatcher.dispatch.await_count == 1

    async def test_finished_no_touched(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)

        row = await _stop_and_read(adapter, store, task_id)

        assert row.status == "delivered"
        assert row.notified is True and row.failure is None

    async def test_stop_close_store(self, store) -> None:
        adapter, _ = _build(store=store)
        await adapter.start()

        await adapter.stop()

        assert store._db is None


class TestStartupSweep:
    """``start()`` levanta lo que dejó un daemon que murió sin ``stop()`` (crash, SIGKILL)."""

    async def test_running_queued_orphaned_move_interrupted(self, store) -> None:
        running = await _seed(store, "running")
        queued = await _seed(store, "queued")
        adapter, dispatcher = _build(store=store)

        await adapter.start()
        a, b = await store.get(running, "inaki"), await store.get(queued, "inaki")
        await adapter.stop()

        for row in (a, b):
            assert row.status == "interrupted"
            assert row.notified is False
            assert row.failure.kind == "interrupted"  # type: ignore[union-attr]
            assert row.failure.detail == _STARTUP_DETAIL  # type: ignore[union-attr]
            assert row.finished_at is not None
        dispatcher.dispatch.assert_not_called()

    async def test_sweep_recover_last_step_transcript_persisted(self, store) -> None:
        """REQ-BGP-2 S1 + REQ-BGP-6: tras el SIGKILL, los pasos ya escritos cuentan."""
        task_id = await _seed(store, "running")
        rec = store.transcript(task_id)
        await rec.record(Message(role=Role.USER, content="tarea"))
        await rec.record(
            Message(
                role=Role.ASSISTANT,
                content="",
                tool_calls=[{"id": "c1", "function": {"name": "web_fetch", "arguments": "{}"}}],
            )
        )
        adapter, _ = _build(store=store)

        await adapter.start()
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.failure.last_step == "called web_fetch"  # type: ignore[union-attr]
        assert row.failure.in_flight_tool.name == "web_fetch"  # type: ignore[union-attr]
        assert row.iterations_used == 1

    async def test_delivering_orphaned_move_delivery_failed_with_result(self, store) -> None:
        task_id = await _seed(store, "delivering", result="[bg-x] success: listo")
        adapter, dispatcher = _build(store=store)

        await adapter.start()
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivery_failed"
        assert row.result == "[bg-x] success: listo"
        assert row.error == _DELIVERY_CUT_OFF
        assert row.notified is False
        dispatcher.dispatch.assert_not_called()  # no se re-dispatcha sola

    async def test_delivery_failed_swept_discard_with_cancel_return_result(self, store) -> None:
        """REQ-BGD-10 S1: el padre recupera el resultado con ``cancel`` → ``dismissed``."""
        task_id = await _seed(store, "delivering", result="[bg-x] success: listo")
        adapter, _ = _build(store=store)
        await adapter.start()

        res = await adapter.cancel(task_id, "inaki")
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert res.outcome == "dismissed"
        assert res.result == "[bg-x] success: listo"
        assert res.error == _DELIVERY_CUT_OFF
        assert row.status == "dismissed"

    async def test_swept_stay_visible_for_parent_after_startup(self, store) -> None:
        interrupted = await _seed(store, "running")
        delivery = await _seed(store, "delivering", result="[bg-x] ok")
        other_one = await _seed(store, "running", caller="otro")
        adapter, _ = _build(store=store)

        await adapter.start()
        views = {v.id: v.status for v in adapter.snapshot_inflight("inaki")}
        foreign_ones = {v.id: v.status for v in adapter.snapshot_inflight("otro")}
        await adapter.stop()

        assert views == {interrupted: "interrupted", delivery: "delivery_failed"}
        assert foreign_ones == {other_one: "interrupted"}

    async def test_terminal_warned_no_appear_snapshot(self, store) -> None:
        """REQ-BGD-9: solo viaja al prompt lo que sigue siendo asunto pendiente del padre."""
        await _seed(store, "delivered", finished_at=datetime.now(timezone.utc))
        await _seed(store, "cancelled", finished_at=datetime.now(timezone.utc))
        await _seed(store, "dismissed", finished_at=datetime.now(timezone.utc))
        await _seed(store, "interrupted", notified=True)
        pending = await _seed(store, "interrupted", notified=False)
        adapter, _ = _build(store=store)

        await adapter.start()
        views = [v.id for v in adapter.snapshot_inflight("inaki")]
        await adapter.stop()

        assert views == [pending]

    async def test_second_startup_no_return_sweep_interrupted(self, store) -> None:
        task_id = await _seed(store, "running")
        first, _ = _build(store=store)
        await first.start()
        before = await store.get(task_id, "inaki")
        await first.stop()
        await store.open()

        second, _ = _build(store=store)
        await second.start()
        after = await store.get(task_id, "inaki")
        await second.stop()

        assert after.status == "interrupted"
        assert after.failure == before.failure  # no se reescribió con otro motivo/fecha
        assert after.finished_at == before.finished_at

    async def test_finished_no_swept(self, store) -> None:
        delivered = await _seed(
            store, "delivered", result="[bg-x] ok", finished_at=datetime.now(timezone.utc)
        )
        adapter, _ = _build(store=store)

        await adapter.start()
        row = await store.get(delivered, "inaki")
        await adapter.stop()

        assert row.status == "delivered" and row.notified is True

    async def test_if_sweep_fail_log_error_startup_continue(self, tmp_path: Path, caplog) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("list_by_status",))
        adapter, dispatcher = _build(store=broken, one_shot_for={"r": _one_shot(_JSON_OK)})

        await adapter.start()
        await _enqueue(adapter)
        await asyncio.sleep(0.15)
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()  # la cola arrancó y entregó igual
        errors = [r.getMessage() for r in _errors(caplog)]
        assert any(_CAPACITY in e and "barrido" in e for e in errors)

    async def test_parent_can_discard_interrupted_with_cancel(self, store) -> None:
        """REQ-BGD-9: queda visible hasta que se avisa o la descarta con cancel."""
        task_id = await _seed(store, "running")
        adapter, _ = _build(store=store)
        await adapter.start()

        res = await adapter.cancel(task_id, "inaki")
        row = await store.get(task_id, "inaki")
        visible = adapter.snapshot_inflight("inaki")
        await adapter.stop()

        assert (res.outcome, res.status, res.result) == ("dismissed", "interrupted", None)
        assert row.status == "dismissed" and row.notified is True
        assert visible == []


# ---------------------------------------------------------------------------
# 4.11 — poda de workdirs y barrido de huérfanos en start() (REQ-BGW-6/7/8)
# ---------------------------------------------------------------------------

_OLD = datetime.now(timezone.utc) - timedelta(days=30)


async def _seed_with_workdir(store, workdir: str | None, status: str = "delivered", **extra):
    """Fila terminada hace 30 días (le toca la poda) que referencia ``workdir``."""
    await store.open()
    row = _new_row()
    row.workdir = workdir
    task_id = await store.create(row)
    await store.update(task_id, status=status, finished_at=_OLD, **extra)
    return task_id


class TestPruneAndSweepOfWorkdirs:
    async def test_prunes_delete_row_AFTER_directory(self, store, root: Path) -> None:
        """REQ-BGW-6 S1: un crash entre ambos deja un dir sin fila (lo barre el arranque),
        nunca una fila apuntando a nada."""
        manager = _manager(root)
        path = _create(manager)
        task_id = await _seed_with_workdir(store, str(path))
        (path / "informe.md").write_text("resultado")
        order: list[str] = []
        prune_real, real_delete = store.prune, manager.delete

        async def spied_prune(now):
            res = await prune_real(now)
            order.append("prune")
            return res

        def spied_delete(tid, r):
            order.append("borrar")
            real_delete(tid, r)

        store.prune = spied_prune  # type: ignore[method-assign]
        manager.delete = spied_delete  # type: ignore[method-assign]
        adapter, _ = _build(store=store, workdirs=manager)

        await adapter.start()
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert order == ["prune", "borrar"]
        assert row is None
        assert not path.exists()

    async def test_path_no_move_gate_prunes_without_delete_directory(
        self, store, root: Path, caplog
    ) -> None:
        """REQ-BGW-6 S2: la fila cae, ``/…/notas`` queda intacto y el ERROR nombra la ruta."""
        caplog.set_level(logging.ERROR)
        notes = root / "notas"
        notes.mkdir()
        (notes / "mio.txt").write_text("no me borres")
        task_id = await _seed_with_workdir(store, str(notes))
        adapter, _ = _build(store=store, workdirs=_manager(root))

        await adapter.start()
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row is None
        assert (notes / "mio.txt").read_text() == "no me borres"
        assert any(
            str(notes) in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records
        )

    async def test_directory_without_row_swept_one_referenced_no(self, store, root: Path) -> None:
        """REQ-BGW-7 S1: el crash entre borrar la fila y el rmtree se cura en el arranque."""
        manager = _manager(root)
        orphan = _create(manager)
        alive = _create(manager)
        await store.open()
        row = _new_row()
        row.workdir = str(alive)
        await store.create(row)  # queued, reciente: ni se poda ni se barre su dir
        adapter, _ = _build(store=store, workdirs=manager)

        await adapter.start()
        await adapter.stop()

        assert not orphan.exists()
        assert alive.is_dir()

    async def test_no_matches_pattern_no_touch(self, store, root: Path) -> None:
        """REQ-BGW-7 S2."""
        mine = root / "dwss" / "mis-notas"
        mine.mkdir(parents=True)
        (mine / "x.txt").write_text("mio")
        adapter, _ = _build(store=store, workdirs=_manager(root))

        await adapter.start()
        await adapter.stop()

        assert (mine / "x.txt").read_text() == "mio"

    async def test_directory_creation_no_swept(self, store, root: Path) -> None:
        manager = _manager(root)
        just_created = _create(manager)
        adapter, _ = _build(store=store, workdirs=manager)
        adapter._being_created.add(str(just_created))  # su fila todavía no existe

        await adapter.start()
        await adapter.stop()

        assert just_created.is_dir()

    async def test_prunes_delete_location_original_workspace_have_changed(
        self, store, tmp_path: Path
    ) -> None:
        """REQ-BGW-8 S1/S2: la fila guarda la ruta ABSOLUTA; el barrido solo mira la raíz actual."""
        w1, w2 = tmp_path / "w1", tmp_path / "w2"
        w1.mkdir()
        w2.mkdir()
        old = WorkdirManager(workspaces={"inaki": w1}, with_workdir=["inaki"])
        prunable = _create(old)
        orphan_in_w1 = _create(old)  # sin fila, bajo la raíz VIEJA
        task_id = await _seed_with_workdir(store, str(prunable))
        new_value = WorkdirManager(workspaces={"inaki": w2}, with_workdir=["inaki"])
        adapter, _ = _build(store=store, workdirs=new_value)

        await adapter.start()
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row is None
        assert not prunable.exists()  # se borró en W1 aunque el caller ya use W2
        assert orphan_in_w1.is_dir()  # riesgo aceptado: W1 ya no es una raíz conocida

    async def test_with_store_down_no_delete_nothing_log(
        self, tmp_path: Path, root: Path, caplog
    ) -> None:
        """REQ-BGW-7 S3: sin store no se sabe qué está referenciado → no se barre."""
        caplog.set_level(logging.WARNING, logger=_LOGGER)
        manager = _manager(root)
        no_row = _create(manager)
        adapter, _ = _build(store=BrokenStore(tmp_path / "bg.db", fail=("open",)), workdirs=manager)

        await adapter.start()
        await adapter.stop()

        assert no_row.is_dir()
        assert any("no se barren workdirs huérfanos" in r.getMessage() for r in caplog.records)

    async def test_without_store_injected_also_not_swept(self, root: Path, caplog) -> None:
        caplog.set_level(logging.WARNING, logger=_LOGGER)
        manager = _manager(root)
        no_row = _create(manager)
        adapter, _ = _build(store=None, workdirs=manager)

        await adapter.start()
        await adapter.stop()

        assert no_row.is_dir()
        assert any("no se barren workdirs huérfanos" in r.getMessage() for r in caplog.records)

    async def test_without_manager_no_there_is_nothing_sweep_nor_warn(self, store, caplog) -> None:
        caplog.set_level(logging.WARNING, logger=_LOGGER)
        adapter, _ = _build(store=store, workdirs=None)

        await adapter.start()
        await adapter.stop()

        assert not [r for r in caplog.records if "workdirs" in r.getMessage()]

    async def test_failure_prunes_or_deleted_never_break_startup(
        self, tmp_path: Path, root: Path, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("prune",))
        manager = _manager(root)
        orphan = _create(manager)
        adapter, dispatcher = _build(
            store=broken, one_shot_for={"r": _one_shot(_JSON_OK)}, workdirs=manager
        )

        await adapter.start()
        await _enqueue(adapter)
        await asyncio.sleep(0.15)
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()  # la cola arrancó y entregó igual
        assert any(_CAPACITY in r.getMessage() and "poda" in r.getMessage() for r in caplog.records)
        assert not orphan.exists()  # el barrido corrió aunque la poda falló

    async def test_if_sweep_blow_up_startup_continue(
        self, store, root: Path, monkeypatch, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        manager = _manager(root)

        def blows_up(*_a, **_k):
            raise RuntimeError("fs roto")

        manager.sweep = blows_up  # type: ignore[method-assign]
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _one_shot(_JSON_OK)}, workdirs=manager
        )

        await adapter.start()
        await _enqueue(adapter)
        await asyncio.sleep(0.15)
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()
        assert any("barrido de workdirs" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 4.7 — aviso único tras el arranque (REQ-BGD-9/11)
# ---------------------------------------------------------------------------


async def _wait_for_warning(adapter) -> None:
    """Espera a que termine la tarea de aviso (la que programa ``schedule_post_startup_warnings``)."""
    task = adapter._warning_task
    assert task is not None, "no se programó ningún aviso"
    await asyncio.wait_for(asyncio.shield(task), timeout=5)


async def _warn(adapter) -> None:
    adapter.schedule_post_startup_warnings()
    await _wait_for_warning(adapter)


class TestPostStartupWarning:
    async def test_schedule_return_immediately_without_wait_dispatch(self, store) -> None:
        await _seed(store, "running")
        release = asyncio.Event()
        dispatcher = MagicMock()

        async def slow(**_kw):
            await release.wait()
            return ""

        dispatcher.dispatch = AsyncMock(side_effect=slow)
        adapter, _ = _build(store=store, dispatcher=dispatcher)
        await adapter.start()

        adapter.schedule_post_startup_warnings()  # sync: no bloquea el arranque
        await asyncio.sleep(0.05)
        assert adapter._warning_task is not None
        still_running = not adapter._warning_task.done()
        release.set()
        await _wait_for_warning(adapter)
        await adapter.stop()

        assert still_running

    async def test_only_dispatch_per_conversation_with_all_interrupted(self, store) -> None:
        one = await _seed(store, "running", prompt="tarea uno")
        dos = await _seed(store, "queued", prompt="tarea dos")
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        await _warn(adapter)
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()
        kw = dispatcher.dispatch.await_args.kwargs
        assert kw["agent_id"] == "inaki"
        assert (kw["channel"], kw["chat_id"]) == ("telegram", "42")
        assert one in kw["prompt"] and dos in kw["prompt"]
        assert "interrupted" in kw["prompt"]

    async def test_warning_no_route_per_text(self, store) -> None:
        """El aviso del sistema tampoco es intención del usuario: no se embebe."""
        await _seed(store, "running")
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        await _warn(adapter)
        await adapter.stop()

        assert dispatcher.dispatch.await_args.kwargs["skip_routing"] is True

    async def test_conversation_different_receive_own_warning(self, store) -> None:
        await _seed(store, "running", chat_id="42")
        await _seed(store, "running", chat_id="77")
        await _seed(store, "running", caller="otro", chat_id="42")
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        await _warn(adapter)
        await adapter.stop()

        targets = {
            (c.kwargs["agent_id"], c.kwargs["chat_id"]) for c in dispatcher.dispatch.await_args_list
        }
        assert targets == {("inaki", "42"), ("inaki", "77"), ("otro", "42")}

    async def test_deliveries_swept_go_other_line_recovered_with_cancel(self, store) -> None:
        interrupted = await _seed(store, "running")
        delivery = await _seed(store, "delivering", result="[bg-x] ok")
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        await _warn(adapter)
        await adapter.stop()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert interrupted in prompt and delivery in prompt
        assert "result not delivered" in prompt
        assert f"background_tasks(action=cancel, task_id={delivery})" in prompt

    async def test_deliveries_failed_runtime_no_again_warn(self, store) -> None:
        """Una ``delivery_failed`` normal (notified=True) ya se la ve en el prompt: no es aviso."""
        await _seed(store, "delivery_failed", result="[bg-x] ok")
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        adapter.schedule_post_startup_warnings()
        await asyncio.sleep(0.05)
        await adapter.stop()

        dispatcher.dispatch.assert_not_awaited()

    async def test_without_nothing_pending_no_send_nothing(self, store) -> None:
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        adapter.schedule_post_startup_warnings()
        await asyncio.sleep(0.05)
        await adapter.stop()

        dispatcher.dispatch.assert_not_awaited()

    async def test_notified_mark_only_after_dispatch_successful_no_repeated(self, store) -> None:
        task_id = await _seed(store, "running")
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        await _warn(adapter)
        row = await store.get(task_id, "inaki")
        visible = adapter.snapshot_inflight("inaki")
        await adapter.stop()
        other, dispatcher2 = _build(store=store)
        await other.start()
        other.schedule_post_startup_warnings()
        await asyncio.sleep(0.05)
        await other.stop()

        assert row.notified is True
        assert visible == []  # avisada: deja de ser asunto pendiente
        dispatcher2.dispatch.assert_not_awaited()  # ni en el siguiente arranque

    async def test_mark_arrives_BEFORE_deliver_reply_channel(self, store) -> None:
        task_id = await _seed(store, "running")
        sender = MagicMock()
        sender.is_conversational.return_value = True
        sender.build_intermediate_sink.return_value = None
        view: dict = {}

        async def send(*_a, **_k):
            view["notified"] = (await store.get(task_id, "inaki")).notified

        sender.send_message = AsyncMock(side_effect=send)
        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(return_value="avisé al usuario")
        adapter = BackgroundDelegationQueueAdapter(
            dispatcher=dispatcher,
            one_shot_resolver=lambda c, t: None,
            max_concurrent=1,
            store=store,
            result_sender=sender,
        )
        await adapter.start()

        await _warn(adapter)
        await adapter.stop()

        assert view == {"notified": True}

    async def test_if_dispatch_fail_no_mark_retry_next_startup(
        self, store, monkeypatch, caplog
    ) -> None:
        caplog.set_level(logging.WARNING, logger=_LOGGER)
        monkeypatch.setattr("inaki.agents.delegation.background_queue._DISPATCH_RETRY_DELAY", 0)
        task_id = await _seed(store, "running")
        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(side_effect=RuntimeError("provider caído"))
        adapter, _ = _build(store=store, dispatcher=dispatcher)
        await adapter.start()

        await _warn(adapter)
        row = await store.get(task_id, "inaki")
        visible = adapter.snapshot_inflight("inaki")
        await adapter.stop()

        assert dispatcher.dispatch.await_count == 3
        assert row.notified is False
        assert [v.id for v in visible] == [task_id]  # sigue visible para el padre
        assert any("no se pudo avisar" in r.getMessage() for r in caplog.records)

    async def test_agent_no_exist_cut_without_retries(self, store, caplog) -> None:
        caplog.set_level(logging.WARNING, logger=_LOGGER)
        task_id = await _seed(store, "running", caller="borrado")
        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(side_effect=AgentNotFoundError("borrado"))
        adapter, _ = _build(store=store, dispatcher=dispatcher)
        await adapter.start()

        await _warn(adapter)
        row = await store.get(task_id, "borrado")
        await adapter.stop()

        assert dispatcher.dispatch.await_count == 1
        assert row.notified is False
        assert any("borrado" in r.getMessage() for r in caplog.records)

    async def test_failure_dispatch_conversation_no_block_others(self, store, monkeypatch) -> None:
        monkeypatch.setattr("inaki.agents.delegation.background_queue._DISPATCH_RETRY_DELAY", 0)
        bad = await _seed(store, "running", chat_id="1")
        good = await _seed(store, "running", chat_id="2")
        dispatcher = MagicMock()

        async def per_chat_kind(**kw):
            if kw["chat_id"] == "1":
                raise RuntimeError("x")
            return ""

        dispatcher.dispatch = AsyncMock(side_effect=per_chat_kind)
        adapter, _ = _build(store=store, dispatcher=dispatcher)
        await adapter.start()

        await _warn(adapter)
        bad_f = await store.get(bad, "inaki")
        f_good = await store.get(good, "inaki")
        await adapter.stop()

        assert (bad_f.notified, f_good.notified) == (False, True)

    async def test_if_marking_notified_fail_log_capability_lost(
        self, tmp_path: Path, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("mark_notified",))
        await _seed(broken, "running")
        adapter, dispatcher = _build(store=broken)
        await adapter.start()

        await _warn(adapter)
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()
        assert any(_CAPACITY in r.getMessage() for r in caplog.records)

    async def test_stop_cut_warning_flight(self, store) -> None:
        await _seed(store, "running")
        dispatcher = MagicMock()

        async def eternal(**_k):
            await asyncio.sleep(60)

        dispatcher.dispatch = AsyncMock(side_effect=eternal)
        adapter, _ = _build(store=store, dispatcher=dispatcher)
        await adapter.start()
        adapter.schedule_post_startup_warnings()
        await asyncio.sleep(0.05)
        task = adapter._warning_task
        assert task is not None

        await asyncio.wait_for(adapter.stop(), timeout=5)

        assert task.done()

    async def test_without_store_no_there_is_nothing_warn(self) -> None:
        adapter, dispatcher = _build(store=None)
        await adapter.start()

        adapter.schedule_post_startup_warnings()
        await asyncio.sleep(0.05)
        await adapter.stop()

        dispatcher.dispatch.assert_not_awaited()

    async def test_schedule_two_times_no_duplicates_warning(self, store) -> None:
        await _seed(store, "running")
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        adapter.schedule_post_startup_warnings()
        adapter.schedule_post_startup_warnings()
        await _wait_for_warning(adapter)
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()


def _build_with_sender(
    store, *, conversational=lambda channel, agent: True
) -> tuple[BackgroundDelegationQueueAdapter, MagicMock]:
    """Cola con un ``result_sender`` que decide qué scopes son un canal conversacional vivo."""
    sender = MagicMock()
    sender.is_conversational.side_effect = conversational
    sender.build_intermediate_sink.return_value = None
    sender.send_message = AsyncMock()
    dispatcher = MagicMock()
    dispatcher.dispatch = AsyncMock(return_value="")
    adapter = BackgroundDelegationQueueAdapter(
        dispatcher=dispatcher,
        one_shot_resolver=lambda c, t: None,
        max_concurrent=1,
        store=store,
        result_sender=sender,
    )
    return adapter, dispatcher


class TestWarningWithoutChannelToWarn:
    """REQ-BGD-11 S4: un scope sin canal conversacional no recibe un turno de aviso.

    Ese turno caería en un historial huérfano y nadie lo leería: la task se queda visible en
    la sección in-flight del padre hasta que la descarte con ``cancel`` o la retención la
    pode, sin marcarla ``notified``.
    """

    async def test_scope_empty_no_fire_turn_task_stay_visible(self, store, caplog) -> None:
        caplog.set_level(logging.INFO, logger=_LOGGER)
        task_id = await _seed(store, "running", chat_id="")
        adapter, dispatcher = _build_with_sender(store)
        await adapter.start()

        await _warn(adapter)
        row = await store.get(task_id, "inaki")
        visible = adapter.snapshot_inflight("inaki")
        await adapter.stop()

        dispatcher.dispatch.assert_not_awaited()
        assert row.notified is False
        assert [v.id for v in visible] == [task_id]
        assert [v.status for v in visible] == ["interrupted"]
        info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert any(task_id in m and "in-flight" in m for m in info)

    async def test_channel_no_conversational_for_that_caller_also_not_fire_turn(
        self, store
    ) -> None:
        task_id = await _seed(store, "running", caller="otro")
        adapter, dispatcher = _build_with_sender(
            store, conversational=lambda channel, agent: agent != "otro"
        )
        await adapter.start()

        await _warn(adapter)
        row = await store.get(task_id, "otro")
        visible = adapter.snapshot_inflight("otro")
        await adapter.stop()

        dispatcher.dispatch.assert_not_awaited()
        assert row.notified is False
        assert [v.id for v in visible] == [task_id]

    async def test_with_scopes_mixed_only_warned_conversational(self, store) -> None:
        no_channel = await _seed(store, "running", chat_id="")
        with_channel = await _seed(store, "running", chat_id="42")
        adapter, dispatcher = _build_with_sender(store)
        await adapter.start()

        await _warn(adapter)
        f_without = await store.get(no_channel, "inaki")
        f_with = await store.get(with_channel, "inaki")
        visible = {v.id for v in adapter.snapshot_inflight("inaki")}
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()
        kw = dispatcher.dispatch.await_args.kwargs
        assert kw["chat_id"] == "42"
        assert with_channel in kw["prompt"] and no_channel not in kw["prompt"]
        assert (f_without.notified, f_with.notified) == (False, True)
        assert visible == {no_channel}  # la avisada sale; la que no tenía a quién, queda

    async def test_deliver_swept_without_channel_also_not_warned_stay_cancellable(
        self, store
    ) -> None:
        task_id = await _seed(store, "delivering", chat_id="", result="[bg-x] ok")
        adapter, dispatcher = _build_with_sender(store)
        await adapter.start()

        await _warn(adapter)
        row = await store.get(task_id, "inaki")
        visible = [v.id for v in adapter.snapshot_inflight("inaki")]
        output = await adapter.cancel(task_id, "inaki")
        await adapter.stop()

        dispatcher.dispatch.assert_not_awaited()
        assert row.status == "delivery_failed" and row.notified is False
        assert visible == [task_id]
        assert output.outcome == "dismissed" and output.result == "[bg-x] ok"

    async def test_parent_discard_interrupted_without_warning_with_cancel(self, store) -> None:
        task_id = await _seed(store, "running", chat_id="")
        adapter, _ = _build_with_sender(store)
        await adapter.start()
        await _warn(adapter)

        output = await adapter.cancel(task_id, "inaki")
        visible = adapter.snapshot_inflight("inaki")
        await adapter.stop()

        assert output.outcome == "dismissed" and output.status == "interrupted"
        assert visible == []


class TestPruneBeforeRehydrate:
    """Design D8: podar → rehidratar. Lo podado no puede reaparecer en el dict."""

    async def test_interrupted_without_warn_more_14_days_prunes_no_rehydrate(self, store) -> None:
        old = await _seed(
            store,
            "interrupted",
            finished_at=datetime.now(timezone.utc) - timedelta(days=20),
            notified=False,
        )
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        visible = adapter.snapshot_inflight("inaki")
        en_dict = old in adapter._tasks
        adapter.schedule_post_startup_warnings()
        await _wait_for_warning(adapter)
        row = await store.get(old, "inaki")
        await adapter.stop()

        assert row is None
        assert visible == [] and en_dict is False
        dispatcher.dispatch.assert_not_awaited()


class TestLifecycleSafetyNet:
    """Clase ``bg-stuck-task``: una excepción inesperada fuera del try del hijo no deja a la
    task en ``running``/``delivering`` para siempre ni mata al consumer."""

    @staticmethod
    def _with_sender_that_fails_once(store):
        sender = MagicMock()
        sender.is_conversational.return_value = True
        sender.build_intermediate_sink.side_effect = [RuntimeError("sink roto"), None, None]
        sender.send_message = AsyncMock()
        return sender

    @staticmethod
    def _queue(store, sender, dispatcher):
        return BackgroundDelegationQueueAdapter(
            dispatcher=dispatcher,
            one_shot_resolver=lambda c, t: _one_shot(_JSON_OK),
            max_concurrent=1,
            store=store,
            result_sender=sender,
        )

    @staticmethod
    async def _wait_until_finished(adapter, task_id: str) -> None:
        handle = adapter._handles.get(task_id)
        if handle is not None:
            await asyncio.wait_for(asyncio.shield(handle), timeout=5)

    async def test_if_fail_sink_after_persisting_result_stay_delivery_failed(
        self, store, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        ready = asyncio.Event()

        async def dispatch(**_kw):
            ready.set()
            return ""

        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(side_effect=dispatch)
        adapter = self._queue(store, self._with_sender_that_fails_once(store), dispatcher)
        await adapter.start()

        first = await _enqueue(adapter)
        second = await _enqueue(adapter)
        await asyncio.wait_for(ready.wait(), timeout=5)
        await self._wait_until_finished(adapter, second)
        f1 = await store.get(first, "inaki")
        f2 = await store.get(second, "inaki")
        alive = first in adapter._tasks
        await adapter.stop()

        # La primera: resultado conservado + error honesto, recuperable con cancel.
        assert f1.status == "delivery_failed"
        assert "Saldo $5.420" in (f1.result or "")
        assert "RuntimeError: sink roto" in (f1.error or "")
        assert alive is True
        # El consumer siguió: la segunda se entregó (y el dispatch no se tocó para la primera).
        assert f2.status == "delivered"
        dispatcher.dispatch.assert_awaited_once()
        logged = [r for r in caplog.records if r.levelno == logging.ERROR and r.exc_info]
        assert any(first in r.getMessage() for r in logged)

    async def test_if_fail_step_later_child_parent_receive_failure_internal(
        self, store, monkeypatch
    ) -> None:
        """Sin resultado todavía (``running``): el reporte interno se persiste y se entrega,
        igual que cualquier otro fallo del hijo; la task no queda atascada."""
        import inaki.agents.delegation.background_queue as modulo

        real = modulo.render_result
        calls = {"n": 0}

        def broken_render(task_id, raw, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("render roto")
            return real(task_id, raw, **kw)

        monkeypatch.setattr(modulo, "render_result", broken_render)
        prompts: list[str] = []
        ready = asyncio.Event()

        async def dispatch(**kw):
            prompts.append(kw["prompt"])
            if len(prompts) == 2:
                ready.set()
            return ""

        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(side_effect=dispatch)
        adapter, _ = _build(
            store=store, one_shot_for={"r": _one_shot(_JSON_OK)}, dispatcher=dispatcher
        )
        await adapter.start()

        first = await _enqueue(adapter)
        second = await _enqueue(adapter)
        await asyncio.wait_for(ready.wait(), timeout=5)
        await self._wait_until_finished(adapter, second)
        f1 = await store.get(first, "inaki")
        f2 = await store.get(second, "inaki")
        await adapter.stop()

        assert f1.status == "delivered"
        assert f1.failure is not None and f1.failure.kind == "exception"
        assert f1.result == prompts[0]
        assert prompts[0].startswith(f"[{first}] failed (exception)")
        assert "ValueError: render roto" in prompts[0]
        assert f2.status == "delivered" and prompts[1].startswith(f"[{second}] success")

    async def test_if_blow_up_deliver_failure_internal_stay_delivery_failed(
        self, store, monkeypatch
    ) -> None:
        import inaki.agents.delegation.background_queue as modulo

        def broken_render(task_id, raw, **kw):
            raise ValueError("render roto")

        monkeypatch.setattr(modulo, "render_result", broken_render)
        sender = MagicMock()
        sender.is_conversational.return_value = True
        sender.build_intermediate_sink.side_effect = RuntimeError("sink roto")
        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(return_value="")
        adapter = self._queue(store, sender, dispatcher)
        await adapter.start()

        task_id = await _enqueue(adapter)
        await asyncio.wait_for(asyncio.shield(await self._handle(adapter, task_id)), timeout=5)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivery_failed"
        assert row.result is not None and "failed (exception)" in row.result
        assert "RuntimeError: sink roto" in (row.error or "")
        dispatcher.dispatch.assert_not_awaited()

    @staticmethod
    async def _handle(adapter, task_id: str) -> asyncio.Task:
        """El handle de la task, apenas el consumer lo crea (sin sleeps fijos)."""
        for _ in range(500):
            handle = adapter._handles.get(task_id)
            if handle is not None:
                return handle
            await asyncio.sleep(0)
        raise AssertionError(f"el consumer nunca lanzó {task_id}")

    async def test_cancel_task_progress_stay_cutting_cleanly(self, store) -> None:
        """La red de seguridad no atrapa ``CancelledError``: cancel/stop conservan su semántica."""
        started = asyncio.Event()
        child = _one_shot()

        async def eternal(**_kw):
            started.set()
            await asyncio.sleep(60)

        child.execute = AsyncMock(side_effect=eternal)
        adapter, dispatcher = _build(store=store, one_shot_for={"r": child})
        await adapter.start()

        task_id = await _enqueue(adapter)
        await asyncio.wait_for(started.wait(), timeout=5)
        output = await adapter.cancel(task_id, "inaki")
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert output.outcome == "cancelled"
        assert row.status == "cancelled"
        dispatcher.dispatch.assert_not_awaited()


class TestIncompleteTranscript:
    async def test_expose_if_transcript_task_ends_up_cut(self, tmp_path: Path) -> None:
        """Seam para ``inspect`` (F5): el flag vive en el recorder, que no sobrevive al hijo."""
        broken = BrokenStore(tmp_path / "bg.db")
        adapter, _ = _build(store=broken, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        adapter._recorder_of = lambda task: _CutRecorder()  # type: ignore[method-assign]

        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)
        incomplete = adapter.incomplete_transcript(task_id)
        await adapter.stop()

        assert incomplete is True

    async def test_task_normal_no_is_incomplete(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()

        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)
        incomplete = adapter.incomplete_transcript(task_id)
        await adapter.stop()

        assert incomplete is False


class _CutRecorder(NullDelegationTranscript):
    incomplete = True


# ---------------------------------------------------------------------------
# 5.1 — inspect en la cola (REQ-BGI-1 / REQ-BGI-2 / REQ-BGI-4) y transcript incompleto persistido
# ---------------------------------------------------------------------------


def _child_that_records(steps: int, *, retain: asyncio.Event | None = None) -> MagicMock:
    """Hijo que deja ``pasos`` mensajes en su recorder y, si se le pide, se queda esperando."""
    child = _one_shot()

    async def runs(**kw):
        rec = kw["recorder"]
        await rec.record(Message(role=Role.USER, content=kw["task"]))
        for i in range(1, steps):
            await rec.record(Message(role=Role.ASSISTANT, content=f"paso {i}"))
        if retain is not None:
            await retain.wait()
        return _JSON_OK

    child.execute = AsyncMock(side_effect=runs)
    return child


class TestInspectInQueue:
    async def test_task_delivered_return_state_last_steps(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_records(5)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)

        insp = await adapter.inspect(task_id, "inaki", last_n=3)
        await adapter.stop()

        assert insp is not None
        assert insp.persisted is True
        assert insp.task.id == task_id
        assert insp.task.status == "delivered"
        assert insp.messages_total == 5
        assert [m.seq for m in insp.messages] == [3, 4, 5]
        assert insp.transcript_incomplete is False

    async def test_task_running_show_steps_done_so_far_now(self, store) -> None:
        """REQ-BGI-1 S2."""
        retain = asyncio.Event()
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_records(3, retain=retain)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.1)

        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        retain.set()
        await adapter.stop()

        assert insp is not None
        assert insp.task.status == "running"
        assert insp.messages_total == 3
        assert [m.role for m in insp.messages] == [Role.USER, Role.ASSISTANT, Role.ASSISTANT]

    async def test_task_cancelled_tail_no_have_steps(self, store) -> None:
        """REQ-BGI-1 S4."""
        adapter, _ = _build(store=store, one_shot_for={"r": _slow_child()}, max_concurrent=1)
        await adapter.start()
        await _enqueue(adapter)
        second = await _enqueue(adapter)
        await asyncio.sleep(0.05)
        await adapter.cancel(second, "inaki")

        insp = await adapter.inspect(second, "inaki", last_n=10)
        await adapter.stop()

        assert insp is not None
        assert insp.task.status == "cancelled"
        assert insp.messages == []
        assert insp.messages_total == 0
        assert insp.persisted is True

    async def test_result_failure_task_finished_travel_inspection(self, store) -> None:
        """REQ-BGI-1 S1: lo que explica POR QUÉ terminó así está en la task inspeccionada."""
        child = _one_shot()
        child.execute = AsyncMock(side_effect=TimeoutError(""))
        adapter, _ = _build(store=store, one_shot_for={"r": child})
        task_id = await _run(adapter)

        await adapter.start()
        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        await adapter.stop()

        assert insp is not None
        assert insp.task.failure is not None
        assert insp.task.failure.kind == "timeout"
        assert insp.task.timeout_seconds == 30

    async def test_tasks_other_caller_are_not_found_nonexistent(self, store) -> None:
        """REQ-BGI-2: no se revela que el id existe."""
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_records(2)})
        await adapter.start()
        other_one = await _enqueue(adapter, caller="otro")
        await asyncio.sleep(0.15)

        of_other = await adapter.inspect(other_one, "inaki", last_n=10)
        nonexistent = await adapter.inspect("bg-9999", "inaki", last_n=10)
        own = await adapter.inspect(other_one, "otro", last_n=10)
        await adapter.stop()

        assert of_other is None
        assert nonexistent is None
        assert own is not None

    async def test_task_live_other_caller_also_not_see(self, store) -> None:
        retain = asyncio.Event()
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_records(2, retain=retain)})
        await adapter.start()
        other_one = await _enqueue(adapter, caller="otro")
        await asyncio.sleep(0.05)

        of_other = await adapter.inspect(other_one, "inaki", last_n=10)
        retain.set()
        await adapter.stop()

        assert of_other is None

    async def test_task_pruned_respond_None(self, store) -> None:
        """REQ-BGI-3: la cola dice "no la tengo" (el tool lo redacta sin afirmar inexistencia)."""
        await store.open()
        old = await store.create(_new_row())
        await store.update(
            old, status="delivered", finished_at=datetime.now(timezone.utc) - timedelta(days=30)
        )
        adapter, _ = _build(store=store)
        await adapter.start()  # el barrido de arranque la poda

        insp = await adapter.inspect(old, "inaki", last_n=10)
        await adapter.stop()

        assert insp is None

    async def test_inspect_repeated_no_change_nor_state_nor_notified(self, store) -> None:
        """REQ-BGI-4: es de solo lectura."""
        interrupted = await _seed(
            store, "interrupted", notified=False, finished_at=datetime.now(timezone.utc)
        )
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        first = await adapter.inspect(interrupted, "inaki", last_n=10)
        second = await adapter.inspect(interrupted, "inaki", last_n=10)
        row = await store.get(interrupted, "inaki")
        in_dict = adapter.snapshot_inflight("inaki")
        await adapter.stop()

        assert first is not None and second is not None
        assert (row.status, row.notified) == ("interrupted", False)  # type: ignore[union-attr]
        assert [v.status for v in in_dict] == ["interrupted"]
        dispatcher.dispatch.assert_not_awaited()

    async def test_last_n_zero_return_total_without_steps(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_records(4)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)

        insp = await adapter.inspect(task_id, "inaki", last_n=0)
        await adapter.stop()

        assert insp is not None
        assert (insp.messages, insp.messages_total) == ([], 4)


class TestInspectWithoutPersistence:
    async def test_bg_m_live_inspected_but_no_have_transcript(self) -> None:
        retain = asyncio.Event()
        adapter, _ = _build(store=None, one_shot_for={"r": _child_that_records(2, retain=retain)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)

        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        retain.set()
        await adapter.stop()

        assert task_id == "bg-m1"
        assert insp is not None
        assert insp.persisted is False
        assert insp.messages == []
        assert insp.task.status == "running"

    async def test_bg_m_no_is_live_respond_None(self) -> None:
        adapter, _ = _build(store=None, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)

        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        await adapter.stop()

        assert insp is None

    async def test_bg_m_other_caller_respond_None(self) -> None:
        retain = asyncio.Event()
        adapter, _ = _build(store=None, one_shot_for={"r": _child_that_records(1, retain=retain)})
        await adapter.start()
        task_id = await _enqueue(adapter, caller="otro")
        await asyncio.sleep(0.05)

        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        retain.set()
        await adapter.stop()

        assert insp is None

    async def test_if_read_store_fail_degrades_loudly_there_is_memory(
        self, tmp_path: Path, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        retain = asyncio.Event()
        broken = BrokenStore(tmp_path / "bg.db")
        adapter, _ = _build(store=broken, one_shot_for={"r": _child_that_records(2, retain=retain)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)

        async def broken_get(*_a, **_k):
            raise sqlite3.OperationalError("disk I/O error (get)")

        broken.get = broken_get  # type: ignore[method-assign]
        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        retain.set()
        await adapter.stop()

        assert insp is not None
        assert insp.persisted is False
        assert insp.task.status == "running"
        assert any(_CAPACITY in r.getMessage() for r in _errors(caplog))


class TestPersistedIncompleteTranscript:
    """El flag vive en la fila: tiene que sobrevivir a un reinicio (batch F4 lo dejó solo
    en memoria, y se perdía con el proceso)."""

    async def test_flag_written_row_cut_transcript(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        adapter._recorder_of = lambda task: _CutRecorder()  # type: ignore[method-assign]

        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row is not None
        assert row.transcript_incomplete is True

    async def test_survives_restart_inspect_declare(self, tmp_path: Path) -> None:
        path = tmp_path / "bg.db"
        first = SQLiteBackgroundTaskStore(path)
        adapter, _ = _build(store=first, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        adapter._recorder_of = lambda task: _CutRecorder()  # type: ignore[method-assign]
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)
        await adapter.stop()

        second = SQLiteBackgroundTaskStore(path)
        new_value, _ = _build(store=second)
        await new_value.start()
        insp = await new_value.inspect(task_id, "inaki", last_n=10)
        await new_value.stop()

        assert insp is not None
        assert insp.transcript_incomplete is True

    async def test_task_normal_no_mark_incomplete(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_records(3)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)

        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        await adapter.stop()

        assert insp is not None
        assert insp.transcript_incomplete is False

    async def test_task_whose_persistence_broke_declare_incomplete(self, tmp_path: Path) -> None:
        """Si ni el UPDATE puede escribir el flag, ``inspect`` igual lo sabe por la memoria."""
        retain = asyncio.Event()
        broken = BrokenStore(tmp_path / "bg.db")
        adapter, _ = _build(store=broken, one_shot_for={"r": _child_that_records(2, retain=retain)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.05)
        broken.fail.add("update")
        await adapter.cancel(task_id, "inaki")  # el UPDATE falla → _sin_persistir
        broken.fail.clear()

        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        retain.set()
        await adapter.stop()

        assert insp is not None
        assert insp.transcript_incomplete is True


# ---------------------------------------------------------------------------
# 5.4 — inspect describe el workdir (REQ-BGW-9) y expone los insumos (REQ-BGW-14)
# ---------------------------------------------------------------------------


class TestInspectWithWorkdir:
    async def test_list_files_workdir(self, store, root: Path) -> None:
        """REQ-BGW-9 S1."""
        retain = asyncio.Event()
        adapter, _ = _build(
            store=store,
            one_shot_for={"r": _child_that_records(1, retain=retain)},
            workdirs=_manager(root),
        )
        await adapter.start()
        enqueued = await _enqueue_complete(adapter)
        for name in ("informe.md", "datos.csv", "log.txt"):
            (Path(enqueued.workdir) / name).write_text(name)  # type: ignore[arg-type]
        await asyncio.sleep(0.05)

        insp = await adapter.inspect(enqueued.task_id, "inaki", last_n=10)
        retain.set()
        await adapter.stop()

        assert insp is not None and insp.workdir is not None
        assert insp.workdir.exists is True
        assert insp.workdir.path == enqueued.workdir
        assert insp.workdir.relative_path == f"dwss/{Path(enqueued.workdir).name}/"  # type: ignore[arg-type]
        assert [e.name for e in insp.workdir.entries] == ["datos.csv", "informe.md", "log.txt"]
        assert insp.workdir.entries_total == 3

    async def test_workdir_deleted_hand_say_no_exist(self, store, root: Path) -> None:
        """REQ-BGW-9 S2: nunca se finge contenido."""
        adapter, _ = _build(
            store=store, one_shot_for={"r": _one_shot(_JSON_OK)}, workdirs=_manager(root)
        )
        await adapter.start()
        enqueued = await _enqueue_complete(adapter)
        await asyncio.sleep(0.15)
        shutil.rmtree(enqueued.workdir)  # type: ignore[arg-type]

        insp = await adapter.inspect(enqueued.task_id, "inaki", last_n=10)
        await adapter.stop()

        assert insp is not None and insp.workdir is not None
        assert insp.workdir.exists is False
        assert insp.workdir.entries == []
        assert insp.workdir.note == "workdir no longer exists"

    async def test_without_workdir_inspection_no_return(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await asyncio.sleep(0.15)

        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        await adapter.stop()

        assert insp is not None
        assert insp.workdir is None
        assert insp.task.input_files == []

    async def test_inspect_no_create_nor_delete_nothing_workdir(self, store, root: Path) -> None:
        adapter, _ = _build(
            store=store, one_shot_for={"r": _one_shot(_JSON_OK)}, workdirs=_manager(root)
        )
        await adapter.start()
        enqueued = await _enqueue_complete(adapter)
        await asyncio.sleep(0.15)
        before = sorted(p.name for p in (root.resolve() / "dwss").iterdir())
        shutil.rmtree(enqueued.workdir)  # type: ignore[arg-type]
        no_dir = sorted(p.name for p in (root.resolve() / "dwss").iterdir())

        await adapter.inspect(enqueued.task_id, "inaki", last_n=10)
        after = sorted(p.name for p in (root.resolve() / "dwss").iterdir())
        await adapter.stop()

        assert before != no_dir
        assert after == no_dir  # inspect sobre un dir ausente no lo recrea

    async def test_bg_m_live_with_workdir_describe(self, root: Path) -> None:
        retain = asyncio.Event()
        adapter, _ = _build(
            store=None,
            one_shot_for={"r": _child_that_records(1, retain=retain)},
            workdirs=_manager(root),
        )
        await adapter.start()
        enqueued = await _enqueue_complete(adapter)
        (Path(enqueued.workdir) / "parcial.md").write_text("x")  # type: ignore[arg-type]
        await asyncio.sleep(0.05)

        insp = await adapter.inspect(enqueued.task_id, "inaki", last_n=10)
        retain.set()
        await adapter.stop()

        assert enqueued.task_id == "bg-m1"
        assert insp is not None and insp.persisted is False
        assert insp.workdir is not None
        assert [e.name for e in insp.workdir.entries] == ["parcial.md"]

    async def test_inputs_copied_travel_inspection(self, store, root: Path) -> None:
        """REQ-BGW-14: los basenames sobreviven en la fila y ``inspect`` los devuelve."""
        _inputs(root)
        adapter, _ = _build(
            store=store, one_shot_for={"r": _one_shot(_JSON_OK)}, workdirs=_manager(root)
        )
        await adapter.start()
        enqueued = await _enqueue_complete(adapter, input_files=["notas/a.md", "datos.csv"])
        await asyncio.sleep(0.15)
        await adapter.stop()

        new_value, _ = _build(store=store, workdirs=_manager(root))
        await new_value.start()  # "reinicio": la inspección sale de la fila
        insp = await new_value.inspect(enqueued.task_id, "inaki", last_n=10)
        await new_value.stop()

        assert insp is not None
        assert insp.task.input_files == ["a.md", "datos.csv"]
        assert insp.workdir is not None
        assert {e.name for e in insp.workdir.entries} == {"a.md", "datos.csv"}

    async def test_without_manager_row_with_workdir_describe_without_listing(self, store) -> None:
        """Config cambiada entre arranques: la fila trae workdir pero ya no hay gestor."""
        await store.open()
        t = _new_row()
        t.workdir = "/ws/dwss/abcd1234"
        task_id = await store.create(t)
        await store.update(task_id, status="delivered", finished_at=datetime.now(timezone.utc))
        adapter, _ = _build(store=store)
        await adapter.start()

        insp = await adapter.inspect(task_id, "inaki", last_n=10)
        await adapter.stop()

        assert insp is not None and insp.workdir is not None
        assert insp.workdir.path == "/ws/dwss/abcd1234"
        assert insp.workdir.entries == []
        assert insp.workdir.note is not None


class TestPruneWithoutWorkdirManager:
    async def test_row_pruned_with_workdir_without_manager_log_error_no_delete_nothing(
        self, store, tmp_path: Path, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        orphan = tmp_path / "ws" / "dwss" / "abcd1234"
        orphan.mkdir(parents=True)
        await store.open()
        t = _new_row()
        t.workdir = str(orphan)
        task_id = await store.create(t)
        await store.update(
            task_id, status="delivered", finished_at=datetime.now(timezone.utc) - timedelta(days=30)
        )
        adapter, _ = _build(store=store)

        await adapter.start()
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row is None  # la fila SÍ se podó: la retención no depende del gestor
        assert orphan.is_dir()
        assert any("sin borrar" in r.getMessage() for r in _errors(caplog))


# ---------------------------------------------------------------------------
# delegation-resume 4.1..4.3 — pausa `needs_input` → `awaiting_input` (REQ-RES-1..4)
# ---------------------------------------------------------------------------

_QUESTION = "¿Qué cuenta uso?"


def _json_pause(question: str | None = _QUESTION, *, details: str | None = "Voy por la mitad."):
    block = {
        "status": "needs_input",
        "summary": "Necesito un dato",
        "details": details,
        "reason": None,
        "question": question,
    }
    return "```json\n" + json.dumps(block, ensure_ascii=False) + "\n```"


def _child_that_pauses(
    raw: str | None = None,
    *,
    rounds: int = 1,
    tool_result: str = "ok",
    retain: asyncio.Event | None = None,
) -> MagicMock:
    """Hijo cuyo transcript tiene ``rondas`` idas a una tool y un cierre ``needs_input``.

    Deja los mensajes en el recorder como lo hace el tool loop real (``trace`` síncrono y
    ``record`` durable): USER, ``rondas`` × (ASSISTANT con tool call + TOOL) y el ASSISTANT de
    cierre, o sea ``rondas + 1`` mensajes ASSISTANT.
    """
    closing = raw if raw is not None else _json_pause()
    child = _one_shot()

    async def runs(**kw):
        rec = kw["recorder"]
        messages = [Message(role=Role.USER, content=kw["task"])]
        for i in range(rounds):
            call = f"call{i}"
            messages.append(
                Message(role=Role.ASSISTANT, content="", tool_calls=[_tool_call(call, "shell")])
            )
            messages.append(Message(role=Role.TOOL, content=tool_result, tool_call_id=call))
        messages.append(Message(role=Role.ASSISTANT, content=closing))
        for m in messages:
            rec.trace.append(m)
            await rec.record(m)
        if retain is not None:
            await retain.wait()
        return closing

    child.execute = AsyncMock(side_effect=runs)
    return child


async def _pause(adapter, **kw) -> str:
    """Start + encolar + dejar correr (SIN stop): la task queda donde la dejó el ciclo."""
    await adapter.start()
    task_id = await _enqueue(adapter, **kw)
    await asyncio.sleep(0.15)
    return task_id


class TestPauseNeedsInput:
    """4.1 — el hijo cierra con `needs_input` + `question` y la task pausa."""

    async def test_task_stay_awaiting_input_no_delivered(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_pauses()})

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        en_dict = adapter._tasks.get(task_id)
        await adapter.stop()

        assert row.status == "awaiting_input"
        assert en_dict is not None and en_dict.status == "awaiting_input"
        assert en_dict.question == _QUESTION

    async def test_child_background_receive_footer_pausable(self, store) -> None:
        child = _child_that_pauses()
        adapter, _ = _build(store=store, one_shot_for={"r": child})

        await _pause(adapter)
        await adapter.stop()

        sent = child.execute.await_args.kwargs["system_prompt"]
        assert sent == "Sos el hijo.\n\n" + RESULT_FORMAT_FOOTER_PAUSABLE

    async def test_row_save_question_rendered_fields_pause(self, store) -> None:
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _child_that_pauses()})

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.startswith(f"[{task_id}] needs_input: {_QUESTION}")
        assert row.result == prompt
        assert row.result_status == "needs_input"
        assert row.result_parse_error is False
        assert row.error is None
        assert row.failure is None

    async def test_finished_at_written_pausing_for_retention_count_from_there(self, store) -> None:
        """Sin `finished_at` la poda por edad caería en `created_at` y borraría la pregunta
        antes de los 14 días desde la pausa."""
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_pauses()})

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.finished_at is not None
        assert row.run_started_at is not None and row.run_started_at <= row.finished_at

    async def test_iterations_used_count_assistant_trace_including_closing(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_pauses(rounds=2)})

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.iterations_used == 3  # 2 idas a tools + el cierre

    async def test_before_dispatch_row_is_awaiting_input_with_all_complete(self, store) -> None:
        """Orden snapshot → awaiting_input → dispatch (REQ-RES-2): al correr el dispatch el
        resultado de la tool de 50.000 chars ya está entero en el disco."""
        seen: dict = {}
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _child_that_pauses(tool_result="x" * 50_000)}
        )

        async def spy_on(**kw):
            row = await store.get(seen["id"], "inaki")
            steps, _ = await store.messages(seen["id"], last_n=10)
            seen["estado"] = row.status
            seen["result"] = row.result
            seen["finished_at"] = row.finished_at
            seen["tool"] = next(p for p in steps if p.role is Role.TOOL)
            return ""

        dispatcher.dispatch = AsyncMock(side_effect=spy_on)
        await adapter.start()
        seen["id"] = await _enqueue(adapter)
        await asyncio.sleep(0.2)
        await adapter.stop()

        assert seen["estado"] == "awaiting_input"
        assert seen["result"] is not None and seen["finished_at"] is not None
        assert len(seen["tool"].content) == 50_000
        assert seen["tool"].original_chars is None

    async def test_task_paused_stay_visible_for_parent_with_question(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_pauses()})

        task_id = await _pause(adapter)
        views = adapter.snapshot_inflight("inaki")
        await adapter.stop()

        assert [(v.id, v.status, v.question_preview) for v in views] == [
            (task_id, "awaiting_input", _QUESTION)
        ]

    async def test_pause_with_workdir_mention_single_once(self, store, root: Path) -> None:
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _child_that_pauses()}, workdirs=_manager(root)
        )

        enqueued = None
        await adapter.start()
        enqueued = await _enqueue_complete(adapter)
        await asyncio.sleep(0.15)
        await adapter.stop()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.count("Working directory:") == 1
        assert f"dwss/{Path(enqueued.workdir).name}/" in prompt  # type: ignore[arg-type]

    async def test_stop_no_touch_task_awaiting_input(self, store) -> None:
        """REQ-RES-4: sobrevive a restart/reload/stop (no pasa a interrupted)."""
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_pauses()})
        task_id = await _pause(adapter)

        row = await _stop_and_read(adapter, store, task_id)

        assert row.status == "awaiting_input"
        assert row.notified is True  # el aviso salió y quedó marcado
        assert task_id in adapter._tasks  # sigue en el dict (no terminal)
        assert adapter._tasks[task_id].status == "awaiting_input"

    async def test_stop_with_child_running_before_pausing_leave_interrupted(self, store) -> None:
        """REQ-RES-4 S4: el hijo todavía no cerró con needs_input."""
        retain = asyncio.Event()

        async def hung(**_kw):
            await retain.wait()

        child = _one_shot()
        child.execute = AsyncMock(side_effect=hung)
        adapter, _ = _build(store=store, one_shot_for={"r": child})
        task_id = await _pause(adapter)

        row = await _stop_and_read(adapter, store, task_id)

        assert row.status == "interrupted"

    async def test_needs_input_without_question_no_pause_deliver_as_result_malformed(
        self, store
    ) -> None:
        """REQ-RES-1 S3."""
        adapter, dispatcher = _build(
            store=store, one_shot_for={"r": _child_that_pauses(_json_pause(question=None))}
        )

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivered"
        assert row.result_parse_error is True
        assert "result_parse_error" in dispatcher.dispatch.await_args.kwargs["prompt"]

    async def test_needs_input_with_question_blank_also_not_pause(self, store) -> None:
        adapter, _ = _build(
            store=store, one_shot_for={"r": _child_that_pauses(_json_pause(question="   "))}
        )

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivered"
        assert row.result_parse_error is True

    async def test_closing_success_stay_delivered(self, store) -> None:
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _one_shot(_JSON_OK)})

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivered"
        assert dispatcher.dispatch.await_args.kwargs["prompt"].startswith(f"[{task_id}] success:")


class TestDegradedPause:
    """4.2 — sin transcript reanudable no hay pausa: `delivered` + render no reanudable."""

    async def test_if_snapshot_fail_deliver_no_resumable_mark_incomplete(
        self, tmp_path: Path, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("snapshot_completo",))
        adapter, dispatcher = _build(store=broken, one_shot_for={"r": _child_that_pauses()})

        task_id = await _pause(adapter)
        row = await broken.get(task_id, "inaki")
        await adapter.stop()

        assert row is not None
        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.startswith(f"[{task_id}] needs_input (NOT resumable")
        assert _QUESTION in prompt
        assert "cannot be resumed" in prompt and "NEW delegation" in prompt
        assert row.status == "delivered"
        assert row.transcript_incomplete is True
        assert row.result_status == "needs_input"
        assert row.result == prompt
        assert any(_CAPACITY in r.getMessage() for r in _errors(caplog))

    async def test_trace_misaligned_with_disk_count_as_snapshot_failed(self, store) -> None:
        """`full_snapshot` lanza ValueError si MAX(seq) != len(trace): mismo trato."""
        child = _child_that_pauses()
        original = child.execute.side_effect

        async def with_one_extra_message(**kw):
            raw = await original(**kw)
            kw["recorder"].trace.append(Message(role=Role.USER, content="fantasma"))
            return raw

        child.execute = AsyncMock(side_effect=with_one_extra_message)
        adapter, dispatcher = _build(store=store, one_shot_for={"r": child})

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivered"
        assert row.transcript_incomplete is True
        assert "NOT resumable" in dispatcher.dispatch.await_args.kwargs["prompt"]

    async def test_without_store_no_there_is_pause_log_capability_lost(self, caplog) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        adapter, dispatcher = _build(store=None, one_shot_for={"r": _child_that_pauses()})

        task_id = await _pause(adapter)
        en_dict = adapter._tasks.get(task_id)
        await adapter.stop()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert task_id.startswith("bg-m")
        assert prompt.startswith(f"[{task_id}] needs_input (NOT resumable")
        assert en_dict is None  # delivered: salió del dict
        assert any(_CAPACITY in r.getMessage() for r in _errors(caplog))

    async def test_store_down_registering_leave_bg_m_no_resumable(
        self, tmp_path: Path, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("create",))
        adapter, dispatcher = _build(store=broken, one_shot_for={"r": _child_that_pauses()})

        task_id = await _pause(adapter)
        await adapter.stop()

        assert task_id.startswith("bg-m")
        assert "NOT resumable" in dispatcher.dispatch.await_args.kwargs["prompt"]
        assert broken.calls["snapshot_completo"] == 0  # ni se intenta sobre un id no durable
        assert any("needs_input sin pausa" in r.getMessage() for r in _errors(caplog))

    async def test_task_whose_persistence_broke_no_pause(self, tmp_path: Path, caplog) -> None:
        """`update` falló al arrancar: la fila quedó vieja, pausar sería prometer algo que un
        restart no podría reanudar."""
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("update",))
        adapter, dispatcher = _build(store=broken, one_shot_for={"r": _child_that_pauses()})

        await _pause(adapter)
        await adapter.stop()

        assert "NOT resumable" in dispatcher.dispatch.await_args.kwargs["prompt"]
        assert broken.calls["snapshot_completo"] == 0

    async def test_recorder_incomplete_no_pause_error_name_that_cause(self, store, caplog) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        child = _one_shot()

        async def breaks_disk_midway(**kw):
            # El disco se rompe tras el primer paso: el siguiente INSERT falla de verdad y
            # el recorder real queda `incompleto`.
            rec = kw["recorder"]
            for i, message in enumerate(
                [
                    Message(role=Role.USER, content=kw["task"]),
                    Message(role=Role.ASSISTANT, content=_json_pause()),
                ]
            ):
                if i == 1:
                    await store._conn().execute("DROP TABLE bg_task_messages")
                rec.trace.append(message)
                await rec.record(message)
            return _json_pause()

        child.execute = AsyncMock(side_effect=breaks_disk_midway)
        adapter, dispatcher = _build(store=store, one_shot_for={"r": child})

        await _pause(adapter)
        await adapter.stop()

        assert "NOT resumable" in dispatcher.dispatch.await_args.kwargs["prompt"]
        assert any(
            "needs_input sin pausa" in r.getMessage() and "incompleto" in r.getMessage()
            for r in _errors(caplog)
        )

    async def test_without_iterations_remaining_no_pause(self, store, caplog) -> None:
        """REQ-RES-3 S4: pausar prometería una continuación imposible."""
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        # max_iterations=2 y el trace trae 3 ASSISTANT (2 idas a tools + cierre).
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _child_that_pauses(rounds=2)})

        task_id = await _pause(adapter, max_iterations=2)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert row.status == "delivered"
        assert row.result_status == "needs_input"
        assert row.transcript_incomplete is False  # el transcript está bien: falta presupuesto
        assert "NOT resumable" in prompt and "NEW delegation" in prompt
        assert "delegate(resume" not in prompt  # nunca promete continuación
        assert row.iterations_used == 3

    async def test_limit_exact_still_pause(self, store) -> None:
        """max=3, usadas=2 → queda 1: se puede pausar."""
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_pauses(rounds=1)})

        task_id = await _pause(adapter, max_iterations=3)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "awaiting_input"

    async def test_if_no_can_persisting_pause_deliver_no_resumable(
        self, tmp_path: Path, caplog
    ) -> None:
        """El UPDATE a `awaiting_input` falla: en disco la fila sigue `running` (un restart
        la perdería) y `resume` la rechazaría. Prometerle al padre un `delegate(resume=...)`
        sería mentirle: se degrada igual que un snapshot fallido."""
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = StoreThatFailsOnPause(tmp_path / "bg.db")
        parent = _Parent()
        adapter, _ = _build(
            store=broken, one_shot_for={"r": _child_that_pauses()}, dispatcher=parent
        )

        task_id = await _pause(adapter)
        en_dict = adapter._tasks.get(task_id)
        resume = await adapter.resume(task_id, "inaki", _ANSWER)
        await adapter.stop()

        assert len(parent.calls) == 1
        prompt = parent.calls[0]["prompt"]
        assert prompt.startswith(f"[{task_id}] needs_input (NOT resumable")
        assert "its paused state could not be saved" in prompt
        assert _QUESTION in prompt and "NEW delegation" in prompt
        assert "delegate(resume" not in prompt  # nunca promete la continuación
        assert en_dict is None  # no quedó viva como `awaiting_input`: se entregó
        assert resume.outcome != "resumed"
        assert any(
            _CAPACITY in r.getMessage() and "NO es reanudable" in r.getMessage()
            for r in _errors(caplog)
        )

    async def test_pause_persist_well_stay_promising_continuation(self, store) -> None:
        parent = _Parent()
        adapter, _ = _build(
            store=store, one_shot_for={"r": _child_that_pauses()}, dispatcher=parent
        )

        task_id = await _pause(adapter)
        en_dict = adapter._tasks.get(task_id)
        await adapter.stop()

        prompt = parent.calls[0]["prompt"]
        assert "NOT resumable" not in prompt and f'delegate(resume="{task_id}"' in prompt
        assert en_dict is not None and en_dict.status == "awaiting_input"

    async def test_degradation_keep_workdir_message(self, tmp_path: Path, root: Path) -> None:
        broken = BrokenStore(tmp_path / "bg.db", fail=("snapshot_completo",))
        adapter, dispatcher = _build(
            store=broken, one_shot_for={"r": _child_that_pauses()}, workdirs=_manager(root)
        )
        await adapter.start()
        await _enqueue_complete(adapter)
        await asyncio.sleep(0.15)
        await adapter.stop()

        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert prompt.count("Working directory:") == 1


class TestPauseDispatch:
    """4.3 — el dispatch de la pregunta marca `notified` y nunca degrada la pausa."""

    async def test_dispatch_ok_mark_notified_row_dict(self, store) -> None:
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _child_that_pauses()})

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        en_dict = adapter._tasks[task_id]
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()
        assert row.status == "awaiting_input"
        assert row.notified is True and en_dict.notified is True

    async def test_row_born_without_notify_mark_only_after_after_dispatch(self, store) -> None:
        seen: dict = {}
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _child_that_pauses()})

        async def spy_on(**_kw):
            seen["notified"] = (await store.get(seen["id"], "inaki")).notified
            return ""

        dispatcher.dispatch = AsyncMock(side_effect=spy_on)
        await adapter.start()
        seen["id"] = await _enqueue(adapter)
        await asyncio.sleep(0.15)
        after = (await store.get(seen["id"], "inaki")).notified
        await adapter.stop()

        assert seen["notified"] is False
        assert after is True

    async def test_if_dispatch_fail_stay_awaiting_input_with_error_without_notify(
        self, store, monkeypatch, caplog
    ) -> None:
        """Un `delivery_failed` aquí sería peor: `cancel` descartaría una pregunta viva."""
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        monkeypatch.setattr("inaki.agents.delegation.background_queue._DISPATCH_RETRY_DELAY", 0)
        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(side_effect=RuntimeError("provider caído"))
        adapter, _ = _build(
            store=store, one_shot_for={"r": _child_that_pauses()}, dispatcher=dispatcher
        )

        task_id = await _pause(adapter)
        await asyncio.sleep(0.1)
        row = await store.get(task_id, "inaki")
        en_dict = adapter._tasks[task_id]
        await adapter.stop()

        assert dispatcher.dispatch.await_count == 3
        assert row.status == "awaiting_input"
        assert row.notified is False
        assert row.error is not None and "provider caído" in row.error
        assert en_dict.status == "awaiting_input" and en_dict.error == row.error
        assert any(
            task_id in r.getMessage() and "awaiting_input" in r.getMessage()
            for r in _errors(caplog)
        )

    async def test_exception_after_pausing_never_arrives_rescue(self, store, caplog) -> None:
        """`_rescue_stuck_task` pisaría el estado: la task ya NO está running."""
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        sender = MagicMock()
        sender.is_conversational.return_value = True
        sender.build_intermediate_sink.side_effect = RuntimeError("sink roto")
        sender.send_message = AsyncMock()
        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(return_value="")
        adapter = BackgroundDelegationQueueAdapter(
            dispatcher=dispatcher,
            one_shot_resolver=lambda c, t: _child_that_pauses(),
            max_concurrent=1,
            store=store,
            result_sender=sender,
        )
        rescue = AsyncMock()
        adapter._rescue_stuck_task = rescue  # type: ignore[method-assign]

        task_id = await _pause(adapter)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        rescue.assert_not_awaited()
        assert row.status == "awaiting_input"
        assert any(task_id in r.getMessage() for r in _errors(caplog))

    async def test_return_dispatch_deliver_channel(self, store) -> None:
        """REQ-BGD-5: la respuesta del padre a la pregunta no se descarta."""
        sender = MagicMock()
        sender.is_conversational.return_value = True
        sender.build_intermediate_sink.return_value = None
        sender.send_message = AsyncMock()
        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(return_value="Le pregunto al usuario cuál cuenta.")
        adapter = BackgroundDelegationQueueAdapter(
            dispatcher=dispatcher,
            one_shot_resolver=lambda c, t: _child_that_pauses(),
            max_concurrent=1,
            store=store,
            result_sender=sender,
        )

        await _pause(adapter)
        await adapter.stop()

        sender.send_message.assert_awaited_once()
        assert sender.send_message.await_args is not None
        assert sender.send_message.await_args.args[:2] == (
            "telegram:42",
            "Le pregunto al usuario cuál cuenta.",
        )

    async def test_dispatch_pause_no_route_per_text(self, store) -> None:
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _child_that_pauses()})

        await _pause(adapter)
        await adapter.stop()

        assert dispatcher.dispatch.await_args.kwargs["skip_routing"] is True

    async def test_if_state_changed_during_dispatch_hook_no_overwrite_notified(self, store) -> None:
        """R1 (parcial): si el padre ya reanudó/descartó la task DENTRO del dispatch, el hook
        no la toca. Se simula el resume con una transición directa a `queued`."""
        adapter, dispatcher = _build(store=store, one_shot_for={"r": _child_that_pauses()})
        seen: dict = {}

        async def resumes_inside_dispatch(**_kw):
            task = adapter._tasks[seen["id"]]
            await adapter._transition(task, "queued", result=None, finished_at=None, notified=False)
            return ""

        dispatcher.dispatch = AsyncMock(side_effect=resumes_inside_dispatch)
        await adapter.start()
        seen["id"] = await _enqueue(adapter)
        await asyncio.sleep(0.15)
        row = await store.get(seen["id"], "inaki")
        await adapter.stop()

        assert row.status == "queued"
        assert row.notified is False
        assert row.error is None


# ---------------------------------------------------------------------------
# delegation-resume 4.4 — rehidratación y aviso post-arranque de las preguntas pendientes
# ---------------------------------------------------------------------------


async def _seed_paused(
    store,
    *,
    question: str | None = _QUESTION,
    notified: bool = True,
    caller: str = "inaki",
    chat_id: str = "42",
) -> str:
    """Una fila `awaiting_input` tal como la deja `_pause`: transcript completo y cierre.

    ``pregunta=None`` no escribe transcript (caso: la pregunta no se puede recuperar).
    """
    await store.open()
    task_id = await store.create(_new_row(caller=caller, chat_id=chat_id))
    if question is not None:
        rec = store.transcript(task_id)
        await rec.record(Message(role=Role.USER, content="investigá X"))
        await rec.record(Message(role=Role.ASSISTANT, content=_json_pause(question)))
    now_ts = datetime.now(timezone.utc)
    await store.update(
        task_id,
        status="awaiting_input",
        run_started_at=now_ts,
        finished_at=now_ts,
        iterations_used=1,
        result=f"[{task_id}] needs_input: {question}\n\nThe child agent paused.",
        result_status="needs_input",
        notified=notified,
    )
    return task_id


class TestQuestionRehydration:
    async def test_awaiting_input_return_dict_with_question(self, store) -> None:
        """REQ-BGI-1 S5: tras `_rehydrate` la pregunta está disponible para list/inspect."""
        task_id = await _seed_paused(store)
        adapter, _ = _build(store=store)

        await adapter.start()
        views = adapter.snapshot_inflight("inaki")
        insp = await adapter.inspect(task_id, "inaki", last_n=5)
        await adapter.stop()

        assert adapter._tasks[task_id].question == _QUESTION
        assert [(v.id, v.status, v.question_preview) for v in views] == [
            (task_id, "awaiting_input", _QUESTION)
        ]
        assert insp is not None and insp.task.question == _QUESTION

    async def test_question_recover_complete_exceeds_120_chars(self, store) -> None:
        long = "¿" + "x" * 400 + "?"
        task_id = await _seed_paused(store, question=long)
        adapter, _ = _build(store=store)

        await adapter.start()
        complete = adapter._tasks[task_id].question
        view = adapter.snapshot_inflight("inaki")[0]
        await adapter.stop()

        assert complete == long
        assert view.question_preview is not None and len(view.question_preview) <= 120

    async def test_startup_stop_no_move_interrupted(self, store) -> None:
        """REQ-RES-4: los barridos de `queued`/`running`/`delivering` no la tocan."""
        task_id = await _seed_paused(store)
        adapter, _ = _build(store=store)

        await adapter.start()
        at_startup = (await store.get(task_id, "inaki")).status
        row = await _stop_and_read(adapter, store, task_id)

        assert at_startup == "awaiting_input"
        assert row.status == "awaiting_input"
        assert row.finished_at is not None
        assert task_id in adapter._tasks  # no terminal: sigue en el dict tras el stop

    async def test_question_unrecoverable_rehydrate_log_error(self, store, caplog) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        task_id = await _seed_paused(store, question=None)
        adapter, _ = _build(store=store)

        await adapter.start()
        en_dict = adapter._tasks.get(task_id)
        await adapter.stop()

        assert en_dict is not None and en_dict.status == "awaiting_input"
        assert en_dict.question is None
        assert any(
            task_id in r.getMessage() and _CAPACITY in r.getMessage() for r in _errors(caplog)
        )

    async def test_failure_read_transcript_no_break_startup(self, tmp_path: Path, caplog) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db")
        task_id = await _seed_paused(broken)

        class _NoMessages(BrokenStore):
            async def messages(self, task_id, *, last_n):
                raise sqlite3.OperationalError("disk I/O error (messages)")

        await broken.close()
        store = _NoMessages(tmp_path / "bg.db")
        adapter, _ = _build(store=store)

        await adapter.start()
        en_dict = adapter._tasks.get(task_id)
        await adapter.stop()

        assert en_dict is not None and en_dict.question is None
        assert any(task_id in r.getMessage() for r in _errors(caplog))

    async def test_finished_no_rehydrated_paused_if(self, store) -> None:
        paused = await _seed_paused(store)
        delivered = await _seed(store, "delivered", finished_at=datetime.now(timezone.utc))
        adapter, _ = _build(store=store)

        await adapter.start()
        ids = set(adapter._tasks)
        await adapter.stop()

        assert paused in ids and delivered not in ids


class TestPendingQuestionsWarning:
    """REQ-RES-4 S1-S3 + REQ-BGD-14 (M5: AGRUPADO por conversación, como `interrupted`)."""

    async def test_question_notified_no_return_warn(self, store) -> None:
        """S1: awaiting_input notificada + restart → sigue awaiting_input, sin re-aviso."""
        task_id = await _seed_paused(store, notified=True)
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        adapter.schedule_post_startup_warnings()
        await asyncio.sleep(0.05)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        dispatcher.dispatch.assert_not_awaited()
        assert row.status == "awaiting_input"

    async def test_question_without_notify_re_dispatch_once_mark(self, store) -> None:
        """S2: murió entre persistir awaiting_input y el dispatch → el arranque la reenvía."""
        task_id = await _seed_paused(store, notified=False)
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        await _warn(adapter)
        row = await store.get(task_id, "inaki")
        en_dict = adapter._tasks[task_id]
        await adapter.stop()
        other, dispatcher2 = _build(store=store)
        await other.start()
        other.schedule_post_startup_warnings()
        await asyncio.sleep(0.05)
        await other.stop()

        dispatcher.dispatch.assert_awaited_once()
        kw = dispatcher.dispatch.await_args.kwargs
        assert kw["agent_id"] == "inaki" and (kw["channel"], kw["chat_id"]) == ("telegram", "42")
        assert f"[{task_id}] needs_input: {_QUESTION}" in kw["prompt"]
        assert "Re-sent after a daemon restart" in kw["prompt"]
        assert kw["skip_routing"] is True
        assert row.status == "awaiting_input" and row.notified is True
        assert en_dict.status == "awaiting_input"  # NO sale del dict: sigue esperando respuesta
        dispatcher2.dispatch.assert_not_awaited()

    async def test_questions_conversation_go_only_warning(self, store) -> None:
        one = await _seed_paused(store, notified=False, question="¿Cuenta A o B?")
        dos = await _seed_paused(store, notified=False, question="¿Moneda?")
        other_conv = await _seed_paused(store, notified=False, chat_id="77")
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        await _warn(adapter)
        await adapter.stop()

        per_chat = {
            c.kwargs["chat_id"]: c.kwargs["prompt"] for c in dispatcher.dispatch.await_args_list
        }
        assert dispatcher.dispatch.await_count == 2
        assert one in per_chat["42"] and dos in per_chat["42"] and other_conv not in per_chat["42"]
        assert other_conv in per_chat["77"]

    async def test_question_interrupted_same_conversation_go_together(self, store) -> None:
        paused = await _seed_paused(store, notified=False)
        cut = await _seed(store, "running")
        adapter, dispatcher = _build(store=store)
        await adapter.start()

        await _warn(adapter)
        f_paused = await store.get(paused, "inaki")
        f_cut = await store.get(cut, "inaki")
        visible = {v.id for v in adapter.snapshot_inflight("inaki")}
        await adapter.stop()

        dispatcher.dispatch.assert_awaited_once()
        prompt = dispatcher.dispatch.await_args.kwargs["prompt"]
        assert "interrupted" in prompt and cut in prompt
        assert f"[{paused}] needs_input: {_QUESTION}" in prompt
        assert f_paused.notified is True and f_cut.notified is True
        assert visible == {paused}  # la interrumpida avisada sale; la pregunta sigue viva

    async def test_if_dispatch_fail_stay_awaiting_input_without_notify(
        self, store, monkeypatch
    ) -> None:
        """S3: reintento en el próximo arranque; nunca `delivery_failed`."""
        monkeypatch.setattr("inaki.agents.delegation.background_queue._DISPATCH_RETRY_DELAY", 0)
        task_id = await _seed_paused(store, notified=False)
        dispatcher = MagicMock()
        dispatcher.dispatch = AsyncMock(side_effect=RuntimeError("provider caído"))
        adapter, _ = _build(store=store, dispatcher=dispatcher)
        await adapter.start()

        await _warn(adapter)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert dispatcher.dispatch.await_count == 3
        assert row.status == "awaiting_input" and row.notified is False

    async def test_scope_without_channel_no_receive_warning_question_stay_visible(
        self, store
    ) -> None:
        """Mismo criterio que REQ-BGD-11 S4."""
        task_id = await _seed_paused(store, notified=False, chat_id="")
        adapter, dispatcher = _build_with_sender(store)
        await adapter.start()

        await _warn(adapter)
        row = await store.get(task_id, "inaki")
        visible = [(v.id, v.status) for v in adapter.snapshot_inflight("inaki")]
        await adapter.stop()

        dispatcher.dispatch.assert_not_awaited()
        assert row.notified is False and row.status == "awaiting_input"
        assert visible == [(task_id, "awaiting_input")]

    async def test_death_between_persisting_pause_dispatch_resend_question_once(
        self, tmp_path: Path
    ) -> None:
        """S2 de punta a punta: el daemon muere con el dispatch de la pregunta en vuelo."""
        path = tmp_path / "bg.db"
        store1 = SQLiteBackgroundTaskStore(path)
        hung = MagicMock()

        async def eternal(**_kw):
            await asyncio.sleep(60)

        hung.dispatch = AsyncMock(side_effect=eternal)
        adapter, _ = _build(store=store1, one_shot_for={"r": _child_that_pauses()}, dispatcher=hung)
        task_id = await _pause(adapter)  # persistió awaiting_input; el dispatch no vuelve
        await adapter.stop()  # "muere" con el dispatch en vuelo

        store2 = SQLiteBackgroundTaskStore(path)
        new_value, dispatcher2 = _build(store=store2)
        await new_value.start()
        row = await store2.get(task_id, "inaki")
        await _warn(new_value)
        after = await store2.get(task_id, "inaki")
        await new_value.stop()

        assert row is not None and after is not None
        assert row.status == "awaiting_input" and row.notified is False
        dispatcher2.dispatch.assert_awaited_once()
        assert (
            f"[{task_id}] needs_input: {_QUESTION}"
            in dispatcher2.dispatch.await_args.kwargs["prompt"]
        )
        assert after.notified is True


# ---------------------------------------------------------------------------
# delegation-resume 4.5..4.8 — cancel de awaiting_input, resume(), tramo 2 y guards R1/R2
#
# Viven acá y no en test_background_queue.py porque necesitan el store REAL: sin store no hay
# pausa (la cola degrada a memoria), así que una `awaiting_input` solo existe con SQLite.
# ---------------------------------------------------------------------------

_ANSWER = "Usá la cuenta B."


async def _until(condition, *, deadline: float = 5.0) -> None:
    """Espera a que ``condition()`` sea verdadera: poll corto con tope, nunca un sleep fijo."""
    limit = asyncio.get_running_loop().time() + deadline
    while not condition():
        if asyncio.get_running_loop().time() > limit:
            raise AssertionError("la condición no se cumplió a tiempo")
        await asyncio.sleep(0.005)


async def _wait(event: asyncio.Event, *, deadline: float = 5.0) -> None:
    """``evento.wait()`` con tope: un test que se cuelga falla, no cuelga la suite."""
    await asyncio.wait_for(event.wait(), deadline)


class _Parent(MagicMock):
    """Dispatcher falso: registra cada dispatch y deja scriptear qué hace el padre en cada uno.

    ``pasos[i]`` es una corrutina ``(kwargs) -> str | None`` que corre DENTRO del dispatch
    número ``i + 1`` (ahí es donde un padre real llama a ``delegate``/``background_tasks``).
    """

    def __init__(self, *steps, **kw) -> None:
        super().__init__(**kw)
        self.steps = list(steps)
        self.calls: list[dict] = []
        self.dispatch = AsyncMock(side_effect=self._dispatch)

    async def _dispatch(self, **kw):
        self.calls.append(kw)
        n = len(self.calls)
        step = self.steps[n - 1] if n <= len(self.steps) else None
        if step is None:
            return ""
        return (await step(kw)) or ""


def _id_of(kw: dict) -> str:
    """El `bg-N` del mensaje que el padre recibe en un dispatch."""
    return kw["prompt"].split("]", 1)[0].lstrip("[")


def _json_success(summary: str = "Hecho con la cuenta B.") -> str:
    block = {
        "status": "success",
        "summary": summary,
        "details": None,
        "reason": None,
        "question": None,
    }
    return "```json\n" + json.dumps(block, ensure_ascii=False) + "\n```"


def _child_continues(
    raw: str | None = None,
    *,
    rounds: int = 0,
    retain: asyncio.Event | None = None,
    entered: asyncio.Event | None = None,
    cut_off: asyncio.Event | None = None,
) -> MagicMock:
    """Hijo del TRAMO 2: agrega al transcript reabierto el USER nuevo, ``rondas`` idas a una
    tool y el cierre. Lo que el one-shot real hace con el recorder."""
    closing = raw if raw is not None else _json_success()
    child = _one_shot()

    async def runs(**kw):
        rec = kw["recorder"]
        messages = [Message(role=Role.USER, content=kw["task"])]
        for i in range(rounds):
            call = f"seg{i}"
            messages.append(
                Message(role=Role.ASSISTANT, content="", tool_calls=[_tool_call(call, "shell")])
            )
            messages.append(Message(role=Role.TOOL, content="ok", tool_call_id=call))
        messages.append(Message(role=Role.ASSISTANT, content=closing))
        for m in messages:
            rec.trace.append(m)
            await rec.record(m)
        if entered is not None:
            entered.set()
        if retain is not None:
            try:
                await retain.wait()
            except asyncio.CancelledError:
                if cut_off is not None:
                    cut_off.set()
                raise
        return closing

    child.execute = AsyncMock(side_effect=runs)
    return child


class SlowStore(SQLiteBackgroundTaskStore):
    """Store real cuya reapertura del transcript se detiene hasta que el test la suelte."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.openings = 0

    async def reopen_transcript(self, task_id):
        self.openings += 1
        self.entered.set()
        await self.release.wait()
        return await super().reopen_transcript(task_id)


class SlowStoreOnEnqueue(SQLiteBackgroundTaskStore):
    """Store real cuya escritura de la transición a ``queued`` (la del resume) se detiene hasta
    que el test la suelte: la ventana en la que un cancel/stop se cuela en ``_requeue``."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def update(self, task_id, **fields):
        # Primero escribe y después cede: el orden en disco es el real (queued → cancelled).
        returned = await super().update(task_id, **fields)
        if fields.get("status") == "queued":
            self.entered.set()
            await self.release.wait()
        return returned


async def _paused_live(adapter, **kw) -> str:
    """Start + encolar + dejar que el hijo pause y se avise: `awaiting_input` ya notificada y
    el tramo 1 terminado del todo (handle olvidado)."""
    await adapter.start()
    task_id = await _enqueue(adapter, **kw)
    await _until(
        lambda: (
            (t := adapter._tasks.get(task_id)) is not None
            and t.status == "awaiting_input"
            and t.notified
            and task_id not in adapter._handles
        )
    )
    return task_id


class TestCancelOfAwaitingInput:
    """4.5 — descartar una pregunta sin contestar."""

    async def test_cancel_discard_with_question_no_dispatch(self, store) -> None:
        parent = _Parent()
        adapter, _ = _build(
            store=store, one_shot_for={"r": _child_that_pauses()}, dispatcher=parent
        )
        task_id = await _paused_live(adapter)
        saved_item = (await store.get(task_id, "inaki")).result

        output = await adapter.cancel(task_id, "inaki")
        row = await store.get(task_id, "inaki")
        en_dict = task_id in adapter._tasks
        await adapter.stop()

        assert output.outcome == "dismissed"
        assert output.status == "awaiting_input"
        assert output.result == saved_item and _QUESTION in (output.result or "")
        assert "had finished, but its result could not be delivered" not in (output.result or "")
        assert row.status == "dismissed" and row.notified is True
        assert not en_dict
        assert len(parent.calls) == 1  # solo el aviso de la pregunta: cancel no dispatcha

    async def test_resume_later_cancel_not_awaiting(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_pauses()})
        task_id = await _paused_live(adapter)

        await adapter.cancel(task_id, "inaki")
        result = await adapter.resume(task_id, "inaki", _ANSWER)
        await adapter.stop()

        assert result.outcome == "not_awaiting"
        assert result.status == "dismissed"

    async def test_cancel_other_caller_not_found_no_touch_task(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_pauses()})
        task_id = await _paused_live(adapter)

        foreign = await adapter.cancel(task_id, "otro")
        nonexistent = await adapter.cancel("bg-99999", "inaki")
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert foreign.outcome == "not_found" and nonexistent.outcome == "not_found"
        assert foreign.model_dump(exclude={"task_id"}) == nonexistent.model_dump(
            exclude={"task_id"}
        )
        assert row.status == "awaiting_input"

    async def test_works_row_no_is_dict(self, store) -> None:
        """Una rehidratación fallida deja la `awaiting_input` solo en el store."""
        task_id = await _seed_paused(store)
        adapter, _ = _build(store=store)
        await adapter.start()
        adapter._tasks.pop(task_id)

        output = await adapter.cancel(task_id, "inaki")
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert output.outcome == "dismissed" and output.status == "awaiting_input"
        assert output.result is not None and _QUESTION in output.result
        assert row.status == "dismissed" and row.notified is True

    async def test_cancel_inside_dispatch_no_cut_turn_parent(self, store) -> None:
        """Mientras el tramo 1 despacha la pregunta, su handle sigue registrado: cancelarlo
        cortaría el turno del padre que la está procesando."""
        seen: dict = {}

        async def parent_discards(kw):
            seen["cancel"] = await adapter.cancel(_id_of(kw), "inaki")
            await asyncio.sleep(0)  # un CancelledError pendiente saltaría acá
            seen["sobrevivio"] = True

        parent = _Parent(parent_discards)
        adapter, _ = _build(
            store=store, one_shot_for={"r": _child_that_pauses()}, dispatcher=parent
        )
        await adapter.start()
        task_id = await _enqueue(adapter)
        await _until(lambda: "cancel" in seen and task_id not in adapter._handles)
        await adapter.stop()

        assert seen["cancel"].outcome == "dismissed"
        assert seen["sobrevivio"] is True


class TestResumeRejections:
    """4.6 — ninguna precondición incumplida cambia el estado de la fila."""

    async def test_id_pruned_nonexistent_or_other_caller_are_identical(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _child_that_pauses()})
        task_id = await _paused_live(adapter)

        pruned = await adapter.resume("bg-99999", "inaki", _ANSWER)
        other_one = await adapter.resume(task_id, "otro", _ANSWER)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert pruned.outcome == "not_found" and other_one.outcome == "not_found"
        assert pruned.model_dump(exclude={"task_id"}) == other_one.model_dump(exclude={"task_id"})
        assert "exist" not in (pruned.detail or "")
        assert row.status == "awaiting_input"

    async def test_id_memory_no_resumable_no_claim_nonexistence(self) -> None:
        adapter, _ = _build(one_shot_for={"r": _one_shot()})
        await adapter.start()

        result = await adapter.resume("bg-m1", "inaki", _ANSWER)
        await adapter.stop()

        assert result.outcome == "not_found"
        assert result.detail is not None and "no durable record" in result.detail
        assert "exist" not in result.detail

    async def test_task_live_no_wait_reply_not_awaiting_with_state(self, store) -> None:
        retain = asyncio.Event()
        entered = asyncio.Event()
        child = _one_shot()

        async def hung(**_kw):
            entered.set()
            await retain.wait()

        child.execute = AsyncMock(side_effect=hung)
        adapter, _ = _build(store=store, one_shot_for={"r": child})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await _wait(entered)

        result = await adapter.resume(task_id, "inaki", _ANSWER)
        await adapter.stop()

        assert result.outcome == "not_awaiting" and result.status == "running"

    async def test_task_delivered_query_store_not_awaiting(self, store) -> None:
        adapter, _ = _build(store=store, one_shot_for={"r": _one_shot("listo")})
        await adapter.start()
        task_id = await _enqueue(adapter)
        await _until(lambda: task_id not in adapter._tasks)

        result = await adapter.resume(task_id, "inaki", _ANSWER)
        await adapter.stop()

        assert result.outcome == "not_awaiting" and result.status == "delivered"

    async def test_store_down_query_no_live_unavailable_with_error(
        self, store, monkeypatch, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        task_id = await _seed_paused(store)
        adapter, _ = _build(store=store)
        await adapter.start()
        adapter._tasks.pop(task_id)

        async def broken(*_a, **_kw):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(store, "get", broken)
        result = await adapter.resume(task_id, "inaki", _ANSWER)
        await adapter.stop()

        assert result.outcome == "unavailable"
        assert any(_CAPACITY in r.getMessage() for r in _errors(caplog))

    async def test_awaiting_input_dict_no_have_no_resumed_blindly(self, store) -> None:
        task_id = await _seed_paused(store)
        adapter, _ = _build(store=store)
        await adapter.start()
        adapter._tasks.pop(task_id)

        result = await adapter.resume(task_id, "inaki", _ANSWER)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert result.outcome == "unavailable"
        assert row.status == "awaiting_input"

    async def test_with_transcript_incomplete_marked_resume_reject(self, store) -> None:
        task_id = await _seed_paused(store)
        await store.update(task_id, transcript_incomplete=True)
        child = _child_continues()
        adapter, _ = _build(store=store, one_shot_for={"r": child})
        await adapter.start()

        result = await adapter.resume(task_id, "inaki", _ANSWER)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert result.outcome == "transcript_incomplete"
        assert row.status == "awaiting_input"
        child.execute.assert_not_awaited()

    async def test_reopen_inconsistent_mark_row_no_change_state(
        self, store, tmp_path: Path
    ) -> None:
        task_id = await _seed_paused(store)
        with_ = sqlite3.connect(tmp_path / "background_tasks.db")
        rowid = int(task_id.removeprefix("bg-"))
        with_.execute("DELETE FROM bg_task_messages WHERE task_id = ? AND seq = 1", (rowid,))
        with_.commit()
        with_.close()
        adapter, _ = _build(store=store, one_shot_for={"r": _child_continues()})
        await adapter.start()

        result = await adapter.resume(task_id, "inaki", _ANSWER)
        row = await store.get(task_id, "inaki")
        other = await adapter.resume(task_id, "inaki", _ANSWER)
        await adapter.stop()

        assert result.outcome == "transcript_incomplete"
        assert row.status == "awaiting_input" and row.transcript_incomplete is True
        assert other.outcome == "transcript_incomplete"  # ya marcada: ni se reintenta la carga
        # El motivo del store está en español y es para el log: al LLM le llega un texto fijo
        # en inglés (el `detail` entra tal cual en el tool result del padre).
        assert result.detail == "its saved transcript is inconsistent"
        assert "contiguos" not in (result.detail or "")

    async def test_error_store_reopen_unavailable_retryable_without_mark(
        self, tmp_path: Path, caplog
    ) -> None:
        caplog.set_level(logging.ERROR, logger=_LOGGER)
        broken = BrokenStore(tmp_path / "bg.db", fail=("reabrir_transcript",))
        task_id = await _seed_paused(broken)
        child = _child_continues()
        adapter, _ = _build(store=broken, one_shot_for={"r": child})
        await adapter.start()

        failed = await adapter.resume(task_id, "inaki", _ANSWER)
        row = await broken.get(task_id, "inaki")
        broken.fail.clear()
        retry = await adapter.resume(task_id, "inaki", _ANSWER)
        await _until(lambda: task_id not in adapter._tasks)
        await adapter.stop()

        assert row is not None
        assert failed.outcome == "unavailable"
        assert row.status == "awaiting_input" and row.transcript_incomplete is False
        assert any(_CAPACITY in r.getMessage() for r in _errors(caplog))
        assert retry.outcome == "resumed"

    async def test_without_iterations_remaining_no_reservation_stay_awaiting_input(
        self, store
    ) -> None:
        task_id = await _seed_paused(store)
        await store.update(task_id, iterations_used=5)  # la fila sembrada tiene max=5
        child = _child_continues()
        adapter, _ = _build(store=store, one_shot_for={"r": child})
        await adapter.start()

        result = await adapter.resume(task_id, "inaki", _ANSWER)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert result.outcome == "no_iterations_left"
        assert row.status == "awaiting_input"
        child.execute.assert_not_awaited()

    async def test_agent_id_different_row_target_mismatch(self, store) -> None:
        task_id = await _seed_paused(store)
        adapter, _ = _build(store=store, one_shot_for={"r": _child_continues()})
        await adapter.start()

        mal = await adapter.resume(task_id, "inaki", _ANSWER, target_agent_id="otro")
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert mal.outcome == "target_mismatch" and mal.target_agent_id == "r"
        assert row.status == "awaiting_input"

    async def test_target_outside_allow_list_target_not_allowed(self, store) -> None:
        task_id = await _seed_paused(store)
        adapter, _ = _build(store=store, one_shot_for={"r": _child_continues()})
        await adapter.start()

        no = await adapter.resume(task_id, "inaki", _ANSWER, allowed_targets=["x", "y"])
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert no.outcome == "target_not_allowed"
        assert row.status == "awaiting_input"

    async def test_target_config_no_resolves_unknown_target(self, store) -> None:
        task_id = await _seed_paused(store)
        pool: dict = {}  # la config cambió: "r" ya no existe
        adapter, _ = _build(store=store, one_shot_for=pool)
        await adapter.start()

        no_target = await adapter.resume(task_id, "inaki", _ANSWER)

        def blows_up(_caller, _target):
            raise KeyError("config rota")

        adapter._one_shot_resolver = blows_up
        with_error = await adapter.resume(task_id, "inaki", _ANSWER)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert no_target.outcome == "unknown_target" and with_error.outcome == "unknown_target"
        assert row.status == "awaiting_input"

    async def test_with_consumer_stopped_unavailable(self, store) -> None:
        task_id = await _seed_paused(store)
        adapter, _ = _build(store=store, one_shot_for={"r": _child_continues()})
        await adapter.start()
        await adapter.stop()

        result = await adapter.resume(task_id, "inaki", _ANSWER)

        assert result.outcome == "unavailable"
        assert adapter._tasks[task_id].status == "awaiting_input"


class TestConcurrentResume:
    """4.6 — decisión y reserva síncronas; re-chequeo tras el await de la carga."""

    async def test_two_resume_simultaneous_one_resumed_other_already_resuming(
        self, tmp_path: Path
    ) -> None:
        slow = SlowStore(tmp_path / "bg.db")
        task_id = await _seed_paused(slow)
        child = _child_continues()
        adapter, _ = _build(store=slow, one_shot_for={"r": child})
        await adapter.start()

        first = asyncio.create_task(adapter.resume(task_id, "inaki", "A"))
        await _wait(slow.entered)  # el primero ya reservó y está cargando el transcript
        second = await adapter.resume(task_id, "inaki", "B")
        slow.release.set()
        r1 = await first
        await _until(lambda: task_id not in adapter._tasks)
        await adapter.stop()

        assert r1.outcome == "resumed" and second.outcome == "already_resuming"
        assert slow.openings == 1
        child.execute.assert_awaited_once()
        assert child.execute.await_args.kwargs["task"] == "A"

    async def test_cancel_interleaved_during_load_no_resurrect_task(self, tmp_path: Path) -> None:
        slow = SlowStore(tmp_path / "bg.db")
        task_id = await _seed_paused(slow)
        child = _child_continues()
        adapter, _ = _build(store=slow, one_shot_for={"r": child})
        await adapter.start()

        resume = asyncio.create_task(adapter.resume(task_id, "inaki", _ANSWER))
        await _wait(slow.entered)
        discarded = await adapter.cancel(task_id, "inaki")
        slow.release.set()
        result = await resume
        row = await slow.get(task_id, "inaki")
        await adapter.stop()

        assert discarded.outcome == "dismissed"
        assert row is not None
        assert result.outcome == "not_awaiting"
        assert row.status == "dismissed"
        child.execute.assert_not_awaited()
        assert adapter._resumptions == {} and adapter._resuming == set()

    async def test_cancel_during_write_queued_no_enqueue_segment_2(self, tmp_path: Path) -> None:
        """Guard de `_requeue`: la transición a `queued` es un `await`; un cancel que se cuela
        ahí gana, y el resume no puede encolar ni afirmar `resumed` sobre una task ya cancelada."""
        slow = SlowStoreOnEnqueue(tmp_path / "bg.db")
        task_id = await _seed_paused(slow)
        child = _child_continues()
        adapter, _ = _build(store=slow, one_shot_for={"r": child})
        await adapter.start()

        resume = asyncio.create_task(adapter.resume(task_id, "inaki", _ANSWER))
        await _wait(slow.entered)  # el resume ya está en `queued` (memoria) y escribiendo
        cancelled = await adapter.cancel(task_id, "inaki")
        slow.release.set()
        result = await resume
        await asyncio.sleep(0.05)  # el consumer tuvo ocasión de correr algo si se hubiera encolado
        row = await slow.get(task_id, "inaki")
        await adapter.stop()

        assert cancelled.outcome == "cancelled"
        assert result.outcome == "not_awaiting"
        assert result.status == "cancelled"
        assert row is not None and row.status == "cancelled"
        child.execute.assert_not_awaited()
        assert task_id not in adapter._tasks
        assert adapter._resumptions == {} and adapter._resuming == set()

    async def test_if_consumer_dies_during_load_resume_unavailable_no_touch_nothing(
        self, tmp_path: Path
    ) -> None:
        """Guard de `resume`: tras el `await` de `reopen_transcript` la cola pudo quedarse sin
        consumer; encolar ahí dejaría la task en `queued` para siempre."""
        slow = SlowStore(tmp_path / "bg.db")
        task_id = await _seed_paused(slow)
        child = _child_continues()
        adapter, _ = _build(store=slow, one_shot_for={"r": child})
        await adapter.start()

        resume = asyncio.create_task(adapter.resume(task_id, "inaki", _ANSWER))
        await _wait(slow.entered)
        # Muere SOLO el consumer: la task sigue `awaiting_input` (un `stop()` la interrumpiría
        # y el re-chequeo de estado respondería antes que el del consumer).
        consumer = adapter._consumer_task
        assert consumer is not None
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        slow.release.set()
        result = await resume
        row = await slow.get(task_id, "inaki")
        await adapter.stop()

        assert result.outcome == "unavailable"
        assert row is not None and row.status == "awaiting_input"
        child.execute.assert_not_awaited()
        assert adapter._resumptions == {} and adapter._resuming == set()

    async def test_reservation_released_resume_fail(self, tmp_path: Path) -> None:
        broken = BrokenStore(tmp_path / "bg.db", fail=("reabrir_transcript",))
        task_id = await _seed_paused(broken)
        adapter, _ = _build(store=broken, one_shot_for={"r": _child_continues()})
        await adapter.start()

        await adapter.resume(task_id, "inaki", _ANSWER)
        reservations = set(adapter._resuming)
        await adapter.stop()

        assert reservations == set()


class TestHappyResume:
    """4.6 — la misma fila vuelve a `queued` y corre el tramo 2."""

    async def test_resumed_requeue_same_row_cleared_pause(self, store, root: Path) -> None:
        seen: dict = {}
        pool: dict = {}

        async def parent_replies(kw):
            pool["r"] = _child_continues()
            seen["resultado"] = await adapter.resume(_id_of(kw), "inaki", _ANSWER)
            seen["fila"] = await store.get(_id_of(kw), "inaki")
            seen["en_dict"] = adapter._tasks[_id_of(kw)].model_copy()

        pool["r"] = _child_that_pauses()
        parent = _Parent(parent_replies)
        adapter, _ = _build(
            store=store,
            one_shot_for=pool,
            dispatcher=parent,
            max_concurrent=1,  # el tramo 1 retiene el slot: el tramo 2 se queda en `queued`
            workdirs=_manager(root),
        )
        await adapter.start()
        enqueued = await _enqueue_complete(adapter)
        await _until(lambda: "fila" in seen)
        await adapter.stop()

        result, row, en_dict = seen["resultado"], seen["fila"], seen["en_dict"]
        assert result.outcome == "resumed" and result.task_id == enqueued.task_id
        assert result.iterations_left == 3  # max=5, el tramo 1 usó 2 (tool + cierre)
        assert row.id == enqueued.task_id and row.status == "queued"
        assert row.workdir == enqueued.workdir and Path(row.workdir).is_dir()
        # Se limpia lo del tramo 1 y la retención no cuenta 14 días desde la pausa vieja.
        assert row.finished_at is None
        assert row.result is None and row.result_status is None
        assert row.error is None and row.failure is None and row.result_parse_error is False
        assert row.notified is True
        assert row.iterations_used == 2  # se conserva: el presupuesto es acumulado
        assert en_dict.question is None

    async def test_segment_2_see_history_continue_seq(self, store) -> None:
        child2 = _child_continues()
        pool: dict = {"r": _child_that_pauses()}
        parent = _Parent()
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=parent)
        task_id = await _paused_live(adapter)
        pool["r"] = child2

        result = await adapter.resume(task_id, "inaki", _ANSWER)
        await _until(lambda: task_id not in adapter._tasks)
        steps, total = await store.messages(task_id, last_n=50)
        await adapter.stop()

        assert result.outcome == "resumed"
        kw = child2.execute.await_args.kwargs
        assert kw["task"] == _ANSWER
        previous = kw["previous_history"]
        assert [m.role for m in previous] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]
        assert [e.seq for e in steps] == [1, 2, 3, 4, 5, 6]  # el primer mensaje nuevo: seq=N+1
        assert total == 6 and steps[4].role is Role.USER and steps[4].content == _ANSWER

    async def test_budget_row_under_used_timeout_renewed(self, store) -> None:
        child2 = _child_continues()
        pool: dict = {"r": _child_that_pauses()}
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=_Parent())
        task_id = await _paused_live(adapter, max_iterations=10, timeout_seconds=300)
        pool["r"] = child2

        await adapter.resume(task_id, "inaki", _ANSWER)
        await _until(lambda: task_id not in adapter._tasks)
        await adapter.stop()

        kw = child2.execute.await_args.kwargs
        assert kw["max_iterations"] == 8  # max 10 - 2 usadas en el tramo 1
        assert kw["timeout_seconds"] == 300  # el de la fila, completo, aunque el tramo 1 gastó
        assert kw["system_prompt"].endswith(RESULT_FORMAT_FOOTER_PAUSABLE)

    async def test_segment_2_use_recorder_reopened_history_copy(self, store) -> None:
        child2 = _child_continues()
        pool: dict = {"r": _child_that_pauses()}
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=_Parent())
        task_id = await _paused_live(adapter)
        pool["r"] = child2

        await adapter.resume(task_id, "inaki", _ANSWER)
        await _until(lambda: task_id not in adapter._tasks)
        await adapter.stop()

        kw = child2.execute.await_args.kwargs
        assert kw["recorder"].trace[:4] == kw["previous_history"]
        assert len(kw["recorder"].trace) == 6  # el tramo 2 agregó 2; la copia no creció
        assert len(kw["previous_history"]) == 4

    async def test_result_segment_2_go_chat_original_accumulate_iterations(self, store) -> None:
        """REQ-RES-14: el resume no trae scope (CLI `("", "")` u otro chat): el `[bg-N]` del
        tramo 2 sale por el `channel/chat_id` de la fila."""
        pool: dict = {"r": _child_that_pauses()}
        parent = _Parent()
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=parent)
        task_id = await _paused_live(adapter)
        pool["r"] = _child_continues(rounds=1)

        await adapter.resume(task_id, "inaki", _ANSWER)
        await _until(lambda: len(parent.calls) == 2 and task_id not in adapter._tasks)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        final = parent.calls[1]
        assert (final["channel"], final["chat_id"]) == ("telegram", "42")
        assert final["prompt"].startswith(f"[{task_id}] success")
        assert row.status == "delivered" and row.notified is True
        assert row.iterations_used == 4  # 2 del tramo 1 + 2 del tramo 2 (tool + cierre)
        assert adapter._resumptions == {}

    async def test_second_pause_return_awaiting_input_with_snapshot_only_segment_2(
        self, store, monkeypatch
    ) -> None:
        pool: dict = {"r": _child_that_pauses()}
        parent = _Parent()
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=parent)
        task_id = await _paused_live(adapter)
        calls: list[tuple[int, int]] = []
        original = store.full_snapshot

        async def spy_on(tid, trace, *, from_seq):
            calls.append((from_seq, len(trace)))
            return await original(tid, trace, from_seq=from_seq)

        monkeypatch.setattr(store, "full_snapshot", spy_on)
        pool["r"] = _child_continues(raw=_json_pause("¿Y la región?"), rounds=1)

        await adapter.resume(task_id, "inaki", _ANSWER)
        await _until(
            lambda: (
                len(parent.calls) == 2
                and (t := adapter._tasks.get(task_id)) is not None
                and t.notified
            )
        )
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert calls == [(4, 8)]  # solo las filas > 4: las del tramo 1 no se tocan
        assert row.status == "awaiting_input"
        assert row.iterations_used == 4
        assert adapter._tasks[task_id].question == "¿Y la región?"

    async def test_second_pause_without_budget_deliver_as_no_resumable(self, store) -> None:
        pool: dict = {"r": _child_that_pauses()}
        parent = _Parent()
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=parent)
        task_id = await _paused_live(adapter, max_iterations=5)  # el tramo 1 usó 2
        pool["r"] = _child_continues(raw=_json_pause("¿Y la región?"), rounds=2)  # +3 => 5/5

        await adapter.resume(task_id, "inaki", _ANSWER)
        await _until(lambda: task_id not in adapter._tasks)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivered" and row.result_status == "needs_input"
        assert "NOT resumable" in parent.calls[1]["prompt"]

    async def test_error_guard_one_shot_failure_child_no_pause(self, store) -> None:
        pool: dict = {"r": _child_that_pauses()}
        parent = _Parent()
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=parent)
        task_id = await _paused_live(adapter)
        child2 = _one_shot()
        child2.execute = AsyncMock(side_effect=ValueError("historial_previo desalineado"))
        pool["r"] = child2

        await adapter.resume(task_id, "inaki", _ANSWER)
        await _until(lambda: task_id not in adapter._tasks)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        assert row.status == "delivered"
        assert row.failure is not None and row.failure.kind == "exception"

    async def test_resume_after_restart_works(self, tmp_path: Path) -> None:
        path = tmp_path / "bg.db"
        store1 = SQLiteBackgroundTaskStore(path)
        adapter1, _ = _build(store=store1, one_shot_for={"r": _child_that_pauses()})
        task_id = await _paused_live(adapter1)
        await adapter1.stop()

        store2 = SQLiteBackgroundTaskStore(path)
        child2 = _child_continues()
        adapter2, _ = _build(store=store2, one_shot_for={"r": child2})
        await adapter2.start()
        result = await adapter2.resume(task_id, "inaki", _ANSWER)
        await _until(lambda: task_id not in adapter2._tasks)
        row = await store2.get(task_id, "inaki")
        await adapter2.stop()

        assert row is not None
        assert result.outcome == "resumed"
        assert row.status == "delivered"
        assert len(child2.execute.await_args.kwargs["previous_history"]) == 4

    async def test_restart_with_segment_2_tail_leave_interrupted_no_return_pause(
        self, tmp_path: Path
    ) -> None:
        """REQ-RES-12: la respuesta viaja en memoria y se pierde CON aviso."""
        path = tmp_path / "bg.db"
        store1 = SQLiteBackgroundTaskStore(path)
        release = asyncio.Event()

        async def parent_replies(kw):
            await adapter1.resume(_id_of(kw), "inaki", _ANSWER)
            await release.wait()  # sigue "procesando": el tramo 2 no arranca (max=1)

        parent1 = _Parent(parent_replies)
        adapter1, _ = _build(
            store=store1,
            one_shot_for={"r": _child_that_pauses()},
            dispatcher=parent1,
            max_concurrent=1,
        )
        await adapter1.start()
        task_id = await _enqueue(adapter1)
        await _until(lambda: adapter1._tasks[task_id].status == "queued")
        await adapter1.stop()

        store2 = SQLiteBackgroundTaskStore(path)
        adapter2, parent2 = _build(store=store2)
        await adapter2.start()
        row = await store2.get(task_id, "inaki")
        adapter2.schedule_post_startup_warnings()
        assert adapter2._warning_task is not None
        await adapter2._warning_task
        await adapter2.stop()

        assert row is not None
        assert adapter1._resumptions == {}
        assert row.status == "interrupted" and row.notified is False
        parent2.dispatch.assert_awaited_once()
        assert task_id in parent2.dispatch.await_args.kwargs["prompt"]


class TestSegment1Guards:
    """4.8 — R1/R2: el tramo 1, que sigue vivo dentro del dispatch, no pisa al tramo 2."""

    async def test_resume_inside_dispatch_segment_1_no_overwrite_state(self, store) -> None:
        """R1 (REQ-RES-11 S1): al volver el dispatch la task sigue en el tramo 2."""
        pool: dict = {}
        retain = asyncio.Event()
        entered = asyncio.Event()
        seen: dict = {}

        async def parent_replies(kw):
            pool["r"] = _child_continues(retain=retain, entered=entered)
            seen["id"] = _id_of(kw)
            seen["handle1"] = asyncio.current_task()
            await adapter.resume(seen["id"], "inaki", _ANSWER)
            await _wait(entered)  # el tramo 2 ya corre (max_concurrent=3) mientras sigo acá

        pool["r"] = _child_that_pauses()
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=_Parent(parent_replies))
        await adapter.start()
        await _enqueue(adapter)
        await _until(lambda: "handle1" in seen)
        await asyncio.wait({seen["handle1"]}, timeout=5)  # el tramo 1 terminó del todo
        await asyncio.sleep(0)
        task = adapter._tasks[seen["id"]]
        row = await store.get(seen["id"], "inaki")
        status = (task.status, row.status, task.notified, task.error)
        retain.set()
        await _until(lambda: seen["id"] not in adapter._tasks)
        await adapter.stop()

        assert status == ("running", "running", True, None)
        assert row.error is None and row.notified is True
        assert row.result is None  # ni `delivered` ni la pregunta vieja pisando al tramo 2

    async def test_if_dispatch_fail_after_resume_segment_1_no_touch_error(
        self, store, monkeypatch
    ) -> None:
        monkeypatch.setattr("inaki.agents.delegation.background_queue._DISPATCH_RETRY_DELAY", 0)
        pool: dict = {}
        retain = asyncio.Event()
        seen: dict = {}

        async def resumes_and_fails(kw):
            if "handle1" not in seen:
                seen["handle1"] = asyncio.current_task()
                pool["r"] = _child_continues(retain=retain)
                await adapter.resume(_id_of(kw), "inaki", _ANSWER)
            raise RuntimeError("provider caído")

        pool["r"] = _child_that_pauses()
        parent = _Parent(resumes_and_fails, resumes_and_fails, resumes_and_fails)
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=parent)
        await adapter.start()
        task_id = await _enqueue(adapter)
        await _until(lambda: "handle1" in seen)
        await asyncio.wait({seen["handle1"]}, timeout=5)  # agotó los 3 intentos
        task = adapter._tasks[task_id]
        row = await store.get(task_id, "inaki")
        status = (len(parent.calls), task.error, task.status)
        retain.set()
        await _until(lambda: task_id not in adapter._tasks)
        await adapter.stop()

        assert status == (3, None, "running")
        assert row.error is None and row.status == "running"

    async def test_second_pause_no_mark_notified_hook_segment_1(self, store) -> None:
        """R1 fino: el tramo 2 vuelve a `awaiting_input` MIENTRAS el tramo 1 sigue en su
        dispatch; el hook del tramo 1 no puede marcar como avisada la pregunta nueva."""
        pool: dict = {}
        seen: dict = {}
        second_in_dispatch = asyncio.Event()
        release_second = asyncio.Event()

        async def segment_1(kw):
            seen["handle1"] = asyncio.current_task()
            pool["r"] = _child_continues(raw=_json_pause("¿Y la región?"))
            await adapter.resume(_id_of(kw), "inaki", _ANSWER)
            await _wait(second_in_dispatch)

        async def segment_2(kw):
            second_in_dispatch.set()
            await _wait(release_second)

        pool["r"] = _child_that_pauses()
        adapter, _ = _build(
            store=store, one_shot_for=pool, dispatcher=_Parent(segment_1, segment_2)
        )
        await adapter.start()
        task_id = await _enqueue(adapter)
        await _until(lambda: "handle1" in seen)
        await asyncio.wait({seen["handle1"]}, timeout=5)  # el hook del tramo 1 ya corrió
        task = adapter._tasks[task_id]
        unwarned = (task.status, task.notified)
        row = await store.get(task_id, "inaki")
        release_second.set()
        await _until(lambda: adapter._tasks[task_id].notified)
        await adapter.stop()

        assert unwarned == ("awaiting_input", False)
        assert row.notified is False
        assert adapter._tasks[task_id].question == "¿Y la región?"

    async def test_handle_segment_2_stay_registered_cancel_cut(self, store) -> None:
        """R2 (REQ-RES-11 S2): el `_forget_handle` del tramo 1 no borra el handle del 2."""
        pool: dict = {}
        entered = asyncio.Event()
        cut_off = asyncio.Event()
        seen: dict = {}

        async def segment_1(kw):
            seen["handle1"] = asyncio.current_task()
            pool["r"] = _child_continues(retain=asyncio.Event(), entered=entered, cut_off=cut_off)
            await adapter.resume(_id_of(kw), "inaki", _ANSWER)
            await _wait(entered)

        pool["r"] = _child_that_pauses()
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=_Parent(segment_1))
        await adapter.start()
        task_id = await _enqueue(adapter)
        await _until(lambda: "handle1" in seen)
        await asyncio.wait({seen["handle1"]}, timeout=5)
        await asyncio.sleep(0)  # los done callbacks del tramo 1 ya corrieron
        handle2 = adapter._handles.get(task_id)

        output = await adapter.cancel(task_id, "inaki")
        await _wait(cut_off)  # el hijo del tramo 2 recibió el corte
        await adapter.stop()

        assert handle2 is not None and handle2 is not seen["handle1"]
        assert output.outcome == "cancelled"

    async def test_stop_wait_cut_segment_2_registered(self, store) -> None:
        pool: dict = {}
        entered = asyncio.Event()
        cut_off = asyncio.Event()
        seen: dict = {}

        async def segment_1(kw):
            seen["handle1"] = asyncio.current_task()
            pool["r"] = _child_continues(retain=asyncio.Event(), entered=entered, cut_off=cut_off)
            await adapter.resume(_id_of(kw), "inaki", _ANSWER)
            await _wait(entered)

        pool["r"] = _child_that_pauses()
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=_Parent(segment_1))
        await adapter.start()
        task_id = await _enqueue(adapter)
        await _until(lambda: "handle1" in seen)
        await asyncio.wait({seen["handle1"]}, timeout=5)
        await asyncio.sleep(0)

        await adapter.stop()

        assert cut_off.is_set()
        row = await _reopen_and_read(store, task_id)
        assert row.status == "interrupted"

    async def test_cancel_re_requeued_no_cut_turn_parent(self, store) -> None:
        """Entre el resume y el handle del tramo 2, un cancel NO puede cortar el handle 1: es el
        turno del padre que está procesando la pregunta."""
        pool: dict = {}
        seen: dict = {}

        async def segment_1(kw):
            pool["r"] = _child_continues()
            seen["resume"] = await adapter.resume(_id_of(kw), "inaki", _ANSWER)
            seen["cancel"] = await adapter.cancel(_id_of(kw), "inaki")
            await asyncio.sleep(0)  # un CancelledError pendiente del handle 1 saltaría acá
            seen["sobrevivio"] = True

        pool["r"] = _child_that_pauses()
        adapter, _ = _build(store=store, one_shot_for=pool, dispatcher=_Parent(segment_1))
        await adapter.start()
        await _enqueue(adapter)
        await _until(lambda: "cancel" in seen)
        await _until(lambda: not adapter._handles)
        await adapter.stop()

        assert seen["resume"].outcome == "resumed"
        assert seen["cancel"].outcome == "cancelled"
        assert seen.get("sobrevivio") is True
        assert adapter._resumptions == {}

    async def test_stop_cut_segment_1_stay_dispatch(self, store) -> None:
        """El tramo 1 en entrega ya no está en `_handles` (el resume lo movió): `stop()` igual
        lo corta y lo espera."""
        seen: dict = {}
        eternal = asyncio.Event()
        pool: dict = {"r": _child_that_pauses()}

        async def segment_1(kw):
            seen["handle1"] = asyncio.current_task()
            pool["r"] = _child_continues()
            await adapter.resume(_id_of(kw), "inaki", _ANSWER)
            seen["resumido"] = True
            await eternal.wait()  # el padre sigue "procesando" para siempre

        adapter, _ = _build(
            store=store, one_shot_for=pool, dispatcher=_Parent(segment_1), max_concurrent=1
        )
        await adapter.start()
        await _enqueue(adapter)
        await _until(lambda: "resumido" in seen)

        await adapter.stop()

        assert seen["handle1"].done()

    async def test_with_max_concurrent_1_resume_inside_dispatch_no_do_deadlock(self, store) -> None:
        """REQ-RES-11 S3: el tramo 1 libera el slot al terminar y recién ahí arranca el 2."""
        pool: dict = {}
        child2 = _child_continues()

        async def segment_1(kw):
            pool["r"] = child2
            await adapter.resume(_id_of(kw), "inaki", _ANSWER)

        pool["r"] = _child_that_pauses()
        adapter, _ = _build(
            store=store, one_shot_for=pool, dispatcher=_Parent(segment_1), max_concurrent=1
        )
        await adapter.start()
        task_id = await _enqueue(adapter)
        await _until(lambda: task_id not in adapter._tasks)
        row = await store.get(task_id, "inaki")
        await adapter.stop()

        child2.execute.assert_awaited_once()
        assert row.status == "delivered"

    async def test_forget_handle_only_delete_own(self) -> None:
        adapter, _ = _build()
        old = asyncio.ensure_future(asyncio.sleep(0))
        new_value = asyncio.ensure_future(asyncio.sleep(0))
        await asyncio.gather(old, new_value)

        adapter._handles["bg-1"] = new_value
        adapter._forget_handle("bg-1", old)
        continues = adapter._handles.get("bg-1")
        adapter._forget_handle("bg-1", new_value)

        assert continues is new_value
        assert "bg-1" not in adapter._handles

    async def test_forget_handle_removes_deliver(self) -> None:
        adapter, _ = _build()
        h = asyncio.ensure_future(asyncio.sleep(0))
        await h
        adapter._in_delivery.add(h)

        adapter._forget_handle("bg-1", h)

        assert adapter._in_delivery == set()

    async def test_resumptions_no_leaks_after_cut_nor_stop(self, store) -> None:
        pool: dict = {}

        seen: dict = {}

        async def segment_1(kw):
            pool["r"] = _child_continues(retain=asyncio.Event())
            await adapter.resume(_id_of(kw), "inaki", _ANSWER)
            seen["resumido"] = True
            await asyncio.Event().wait()  # el tramo 1 retiene el slot: el 2 sigue en cola

        pool["r"] = _child_that_pauses()
        adapter, _ = _build(
            store=store, one_shot_for=pool, dispatcher=_Parent(segment_1), max_concurrent=1
        )
        await adapter.start()
        task_id = await _enqueue(adapter)
        await _until(lambda: "resumido" in seen)
        pending = dict(adapter._resumptions)
        await adapter.stop()

        assert set(pending) == {task_id}
        assert adapter._resumptions == {}


async def _reopen_and_read(store, task_id: str, caller: str = "inaki"):
    await store.open()
    return await store.get(task_id, caller)
