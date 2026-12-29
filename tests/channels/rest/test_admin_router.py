"""Tests para el admin REST server — endpoints y auth."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from inaki.scheduler.domain.manual_run_result import ManualRunResult
from inaki.kernel.run_agent import AgentInfoDTO, InspectResult
from inaki.channels.rest.app import create_admin_app
from inaki.channels.rest.routers import admin as admin_router
from inaki.kernel.ports.channel_port import ChannelState, ChannelStatus, IChannel
from inaki.shared.errors import TaskNotFoundError


def _dummy_inspect_result() -> InspectResult:
    return InspectResult(
        user_input="hola",
        memory_digest="",
        all_skills=[],
        selected_skills=[],
        skills_routing_active=False,
        selected_skill_scores=[],
        all_tool_schemas=[],
        selected_tool_schemas=[],
        tools_routing_active=False,
        selected_tool_scores=[],
        system_prompt="",
    )


@pytest.fixture
def mock_app_container() -> MagicMock:
    container = MagicMock()
    container.scheduler.service = MagicMock()
    container.scheduler.service.invalidate = MagicMock()  # síncrono, como el real
    container.consolidate_all = MagicMock()
    container.consolidate_all.execute = AsyncMock(return_value="Consolidación completa")
    # agents dict con un agente mock
    agent_container = MagicMock()
    agent_container.run_agent = MagicMock()
    agent_container.run_agent.inspect = AsyncMock(return_value=_dummy_inspect_result())
    agent_container.run_agent.get_agent_info.return_value = AgentInfoDTO(
        id="general", name="Inaki", description="Asistente general"
    )
    agent_container.consolidate_memory = MagicMock()
    agent_container.consolidate_memory.execute = AsyncMock(return_value="Consolidado 'general'")
    container.agents = {"general": agent_container}
    return container


@pytest.fixture
def admin_app(mock_app_container: MagicMock) -> object:
    return create_admin_app(mock_app_container, admin_auth_key="test-secret")


@pytest.fixture
def admin_app_no_auth(mock_app_container: MagicMock) -> object:
    return create_admin_app(mock_app_container, admin_auth_key=None)


# ---------------------------------------------------------------------------
# GET /health — sin auth
# ---------------------------------------------------------------------------


async def test_health_returns_200(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"


async def test_health_no_auth_required(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.get("/health")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# POST /scheduler/reload — requiere auth
# ---------------------------------------------------------------------------


async def test_scheduler_reload_200_with_valid_key(admin_app, mock_app_container) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post("/scheduler/reload", headers={"X-Admin-Key": "test-secret"})
    assert resp.status_code == 200
    mock_app_container.scheduler.service.invalidate.assert_called_once_with()


async def test_scheduler_reload_401_without_key(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post("/scheduler/reload")
    assert resp.status_code == 401


async def test_scheduler_reload_401_with_wrong_key(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post("/scheduler/reload", headers={"X-Admin-Key": "wrong"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# POST /scheduler/run — requiere auth
# ---------------------------------------------------------------------------


async def test_scheduler_run_200_success(admin_app, mock_app_container) -> None:
    mock_app_container.scheduler.service.run_task_now = AsyncMock(
        return_value=ManualRunResult(task_id=100, success=True, output="ok", error=None)
    )
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post(
            "/scheduler/run", json={"task_id": 100}, headers={"X-Admin-Key": "test-secret"}
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data == {"task_id": 100, "success": True, "output": "ok", "error": None}
    mock_app_container.scheduler.service.run_task_now.assert_awaited_once_with(100)


async def test_scheduler_run_200_trigger_failed_success_false(
    admin_app, mock_app_container
) -> None:
    """El trigger ejecutó pero falló → 200 con success=False (NO es 404)."""
    mock_app_container.scheduler.service.run_task_now = AsyncMock(
        return_value=ManualRunResult(task_id=100, success=False, output=None, error="boom")
    )
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post(
            "/scheduler/run", json={"task_id": 100}, headers={"X-Admin-Key": "test-secret"}
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is False
    assert data["error"] == "boom"


async def test_scheduler_run_404_task_not_found(admin_app, mock_app_container) -> None:
    mock_app_container.scheduler.service.run_task_now = AsyncMock(
        side_effect=TaskNotFoundError("Task 999 not found")
    )
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post(
            "/scheduler/run", json={"task_id": 999}, headers={"X-Admin-Key": "test-secret"}
        )
    assert resp.status_code == 404


async def test_scheduler_run_401_without_key(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post("/scheduler/run", json={"task_id": 100})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# POST /inspect — requiere auth
# ---------------------------------------------------------------------------


async def test_inspect_200_with_valid_key(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post(
            "/inspect",
            json={"agent_id": "general", "mensaje": "hola"},
            headers={"X-Admin-Key": "test-secret"},
        )
    assert resp.status_code == 200


async def test_inspect_401_without_key(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post("/inspect", json={"agent_id": "general", "mensaje": "hola"})
    assert resp.status_code == 401


async def test_inspect_404_unknown_agent(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post(
            "/inspect",
            json={"agent_id": "nonexistent", "mensaje": "hola"},
            headers={"X-Admin-Key": "test-secret"},
        )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# POST /consolidate — requiere auth
# ---------------------------------------------------------------------------


async def test_consolidate_200_with_valid_key(admin_app, mock_app_container) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post("/consolidate", headers={"X-Admin-Key": "test-secret"})
    assert resp.status_code == 200
    mock_app_container.consolidate_all.execute.assert_awaited_once()


async def test_consolidate_401_without_key(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post("/consolidate")
    assert resp.status_code == 401


async def test_consolidate_body_without_agent_id_consolidates_all(
    admin_app, mock_app_container
) -> None:
    """POST /consolidate con body vacío (agent_id ausente) → consolida todos."""
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post("/consolidate", json={}, headers={"X-Admin-Key": "test-secret"})
    assert resp.status_code == 200
    mock_app_container.consolidate_all.execute.assert_awaited_once()


async def test_consolidate_with_agent_id_consolidates_only_that_one(
    admin_app, mock_app_container
) -> None:
    """POST /consolidate con agent_id → consolida SOLO ese agente, no todos.

    Porteado del POST /consolidate de la superficie per-agente eliminada.
    """
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post(
            "/consolidate", json={"agent_id": "general"}, headers={"X-Admin-Key": "test-secret"}
        )
    assert resp.status_code == 200
    assert resp.json()["resultado"] == "Consolidado 'general'"
    agent_container = mock_app_container.agents["general"]
    agent_container.consolidate_memory.execute.assert_awaited_once()
    mock_app_container.consolidate_all.execute.assert_not_called()


async def test_consolidate_unknown_agent_id_404(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post(
            "/consolidate", json={"agent_id": "ghost"}, headers={"X-Admin-Key": "test-secret"}
        )
    assert resp.status_code == 404


async def test_consolidate_memory_disabled_503(admin_app, mock_app_container) -> None:
    """agent_id con la consolidación apagada (consolidate_memory=None) → 503."""
    mock_app_container.agents["general"].consolidate_memory = None
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.post(
            "/consolidate", json={"agent_id": "general"}, headers={"X-Admin-Key": "test-secret"}
        )
    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# GET /admin/agent/info — requiere auth
# ---------------------------------------------------------------------------


async def test_agent_info_200_with_metadata(admin_app) -> None:
    """GET /admin/agent/info → id, name y description del agente.

    Porteado del GET /info de la superficie per-agente eliminada.
    """
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.get(
            "/admin/agent/info",
            params={"agent_id": "general"},
            headers={"X-Admin-Key": "test-secret"},
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data == {"id": "general", "name": "Inaki", "description": "Asistente general"}


async def test_agent_info_404_unknown_agent(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.get(
            "/admin/agent/info",
            params={"agent_id": "ghost"},
            headers={"X-Admin-Key": "test-secret"},
        )
    assert resp.status_code == 404


async def test_agent_info_401_without_auth(admin_app) -> None:
    async with AsyncClient(transport=ASGITransport(app=admin_app), base_url="http://test") as ac:
        resp = await ac.get("/admin/agent/info", params={"agent_id": "general"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Auth deshabilitada — sin auth_key configurada → 403
# ---------------------------------------------------------------------------


async def test_protected_endpoint_403_when_no_auth_key_configured(admin_app_no_auth) -> None:
    async with AsyncClient(
        transport=ASGITransport(app=admin_app_no_auth), base_url="http://test"
    ) as ac:
        resp = await ac.post("/scheduler/reload")
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# GET /admin/status — every channel reports itself
# ---------------------------------------------------------------------------


class _Channel(IChannel):
    def __init__(self, name: str) -> None:
        self.name = name

    async def start(self) -> None: ...

    async def stop(self) -> None: ...


class _Reporting(_Channel):
    async def status(self) -> ChannelStatus | None:
        return ChannelStatus(self.name, ("a", "b"), ChannelState.RETRYING, "no network")


class _Failing(_Channel):
    async def status(self) -> ChannelStatus | None:
        raise RuntimeError("bot123:SECRET")


class _Hanging(_Channel):
    async def status(self) -> ChannelStatus | None:
        await asyncio.Event().wait()
        return None


async def _get_status(app: object, key: str = "test-secret"):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:  # type: ignore[arg-type]
        return await ac.get("/admin/status", headers={"X-Admin-Key": key})


async def test_status_requires_the_key(admin_app, mock_app_container) -> None:
    mock_app_container.channels = ()
    assert (await _get_status(admin_app, "wrong")).status_code in (401, 403)


async def test_status_lists_every_channel(
    admin_app, mock_app_container, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(admin_router, "_CHANNEL_STATUS_TIMEOUT_SECONDS", 0.05)
    mock_app_container.channels = (
        _Failing("broken"),
        _Reporting("slack"),
        _Channel("silent"),
        _Hanging("slow"),
    )

    response = await _get_status(admin_app)

    assert response.status_code == 200
    assert "SECRET" not in response.text
    broken, slack, silent, slow = response.json()["channels"]
    assert slack == {
        "channel": "slack",
        "agents": ["a", "b"],
        "state": "retrying",
        "detail": "no network",
    }
    assert silent == {"channel": "silent", "agents": [], "state": "unknown", "detail": None}
    assert (broken["state"], "RuntimeError" in broken["detail"]) == ("unknown", True)
    assert (slow["channel"], slow["state"]) == ("slow", "unknown")
