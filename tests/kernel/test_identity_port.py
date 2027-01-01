"""Los ports de identidad son implementables por fakes estructurales."""

from __future__ import annotations

from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.kernel.ports.identity_port import IIdentityGate, IIdentityRelabeler
from inaki.shared.identity import IdentityScope


class _ResolverOnly:
    async def resolver(self, channel: str, external_id: str) -> ResolvedUser | None:
        return ResolvedUser(user_id="ana", name="Ana", role=UserRole.GUEST)


class _Gate(_ResolverOnly):
    async def is_blocked(self, channel: str, external_id: str) -> bool:
        return False

    async def redeem(
        self, token: str, channel: str, external_id: str, label: str, *, agent_id: str
    ) -> ResolvedUser:
        return ResolvedUser(user_id="ana", name="Ana", role=UserRole.GUEST)

    async def unlink(self, channel: str, external_id: str) -> bool:
        return True


class _Relabeler:
    async def relabel(self, agent_id: str, source: IdentityScope, target: IdentityScope) -> int:
        return 0


def test_protocols_runtime_checkable_or_conforming_fake() -> None:
    assert isinstance(_Gate(), IIdentityGate)
    assert isinstance(_Relabeler(), IIdentityRelabeler)


def test_gate_requires_blocking_and_redemption_besides_resolve() -> None:
    assert not isinstance(_ResolverOnly(), IIdentityGate)
