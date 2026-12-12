"""Tests de ``ManageUsersUseCase`` — UID-1/4/7/11/12/13, UM-1, CI-1, CI-13 (SQLite real)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import TokenOrigin, hash_token
from inaki.identity.settings import IdentitySettings
from inaki.identity.use_cases.manage_users import ManageUsersUseCase
from inaki.kernel.domain.identity import UserRole
from inaki.shared.errors import (
    InvalidTokenError,
    UserNotFoundError,
    UserAlreadyExistsError,
)
from inaki.shared.identity import looks_like_token

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(tmp_path / "identity.db")))


@pytest.fixture
def uc(store: SqliteIdentityStore) -> ManageUsersUseCase:
    return ManageUsersUseCase(
        store=store,
        settings=IdentitySettings(
            db_filename="x", token_ttl_invitation_hours=24, token_ttl_self_service_minutes=15
        ),
        clock=lambda: NOW,
    )


async def test_add_operator_prints_token(uc, store) -> None:
    user, token = await uc.add("alberto", operator=True)

    assert (user.id, user.role, user.agents) == ("alberto", UserRole.OPERATOR, None)
    assert looks_like_token(token.display())
    # El token canjea: el primero sale del CLI y es de invitación (24 h).
    _, link = await store.redeem_atomic(token.sha256, "telegram", "1", "x", NOW)
    assert link.user_id == "alberto"


async def test_add_duplicate_fails(uc) -> None:
    await uc.add("alberto", operator=True)

    with pytest.raises(UserAlreadyExistsError):
        await uc.add("alberto")


async def test_add_invalid_slug_fails(uc) -> None:
    with pytest.raises(ValueError, match="Slug de usuario inválido"):
        await uc.add("A_1")


async def test_new_token_invalidates_previous(uc, store) -> None:
    _, first = await uc.add("alberto")
    second = await uc.token("alberto")

    with pytest.raises(InvalidTokenError):
        await store.redeem_atomic(first.sha256, "telegram", "1", "x", NOW)
    await store.redeem_atomic(second.sha256, "telegram", "1", "x", NOW)


async def test_token_origin_and_ttl(uc, store, tmp_path) -> None:
    await uc.add("alberto")
    invitation = await uc.token("alberto")
    self_service = await uc.token("alberto", source=TokenOrigin.SELF_SERVICE)

    # Autoservicio: 15 min. Venció a los 16; la invitación (24 h) seguiría vigente.
    late = NOW + timedelta(minutes=16)
    with pytest.raises(InvalidTokenError):
        await store.redeem_atomic(self_service.sha256, "telegram", "1", "x", late)
    assert hash_token(invitation.display()) == invitation.sha256


async def test_token_of_missing_or_revoked_user_fails(uc) -> None:
    with pytest.raises(UserNotFoundError):
        await uc.token("nadie")
    await uc.add("alberto")
    await uc.revoke("alberto")
    with pytest.raises(UserNotFoundError, match="revocado"):
        await uc.token("alberto")


async def test_revoke_immediate_resolve_none(uc, store) -> None:
    _, token = await uc.add("alberto", operator=True)
    await store.redeem_atomic(token.sha256, "telegram", "1", "x", NOW)
    assert await store.resolver("telegram", "1") is not None

    await uc.revoke("alberto")

    assert await store.resolver("telegram", "1") is None


async def test_revoke_missing_fails(uc) -> None:
    with pytest.raises(UserNotFoundError):
        await uc.revoke("nadie")


async def test_remove_deletes_user_tokens_and_links(uc, store) -> None:
    _, token = await uc.add("alberto", operator=True)
    await store.redeem_atomic(token.sha256, "telegram", "1", "x", NOW)
    await uc.token("alberto")  # un token pendiente también debe irse
    await uc.revoke("alberto")

    await uc.remove("alberto")

    assert await store.get_user("alberto") is None
    assert await store.resolver("telegram", "1") is None
    # El ID queda libre: se puede volver a crear y la puerta vuelve a poder vincularse.
    _, new_value = await uc.add("alberto")
    await store.redeem_atomic(new_value.sha256, "telegram", "1", "x", NOW)
    assert await store.resolver("telegram", "1") is not None


async def test_remove_missing_fails(uc) -> None:
    with pytest.raises(UserNotFoundError):
        await uc.remove("nadie")


async def test_unlink_deletes_link(uc, store) -> None:
    _, token = await uc.add("alberto")
    await store.redeem_atomic(token.sha256, "telegram", "1", "x", NOW)

    assert await uc.unlink("telegram", "1") is True

    assert await store.resolver("telegram", "1") is None
    assert await uc.links("alberto") == []
    assert await uc.unlink("telegram", "1") is False


async def test_role_y_agents_y_rename(uc) -> None:
    await uc.add("alberto")

    await uc.role("alberto", UserRole.OPERATOR)
    await uc.agents("alberto", ["b", "a"])
    await uc.rename("alberto", "Beto")

    user = await uc.show("alberto")
    assert (user.name, user.role, user.agents) == (
        "Beto",
        UserRole.OPERATOR,
        frozenset({"a", "b"}),
    )
    await uc.agents("alberto", None)
    assert (await uc.show("alberto")).agents is None


async def test_show_and_links_of_missing_fail(uc) -> None:
    with pytest.raises(UserNotFoundError):
        await uc.show("nadie")
    with pytest.raises(UserNotFoundError):
        await uc.links("nadie")


async def test_list_returns_all(uc) -> None:
    await uc.add("alberto", operator=True)
    await uc.add("maria")

    assert [u.id for u in await uc.list()] == ["alberto", "maria"]


async def test_zero_operators_counts(uc) -> None:
    assert await uc.count_operators() == 0
    await uc.add("alberto", operator=True)
    await uc.add("maria")
    assert await uc.count_operators() == 1

    # Un operador revocado deja de contar (y de ser operador).
    await uc.revoke("alberto")

    assert await uc.count_operators() == 0


async def test_invalidating_token_leaves_it_unusable(uc, store) -> None:
    _, token = await uc.add("alberto")

    await uc.invalidate(token)

    with pytest.raises(InvalidTokenError):
        await store.redeem_atomic(token.sha256, "telegram", "1", "x", NOW)


async def test_agents_as_string_split_by_comma(uc) -> None:
    """``"dev,ops"`` (string) son dos agentes, no un set de caracteres."""
    user, _ = await uc.add("ana", agents="dev, ops")
    assert user.agents == frozenset({"dev", "ops"})

    await uc.agents("ana", "general")
    assert (await uc.show("ana")).agents == frozenset({"general"})


async def test_agents_empty_or_all_is_all(uc) -> None:
    await uc.add("ana", agents=["dev"])
    values: tuple[str | list[str] | None, ...] = (None, "", "todos", "TODOS", [])
    for value in values:
        await uc.agents("ana", ["dev"])
        await uc.agents("ana", value)
        assert (await uc.show("ana")).agents is None, value


async def test_agents_without_names_is_error(uc) -> None:
    """``","`` o ``[" "]`` son un error de tipeo: ni "todos" ni "ninguno" en silencio."""
    await uc.add("ana")
    for value in (",", " , ", [" "], ["dev", 3]):
        with pytest.raises(ValueError):
            await uc.agents("ana", value)


async def test_agents_list_with_all_or_odd_value(uc) -> None:
    """``["todos"]`` también es todos; un valor no iterable es ``ValueError`` (no
    ``TypeError``), que es lo que la tool y el CLI convierten en un error limpio."""
    await uc.add("ana", agents=["dev"])
    await uc.agents("ana", ["todos"])
    assert (await uc.show("ana")).agents is None

    with pytest.raises(ValueError):
        await uc.agents("ana", 5)  # type: ignore[arg-type]
