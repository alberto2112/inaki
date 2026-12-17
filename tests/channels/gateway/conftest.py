"""Fixtures del canal gateway: app real sobre un ``gateway.db`` temporal y una compuerta falsa."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from tests.conftest import FakeIdentityGate


def fake_agent(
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
    tools: object | None = None,
    schedule_task: object | None = None,
    manual_task_runner: object | None = None,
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
        tools=tools,
        schedule_task=schedule_task,
        manual_task_runner=manual_task_runner,
    )


@pytest.fixture
def store(tmp_path: Path) -> SqliteDevices:
    return SqliteDevices(tmp_path / "gateway.db")


@pytest.fixture
def history(tmp_path: Path) -> SQLiteHistoryStore:
    """``history.db`` real: las páginas del canal se prueban contra el adapter de verdad."""
    return SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "history.db")))


@pytest.fixture
def marta() -> ResolvedUser:
    return ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)


@pytest.fixture
def make_client(
    store: SqliteDevices,
    fake_identity_gate: FakeIdentityGate,
    history: SQLiteHistoryStore,
) -> Callable[..., TestClient]:
    def _make(**kwargs: object) -> TestClient:
        params: dict[str, object] = {
            "store": store,
            "identity_gate": fake_identity_gate,
            "agents": {
                "dev": fake_agent("dev", history),
                "ana": fake_agent("ana", history),
            },
            "rate_limit_per_minute": 1000,
            "pair_limit_per_minute": 1000,
        }
        params.update(kwargs)
        return TestClient(create_app(**params))  # type: ignore[arg-type]

    return _make


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()


def link(
    store: SqliteDevices,
    gate: FakeIdentityGate,
    user: ResolvedUser,
    device_id: str,
    token: str,
) -> dict[str, str]:
    """Deja un dispositivo emparejado a mano (sin pasar por ``/v1/pair``) y da su cabecera."""
    import asyncio

    from inaki.channels.gateway.auth import hash_token

    asyncio.run(store.create(device_id, f"Tel-{device_id}", hash_token(token)))
    gate.register("gateway", device_id, user)
    return {"Authorization": f"Bearer {token}"}


async def link_async(
    store: SqliteDevices,
    gate: FakeIdentityGate,
    user: ResolvedUser,
    device_id: str,
    token: str,
) -> dict[str, str]:
    """Como ``link`` pero para tests ``async`` (sin ``asyncio.run``)."""
    from inaki.channels.gateway.auth import hash_token

    await store.create(device_id, f"Tel-{device_id}", hash_token(token))
    gate.register("gateway", device_id, user)
    return {"Authorization": f"Bearer {token}"}
