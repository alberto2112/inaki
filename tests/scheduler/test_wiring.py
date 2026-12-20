"""``inaki.scheduler.wiring``: el módulo se ensambla solo, sin conocer a los agentes."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from inaki.config import GlobalConfig
from inaki.scheduler.adapters.builtin_tasks import (
    _RECONCILE_MEMORY_BASE_ID,
    CONSOLIDATE_MEMORY_TASK_ID,
    FACE_DEDUP_TASK_ID,
)
from inaki.scheduler.domain.task import ReconcileMemoryPayload
from inaki.scheduler.ports.dispatch import SchedulerDispatchPorts
from inaki.scheduler.wiring import (
    SchedulerBundle,
    build_dispatch_ports,
    build_scheduler,
    reconcile_builtins,
)


def _global_cfg() -> GlobalConfig:
    return GlobalConfig.model_validate(
        {
            "app": {},
            "llm": {},
            "embedding": {},
            "chat_history": {},
            "memories": {"db_filename": ":memory:"},
            "scheduler": {"db_filename": ":memory:"},
        }
    )


def _dispatch() -> SchedulerDispatchPorts:
    return build_dispatch_ports(
        channel_sender=MagicMock(),
        llm_dispatcher=MagicMock(),
        consolidate_all=MagicMock(),
        reconcilers={},
    )


def test_build_scheduler_returns_four_pieces_on_same_repo() -> None:
    bundle = build_scheduler(_global_cfg(), dispatch=_dispatch())

    assert isinstance(bundle, SchedulerBundle)
    assert bundle.use_case._repo is bundle.repo
    assert bundle.service._repo is bundle.repo
    assert bundle.reconciler._repo is bundle.repo


def test_mutation_crud_invalid_view_loop() -> None:
    """El use case no conoce al service: recibe ``on_mutation`` y el wiring lo ata."""
    bundle = build_scheduler(_global_cfg(), dispatch=_dispatch())

    assert bundle.use_case._on_mutation == bundle.service.invalidate


async def test_reconcile_builtins_assigns_ids_stable_order() -> None:
    """Consolidación, una reconciliación por agente (ids secuenciales) y dedup de caras."""
    reconciler = MagicMock()
    reconciler.reconcile_builtin_task = AsyncMock()
    repo = MagicMock()
    repo.list_tasks = AsyncMock(return_value=[])
    bundle = SchedulerBundle(
        repo=repo, use_case=MagicMock(), service=MagicMock(), reconciler=reconciler
    )

    await reconcile_builtins(
        bundle,
        consolidation_schedule="0 3 * * *",
        reconciliations=[("anacleto", "0 4 * * 1"), ("dev", "0 5 * * 1")],
        face_dedup=("0 6 * * *", "anacleto"),
    )

    tasks = [call.args[0] for call in reconciler.reconcile_builtin_task.await_args_list]
    assert [t.id for t in tasks] == [
        CONSOLIDATE_MEMORY_TASK_ID,
        _RECONCILE_MEMORY_BASE_ID,
        _RECONCILE_MEMORY_BASE_ID + 1,
        FACE_DEDUP_TASK_ID,
    ]
    assert tasks[1].trigger_payload.agent_id == "anacleto"
    assert tasks[2].trigger_payload.agent_id == "dev"


async def test_without_face_dedup_no_seeds_task() -> None:
    reconciler = MagicMock()
    reconciler.reconcile_builtin_task = AsyncMock()
    repo = MagicMock()
    repo.list_tasks = AsyncMock(return_value=[])
    bundle = SchedulerBundle(
        repo=repo, use_case=MagicMock(), service=MagicMock(), reconciler=reconciler
    )

    await reconcile_builtins(
        bundle, consolidation_schedule="0 3 * * *", reconciliations=[], face_dedup=None
    )

    assert reconciler.reconcile_builtin_task.await_count == 1


def _real_bundle(tmp_path: Path) -> SchedulerBundle:
    cfg = _global_cfg()
    cfg.scheduler.db_filename = str(tmp_path / "scheduler.db")
    return build_scheduler(cfg, dispatch=_dispatch())


async def _reconcile(bundle: SchedulerBundle, *agent_ids: str) -> dict[int, str]:
    """Reconcilia con esos agentes habilitados y devuelve ``{task_id: agent_id}``."""
    await reconcile_builtins(
        bundle,
        consolidation_schedule="0 3 * * *",
        reconciliations=[(agent_id, "0 4 * * 1") for agent_id in agent_ids],
        face_dedup=None,
    )
    return {
        t.id: t.trigger_payload.agent_id
        for t in await bundle.repo.list_tasks()
        if isinstance(t.trigger_payload, ReconcileMemoryPayload)
    }


async def test_disabling_reconciliation_removes_the_agent_task(tmp_path: Path) -> None:
    bundle = _real_bundle(tmp_path)
    assert await _reconcile(bundle, "anacleto", "dev") == {10: "anacleto", 11: "dev"}

    assert await _reconcile(bundle, "anacleto") == {10: "anacleto"}


async def test_agent_keeps_its_task_when_an_earlier_agent_disables(tmp_path: Path) -> None:
    """El id pertenece al agente, no a su posición: nadie hereda la fila de otro."""
    bundle = _real_bundle(tmp_path)
    await _reconcile(bundle, "anacleto", "dev")

    assert await _reconcile(bundle, "dev") == {11: "dev"}


async def test_new_agent_takes_a_free_id_without_shifting_others(tmp_path: Path) -> None:
    bundle = _real_bundle(tmp_path)
    await _reconcile(bundle, "dev", "zoe")

    tasks = await _reconcile(bundle, "anacleto", "dev", "zoe")

    assert tasks == {10: "dev", 11: "zoe", 12: "anacleto"}


async def test_freed_id_is_reused_by_the_next_new_agent(tmp_path: Path) -> None:
    bundle = _real_bundle(tmp_path)
    await _reconcile(bundle, "anacleto", "dev")
    await _reconcile(bundle, "dev")

    assert await _reconcile(bundle, "dev", "zoe") == {10: "zoe", 11: "dev"}


async def test_only_the_disabled_agent_row_is_removed(tmp_path: Path) -> None:
    bundle = _real_bundle(tmp_path)
    await _reconcile(bundle, "anacleto")
    before = {t.id for t in await bundle.repo.list_tasks()}

    await _reconcile(bundle)

    assert {t.id for t in await bundle.repo.list_tasks()} == before - {10}
