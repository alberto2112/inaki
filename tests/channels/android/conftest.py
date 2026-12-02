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
from tests.conftest import FakeIdentityGate


def agente_falso(agent_id: str) -> SimpleNamespace:
    """Lo mínimo que el canal lee de un ``AgentRuntime``: ``agent_config.{id,name,description}``."""
    return SimpleNamespace(
        agent_config=SimpleNamespace(
            id=agent_id, name=agent_id.capitalize(), description=f"Agente {agent_id}"
        )
    )


@pytest.fixture
def store(tmp_path: Path) -> SqliteDispositivos:
    return SqliteDispositivos(tmp_path / "android.db")


@pytest.fixture
def marta() -> UsuarioResuelto:
    return UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)


@pytest.fixture
def hacer_cliente(
    store: SqliteDispositivos, fake_identity_gate: FakeIdentityGate
) -> Callable[..., TestClient]:
    def _hacer(**kwargs: object) -> TestClient:
        params: dict[str, object] = {
            "store": store,
            "identity_gate": fake_identity_gate,
            "agentes": {"dev": agente_falso("dev"), "ana": agente_falso("ana")},
            "rate_limit_per_minute": 1000,
            "pair_limit_per_minute": 1000,
        }
        params.update(kwargs)
        return TestClient(create_app(**params))  # type: ignore[arg-type]

    return _hacer


@pytest.fixture
def cliente(hacer_cliente: Callable[..., TestClient]) -> TestClient:
    return hacer_cliente()
