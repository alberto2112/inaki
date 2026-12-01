"""``ensamblar``: la identidad de usuario como recurso HARNESS-GLOBAL (UID-14, ISM-9, UM-5).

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

from inaki.app.assembly import ensamblar
from inaki.app.runtime import HarnessRuntime
from inaki.identity.wiring import Identity
from tests.app.conftest import RegistryFalso, agent_cfg, global_cfg


def _ensamblar(home: Path, *agentes: object, subs: list | None = None) -> HarnessRuntime:
    registry = RegistryFalso(list(agentes), subs)  # type: ignore[arg-type]
    return ensamblar(global_cfg(), registry, config_dir=home / "config")  # type: ignore[arg-type]


async def _vincular(harness: HarnessRuntime, usuario_id: str, *, operador: bool = False) -> None:
    """Alta + canje directo en el almacén: deja un vínculo SIN reetiquetar."""
    _usuario, token = await harness.identity.manage.add(usuario_id, operador=operador)
    await harness.identity.store.canjear_atomico(
        token.sha256, "telegram", "42", "privado", datetime.now(timezone.utc)
    )


def test_identity_es_singleton_del_harness(home: Path, bordes_falsos: AsyncMock) -> None:
    """Una ``Identity`` para todo el proceso: las tools ``users`` de cada agente regular
    comparten su ``ManageUsersUseCase`` y el sub-agente no tiene tool."""
    harness = _ensamblar(home, agent_cfg("dev"), agent_cfg("ops"), subs=[agent_cfg("worker")])

    assert isinstance(harness.identity, Identity)
    dev_tool: Any = harness.agents["dev"].tools._tools["users"]
    ops_tool: Any = harness.agents["ops"].tools._tools["users"]
    assert dev_tool._manage is ops_tool._manage is harness.identity.manage
    assert harness.identity.settings.db_filename == str(home / "data" / "identity.db")


def test_tool_users_registrada_por_agente(home: Path, bordes_falsos: AsyncMock) -> None:
    harness = _ensamblar(home, agent_cfg("dev"), agent_cfg("ops"), subs=[agent_cfg("worker")])

    dev: Any = harness.agents["dev"].tools._tools["users"]
    ops: Any = harness.agents["ops"].tools._tools["users"]
    assert dev._agent_id == "dev"
    assert ops._agent_id == "ops"
    assert "users" not in harness.agents["worker"].tools._tools


async def test_startup_reintenta_pendientes(home: Path, bordes_falsos: AsyncMock) -> None:
    """Un vínculo con ``reetiquetado_en = NULL`` (el reetiquetado falló o el daemon cayó)
    queda completo tras ``startup()``, con los reetiquetadores reales de cada agente."""
    harness = _ensamblar(home, agent_cfg("dev"), agent_cfg("ops"))
    await _vincular(harness, "ana", operador=True)
    assert len(await harness.identity.store.listar_pendientes_reetiquetado()) == 1

    await harness.startup()
    try:
        assert await harness.identity.store.listar_pendientes_reetiquetado() == []
    finally:
        await harness.shutdown()


async def test_cero_operadores_warning_no_aborta(
    home: Path, bordes_falsos: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _ensamblar(home, agent_cfg("dev"))

    with caplog.at_level(logging.WARNING, logger="inaki.app.runtime"):
        await harness.startup()
    try:
        avisos = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("operador" in r.getMessage() for r in avisos)
        assert any("inaki users add" in r.getMessage() for r in avisos)
        assert harness.scheduler.service._task is not None  # el arranque siguió
    finally:
        await harness.shutdown()


async def test_con_un_operador_no_hay_warning(
    home: Path, bordes_falsos: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _ensamblar(home, agent_cfg("dev"))
    await harness.identity.manage.add("ana", operador=True)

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


async def test_fallo_al_reintentar_loguea_error_y_no_aborta(
    home: Path, bordes_falsos: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """``identity.db`` ilegible: el daemon arranca igual, pero el ERROR nombra la capacidad
    perdida (el reetiquetado de vínculos pendientes)."""
    harness = _ensamblar(home, agent_cfg("dev"))
    harness.reetiquetar_vinculo.reintentar_pendientes = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("db rota")
    )

    with caplog.at_level(logging.ERROR, logger="inaki.app.runtime"):
        await harness.startup()
    try:
        errores = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any("reetiquetado" in r.getMessage() for r in errores)
        assert harness.scheduler.service._task is not None
    finally:
        await harness.shutdown()


def test_los_bots_reciben_la_compuerta_del_harness(home: Path, bordes_falsos: AsyncMock) -> None:
    """La pasada de canales inyecta ``identity.identificar`` en los ports de cada bot (IG-8)."""
    harness = _ensamblar(
        home, agent_cfg("dev", channels={"telegram": {"token": "T", "voice_enabled": False}})
    )

    bot: Any = harness.telegram_bots["dev"]
    assert bot._ports.identity_gate is harness.identity.identificar


def _con_memoria_en_disco(home: Path, agent_id: str):
    from inaki.config import MemoriesConfig

    cfg = agent_cfg(agent_id)
    return cfg.model_copy(
        update={"memories": MemoriesConfig(db_filename=str(home / "data" / "mem.db"))}
    )


async def test_startup_regenera_el_digest_por_agente_faltante(
    home: Path, bordes_falsos: AsyncMock
) -> None:
    """El digest del scope de cada agente se recrea en la ruta nueva (por agente) al arrancar."""
    from inaki.kernel.domain.memory import MemoryEntry

    harness = _ensamblar(
        home, _con_memoria_en_disco(home, "dev"), _con_memoria_en_disco(home, "ops")
    )
    for agente, texto in (("dev", "de dev"), ("ops", "de ops")):
        await harness.agents[agente].memory.store(
            MemoryEntry(
                content=texto,
                embedding=[0.1] * 384,
                relevance=0.9,
                tags=[],
                agent_id=agente,
                channel="telegram",
                chat_id="42",
            )
        )

    await harness.startup()
    try:
        mem = home / "mem"
        assert "de dev" in (mem / "digest_dev_telegram_42.md").read_text(encoding="utf-8")
        assert "de ops" in (mem / "digest_ops_telegram_42.md").read_text(encoding="utf-8")
    finally:
        await harness.shutdown()


async def test_fallo_al_regenerar_digests_loguea_error_y_no_aborta(
    home: Path, bordes_falsos: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    harness = _ensamblar(home, agent_cfg("dev"))
    harness.agents["dev"].memory.list_scopes = AsyncMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("db rota")
    )

    with caplog.at_level(logging.ERROR):
        await harness.startup()
    try:
        errores = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any("digests" in r.getMessage() and "dev" in r.getMessage() for r in errores)
        assert harness.scheduler.service._task is not None
    finally:
        await harness.shutdown()
