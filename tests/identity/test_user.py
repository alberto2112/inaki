"""Tests del dominio de usuario: validación del slug."""

from __future__ import annotations

import pytest

from inaki.identity.domain.user import User
from inaki.kernel.domain.identity import UserRole


@pytest.mark.parametrize("slug", ["al", "alberto", "ana-maria", "a1", "x" * 32, "0-9"])
def test_valid_slug(slug: str) -> None:
    user = User(id=slug, name="Alberto", role=UserRole.OPERATOR)
    assert user.id == slug
    assert user.agents is None
    assert user.revoked_at is None


@pytest.mark.parametrize("slug", ["A_1", "a", "x" * 33, "Alberto", "ana maria", "ana\n", "", "ñu"])
def test_invalid_slug(slug: str) -> None:
    with pytest.raises(ValueError):
        User(id=slug, name="Alberto", role=UserRole.GUEST)
