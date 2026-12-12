"""El fixture ``fake_identity_gate`` cumple ``IIdentityGate`` y es configurable."""

from __future__ import annotations

from typing import Any

import pytest

from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.kernel.ports.identity_port import IIdentityGate
from inaki.shared.errors import InvalidTokenError


async def test_fake_identity_gate_resolves_registered(fake_identity_gate: Any) -> None:
    gate: Any = fake_identity_gate
    assert isinstance(fake_identity_gate, IIdentityGate)
    assert await gate.resolver("telegram", "1") is None

    ana = ResolvedUser(user_id="ana", name="Ana", role=UserRole.OPERATOR, agents=None)
    gate.register("telegram", "1", ana)

    assert await gate.resolver("telegram", "1") == ana
    assert gate.queries == [("telegram", "1"), ("telegram", "1")]


async def test_fake_identity_gate_blocks_and_redeems(fake_identity_gate: Any) -> None:
    gate: Any = fake_identity_gate
    ana = ResolvedUser(user_id="ana", name="Ana", role=UserRole.GUEST, agents=None)
    gate.register_token("ABCD-2345", ana)
    gate.block("telegram", "9")

    assert await gate.is_blocked("telegram", "9") is True
    assert await gate.is_blocked("telegram", "1") is False
    assert await gate.redeem("ABCD-2345", "telegram", "1", "@ana", agent_id="inaki") == ana
    assert gate.redemptions == [("ABCD-2345", "telegram", "1", "@ana", "inaki")]
    # El canje vincula la puerta.
    assert await gate.resolver("telegram", "1") == ana
    with pytest.raises(InvalidTokenError):
        await gate.redeem("ABCD-2345", "telegram", "2", "@x", agent_id="inaki")
