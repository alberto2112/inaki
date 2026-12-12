"""Dominio de identidad del kernel: Rol y UsuarioResuelto."""

from __future__ import annotations

from inaki.kernel.domain.identity import UserRole, ResolvedUser


def test_role_values() -> None:
    assert UserRole.OPERATOR == "operator"
    assert UserRole.GUEST == "guest"
    assert {r.value for r in UserRole} == {"operator", "guest"}


def test_resolved_user_exposes_id_and_name() -> None:
    u = ResolvedUser(user_id="ana", name="Ana", role=UserRole.GUEST)
    assert u.user_id == "ana"
    assert u.name == "Ana"
    assert u.role is UserRole.GUEST
    assert u.agents is None


def test_allows_none_is_all() -> None:
    u = ResolvedUser(user_id="ana", name="Ana", role=UserRole.GUEST, agents=None)
    assert u.allows("cualquiera") is True


def test_allows_list() -> None:
    u = ResolvedUser(user_id="ana", name="Ana", role=UserRole.GUEST, agents=("dev",))
    assert u.allows("dev") is True
    assert u.allows("otro") is False
