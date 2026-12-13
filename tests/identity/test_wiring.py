"""Tests del wiring de identidad — UM-4, UM-5, UID-12."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

from inaki.config import IdentityConfig
from inaki.identity.use_cases.identify import IdentifyUseCase
from inaki.identity.use_cases.manage_users import ManageUsersUseCase
from inaki.identity.wiring import build_identity, build_identity_cli, build_users_tool
from inaki.kernel.ports.identity_port import IIdentityGate


def _cfg(tmp_path: Path) -> IdentityConfig:
    return IdentityConfig(
        db_filename=str(tmp_path / "identity.db"),
        token_ttl_invitacion_hours=2,
        token_ttl_autoservicio_minutes=3,
        canjes_fallidos_por_hora=4,
    )


async def test_build_identity_cli_without_daemon(tmp_path: Path) -> None:
    manage = build_identity_cli(_cfg(tmp_path))

    # Solo identity.db: nada de reetiquetador, entrega ni agentes.
    assert isinstance(manage, ManageUsersUseCase)
    user, token = await manage.add("alberto", operator=True)
    assert user.id == "alberto" and token.display()
    assert (tmp_path / "identity.db").exists()


async def test_build_identity_maps_settings(tmp_path: Path) -> None:
    identity = build_identity(_cfg(tmp_path), relabeler=AsyncMock(), delivery=AsyncMock())

    assert isinstance(identity.identify, IdentifyUseCase)
    assert isinstance(identity.identify, IIdentityGate)
    assert identity.settings.token_ttl_invitation_hours == 2
    assert identity.settings.token_ttl_self_service_minutes == 3
    assert identity.settings.failed_redemptions_per_hour == 4
    # Los tres comparten UN almacén: una revocación vale para todos.
    user, _ = await identity.manage.add("ana")
    await identity.manage.revoke("ana")
    assert await identity.identify.resolver("telegram", "1") is None
    assert user.id == "ana"


async def test_tool_per_agent_same_use_case(tmp_path: Path) -> None:
    identity = build_identity(_cfg(tmp_path), relabeler=AsyncMock(), delivery=AsyncMock())
    sender = AsyncMock()

    tool_a = build_users_tool(
        identity.manage, sender=sender, agent_id="a", server_fingerprint=lambda: None
    )
    tool_b = build_users_tool(
        identity.manage, sender=sender, agent_id="b", server_fingerprint=lambda: None
    )

    assert tool_a is not tool_b
    assert tool_a._manage is tool_b._manage is identity.manage
    assert (tool_a._agent_id, tool_b._agent_id) == ("a", "b")
