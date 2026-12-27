"""``assemble``: la identidad de usuario como recurso HARNESS-GLOBAL (UID-14, ISM-9, UM-5).

Un solo ``identity.db`` y una sola ``Identity`` para todos los agentes; la tool ``users``
se registra por agente regular sobre el MISMO use case; ``startup()`` reintenta los
reetiquetados pendientes y avisa (sin abortar) cuando no hay ningún operador.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from inaki.app.assembly import assemble
from inaki.app.runtime import HarnessRuntime
from inaki.identity.wiring import Identity
from tests.app.conftest import FakeRegistry, agent_cfg, global_cfg


def _assemble(home: Path, *agents: object, subs: list | None = None) -> HarnessRuntime:
    agent_dirs = {a.id: home / "agents" / "main" / a.id for a in agents}  # type: ignore[attr-defined]
    registry = FakeRegistry(list(agents), subs, agent_dirs=agent_dirs)  # type: ignore[arg-type]
    return assemble(global_cfg(), registry, config_dir=home / "config")  # type: ignore[arg-type]


async def _link(harness: HarnessRuntime, user_id: str, *, operator: bool = False) -> None:
    """Alta + canje directo en el almacén: deja un vínculo SIN reetiquetar."""
    _user, token = await harness.identity.manage.add(user_id, operator=operator)
    await harness.identity.store.redeem_atomic(
        token.sha256, "telegram", "42", "privado", datetime.now(timezone.utc)
    )


def test_identity_is_singleton_harness(home: Path, fake_edges: AsyncMock) -> None:
    """Una ``Identity`` para todo el proceso: las tools ``users`` de cada agente regular
    comparten su ``ManageUsersUseCase`` y el sub-agente no tiene tool."""
    harness = _assemble(home, agent_cfg("dev"), agent_cfg("ops"), subs=[agent_cfg("worker")])

    assert isinstance(harness.identity, Identity)
    dev_tool: Any = harness.agents["dev"].tools._tools["users"]
    ops_tool: Any = harness.agents["ops"].tools._tools["users"]
    assert dev_tool._manage is ops_tool._manage is harness.identity.manage
    assert harness.identity.settings.db_filename == str(home / "data" / "identity.db")


def test_tool_users_registered_per_agent(home: Path, fake_edges: AsyncMock) -> None:
    harness = _assemble(home, agent_cfg("dev"), agent_cfg("ops"), subs=[agent_cfg("worker")])

    dev: Any = harness.agents["dev"].tools._tools["users"]
    ops: Any = harness.agents["ops"].tools._tools["users"]
    assert dev._agent_id == "dev"
    assert ops._agent_id == "ops"
    assert "users" not in harness.agents["worker"].tools._tools


async def test_startup_retries_pending(home: Path, fake_edges: AsyncMock) -> None:
    """Un vínculo con ``reetiquetado_en = NULL`` (el reetiquetado falló o el daemon cayó)
    queda completo tras ``startup()``, con los reetiquetadores reales de cada agente."""
    harness = _assemble(home, agent_cfg("dev"), agent_cfg("ops"))
    await _link(harness, "ana", operator=True)
    assert len(await harness.identity.store.list_pending_relabel()) == 1

    await harness.startup()
    try:
        assert await harness.identity.store.list_pending_relabel() == []
    finally:
        await harness.shutdown()


async def test_zero_operators_warns_does_not_abort(
    home: Path, fake_edges: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _assemble(home, agent_cfg("dev"))

    with caplog.at_level(logging.WARNING, logger="inaki.app.runtime"):
        await harness.startup()
    try:
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("operador" in r.getMessage() for r in warnings)
        assert any("inaki users add" in r.getMessage() for r in warnings)
        assert harness.scheduler.service._task is not None  # el arranque siguió
    finally:
        await harness.shutdown()


async def test_with_one_operator_no_warning(
    home: Path, fake_edges: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _assemble(home, agent_cfg("dev"))
    await harness.identity.manage.add("ana", operator=True)

    with caplog.at_level(logging.WARNING, logger="inaki.app.runtime"):
        await harness.startup()
    try:
        assert not [
            r
            for r in caplog.records
            if r.name == "inaki.app.runtime" and r.levelno >= logging.WARNING
        ]
    finally:
        await harness.shutdown()


async def test_failure_retry_logs_error_and_does_not_abort(
    home: Path, fake_edges: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """``identity.db`` ilegible: el daemon arranca igual, pero el ERROR nombra la capacidad
    perdida (el reetiquetado de vínculos pendientes)."""
    harness = _assemble(home, agent_cfg("dev"))
    harness.relabel_link.retry_pending = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("db rota")
    )

    with caplog.at_level(logging.ERROR, logger="inaki.app.runtime"):
        await harness.startup()
    try:
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any("reetiquetado" in r.getMessage() for r in errors)
        assert harness.scheduler.service._task is not None
    finally:
        await harness.shutdown()


def test_bots_receive_gate_harness(home: Path, fake_edges: AsyncMock) -> None:
    """La pasada de canales inyecta ``identity.identify`` en los ports de cada bot (IG-8)."""
    harness = _assemble(
        home, agent_cfg("dev", channels={"telegram": {"enabled": True, "token": "T"}})
    )

    bot: Any = harness.telegram_bots["dev"]
    assert bot._ports.identity_gate is harness.identity.identify


def _with_memory_on_disk(home: Path, agent_id: str):
    from inaki.config import MemoriesConfig

    cfg = agent_cfg(agent_id)
    return cfg.model_copy(
        update={"memories": MemoriesConfig(db_filename=str(home / "data" / "mem.db"))}
    )


async def test_startup_regenerates_digest_per_agent_missing(
    home: Path, fake_edges: AsyncMock
) -> None:
    """El digest del scope de cada agente se recrea en SU carpeta de entidad al arrancar."""
    from inaki.kernel.domain.memory import MemoryEntry

    harness = _assemble(home, _with_memory_on_disk(home, "dev"), _with_memory_on_disk(home, "ops"))
    for agent, text in (("dev", "de dev"), ("ops", "de ops")):
        await harness.agents[agent].memory.store(
            MemoryEntry(
                content=text,
                embedding=[0.1] * 384,
                relevance=0.9,
                tags=[],
                agent_id=agent,
                channel="telegram",
                chat_id="42",
            )
        )

    await harness.startup()
    try:
        agents = home / "agents" / "main"
        dev = agents / "dev" / "groups" / "telegram" / "42" / "digest.md"
        ops = agents / "ops" / "groups" / "telegram" / "42" / "digest.md"
        assert "de dev" in dev.read_text(encoding="utf-8")
        assert "de ops" in ops.read_text(encoding="utf-8")
        assert "de ops" not in dev.read_text(encoding="utf-8")
    finally:
        await harness.shutdown()


async def test_failure_regenerate_digests_logs_error_and_does_not_abort(
    home: Path, fake_edges: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _assemble(home, agent_cfg("dev"))
    harness.agents["dev"].memory.list_scopes = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("db rota")
    )

    with caplog.at_level(logging.ERROR):
        await harness.startup()
    try:
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any("digests" in r.getMessage() and "dev" in r.getMessage() for r in errors)
        assert harness.scheduler.service._task is not None
    finally:
        await harness.shutdown()
