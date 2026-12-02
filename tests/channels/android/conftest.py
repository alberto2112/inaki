"""Fixtures del canal Android: app real sobre un ``android.db`` temporal y una compuerta falsa."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from inaki.channels.android.app import create_app
from inaki.channels.android.store import SqliteDispositivos
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from tests.conftest import FakeIdentityGate


def agente_falso(
    agent_id: str,
    history_store: object | None = None,
    *,
    run_agent: object | None = None,
    scope_registry: object | None = None,
    history: object | None = None,
    workspace: Path | None = None,
    transcribe_audio: object | None = None,
    process_photo: object | None = None,
    consolidate_memory: object | None = None,
    llm: object | None = None,
) -> SimpleNamespace:
    """Lo mínimo que el canal lee de un ``AgentRuntime``: ``agent_config.{id,name,description}``,
    ``history_store`` y, para el turno, ``run_agent``, ``scope_registry`` e ``history``.
    Para la media: ``agent_config.workspace.path`` y las capacidades ``transcribe_audio`` /
    ``process_photo`` (``None`` = el agente no las tiene). Para borrar y titular: ``consolidate_memory``
    y ``llm`` (``None`` = el agente no los tiene)."""
    return SimpleNamespace(
        agent_config=SimpleNamespace(
            id=agent_id,
            name=agent_id.capitalize(),
            description=f"Agente {agent_id}",
            workspace=SimpleNamespace(path=str(workspace) if workspace else ""),
        ),
        history_store=history_store,
        run_agent=run_agent,
        scope_registry=scope_registry,
        history=history,
        transcribe_audio=transcribe_audio,
        process_photo=process_photo,
        consolidate_memory=consolidate_memory,
        llm=llm,
    )


@pytest.fixture
def store(tmp_path: Path) -> SqliteDispositivos:
    return SqliteDispositivos(tmp_path / "android.db")


@pytest.fixture
def historial(tmp_path: Path) -> SQLiteHistoryStore:
    """``history.db`` real: las páginas del canal se prueban contra el adapter de verdad."""
    return SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "history.db")))


@pytest.fixture
def marta() -> UsuarioResuelto:
    return UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)


@pytest.fixture
def hacer_cliente(
    store: SqliteDispositivos,
    fake_identity_gate: FakeIdentityGate,
    historial: SQLiteHistoryStore,
) -> Callable[..., TestClient]:
    def _hacer(**kwargs: object) -> TestClient:
        params: dict[str, object] = {
            "store": store,
            "identity_gate": fake_identity_gate,
            "agentes": {
                "dev": agente_falso("dev", historial),
                "ana": agente_falso("ana", historial),
            },
            "rate_limit_per_minute": 1000,
            "pair_limit_per_minute": 1000,
        }
        params.update(kwargs)
        return TestClient(create_app(**params))  # type: ignore[arg-type]

    return _hacer


@pytest.fixture
def cliente(hacer_cliente: Callable[..., TestClient]) -> TestClient:
    return hacer_cliente()


def vincular(
    store: SqliteDispositivos,
    gate: FakeIdentityGate,
    usuario: UsuarioResuelto,
    device_id: str,
    token: str,
) -> dict[str, str]:
    """Deja un dispositivo emparejado a mano (sin pasar por ``/v1/pair``) y da su cabecera."""
    import asyncio

    from inaki.channels.android.auth import hash_token

    asyncio.run(store.crear(device_id, f"Tel-{device_id}", hash_token(token)))
    gate.registrar("android", device_id, usuario)
    return {"Authorization": f"Bearer {token}"}


async def vincular_async(
    store: SqliteDispositivos,
    gate: FakeIdentityGate,
    usuario: UsuarioResuelto,
    device_id: str,
    token: str,
) -> dict[str, str]:
    """Como ``vincular`` pero para tests ``async`` (sin ``asyncio.run``)."""
    from inaki.channels.android.auth import hash_token

    await store.crear(device_id, f"Tel-{device_id}", hash_token(token))
    gate.registrar("android", device_id, usuario)
    return {"Authorization": f"Bearer {token}"}
