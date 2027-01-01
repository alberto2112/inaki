"""Tests de ``IdentifyUseCase`` — UID-8..11, IG-5, UM-6, CI-7, CI-12."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import TokenOrigin, RegistrationToken, generate_token
from inaki.identity.domain.user import User, Link
from inaki.identity.rate_limit import RedemptionLimiter
from inaki.identity.settings import IdentitySettings
from inaki.identity.use_cases.identify import IdentifyUseCase
from inaki.kernel.domain.identity import UserRole
from inaki.shared.errors import RedemptionsExhaustedError, InvalidTokenError

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


class _Delivery:
    def __init__(self, failure: bool = False) -> None:
        self.sent: list[tuple[str, str, str]] = []
        self.failure = failure

    async def send(self, target: str, text: str, *, agent_id: str) -> None:
        if self.failure:
            raise RuntimeError("canal caído")
        self.sent.append((target, text, agent_id))


class _Relabeler:
    def __init__(self, failure: bool = False) -> None:
        self.links: list[Link] = []
        self.failure = failure

    async def execute(self, link: Link) -> bool:
        if self.failure:
            raise RuntimeError("memoria caída")
        self.links.append(link)
        return True


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(tmp_path / "identity.db")))


def _build(store, *, delivery=None, relabeler=None, limiter=None) -> IdentifyUseCase:
    return IdentifyUseCase(
        store=store,
        limiter=limiter or RedemptionLimiter(max_failed=5),
        relabeler=relabeler or _Relabeler(),
        delivery=delivery or _Delivery(),
        clock=lambda: NOW,
    )


async def _signup_with_token(store, slug: str = "alberto", role: UserRole = UserRole.OPERATOR):
    await store.create_user(User(id=slug, name="Alberto", role=role, created_at=NOW))
    generated = generate_token()
    await store.issue_token(
        RegistrationToken(
            sha256=generated.sha256,
            user_id=slug,
            source=TokenOrigin.INVITATION,
            created_at=NOW,
            expires=NOW + timedelta(hours=24),
        )
    )
    return generated.display()


async def test_resolve_linked(store) -> None:
    uc = _build(store)
    token = await _signup_with_token(store)
    await uc.redeem(token, "telegram", "1", "@beto", agent_id="a1")

    resolved_value = await uc.resolver("telegram", "1")

    assert resolved_value is not None
    assert (resolved_value.user_id, resolved_value.role) == ("alberto", UserRole.OPERATOR)
    assert await uc.resolver("telegram", "2") is None


async def test_resolve_revoked_none(store) -> None:
    uc = _build(store)
    token = await _signup_with_token(store)
    await uc.redeem(token, "telegram", "1", "@beto", agent_id="a1")

    await store.revoke_user("alberto", NOW)

    assert await uc.resolver("telegram", "1") is None


async def test_redemption_ok(store) -> None:
    relabeler = _Relabeler()
    uc = _build(store, relabeler=relabeler)
    token = await _signup_with_token(store)

    resolved_value = await uc.redeem(token, "telegram", "1", "@beto", agent_id="a1")

    assert resolved_value.user_id == "alberto"
    assert [(v.channel, v.external_id, v.label) for v in relabeler.links] == [
        ("telegram", "1", "@beto")
    ]


async def test_invalid_redemption_raises(store) -> None:
    uc = _build(store)

    with pytest.raises(InvalidTokenError):
        await uc.redeem("ABCD-EFGH", "telegram", "1", "x", agent_id="a1")
    with pytest.raises(InvalidTokenError):  # ni forma de token
        await uc.redeem("hola, qué tal", "telegram", "1", "x", agent_id="a1")


async def test_exhausted_redemptions_raises(store) -> None:
    uc = _build(store)
    for _ in range(5):
        with pytest.raises(InvalidTokenError):
            await uc.redeem("ABCD-EFGH", "telegram", "1", "x", agent_id="a1")

    assert await uc.is_blocked("telegram", "1") is True
    token = await _signup_with_token(store)
    # El 6º intento no se valida: ni siquiera uno correcto.
    with pytest.raises(RedemptionsExhaustedError):
        await uc.redeem(token, "telegram", "1", "x", agent_id="a2")
    assert await uc.resolver("telegram", "1") is None
    assert await uc.is_blocked("telegram", "otro") is False


async def test_warning_via_other_doors_without_history(store) -> None:
    delivery = _Delivery()
    uc = _build(store, delivery=delivery)
    token = await _signup_with_token(store)
    await uc.redeem(token, "telegram", "1", "@beto", agent_id="a1")
    assert delivery.sent == []  # primer vínculo: no hay otras puertas

    generated = generate_token()
    await store.issue_token(
        RegistrationToken(
            sha256=generated.sha256,
            user_id="alberto",
            source=TokenOrigin.INVITATION,
            created_at=NOW,
            expires=NOW + timedelta(hours=24),
        )
    )
    await uc.redeem(generated.display(), "gateway", "tel", "Pixel", agent_id="a2")

    # Avisa por la puerta VIEJA, con el agente por el que entró el canje, y solo a ella.
    assert [(d, a) for d, _, a in delivery.sent] == [("telegram:1", "a2")]
    assert "gateway" in delivery.sent[0][1]


async def test_first_link_does_not_warn(store) -> None:
    delivery = _Delivery()
    uc = _build(store, delivery=delivery)
    token = await _signup_with_token(store)

    await uc.redeem(token, "telegram", "1", "@beto", agent_id="a1")

    assert delivery.sent == []


async def test_warning_fails_logs_warning_and_link_stays_active(store, caplog) -> None:
    uc = _build(store, delivery=_Delivery(failure=True))
    await uc.redeem(await _signup_with_token(store), "telegram", "1", "@beto", agent_id="a1")
    generated = generate_token()
    await store.issue_token(
        RegistrationToken(
            sha256=generated.sha256,
            user_id="alberto",
            source=TokenOrigin.INVITATION,
            created_at=NOW,
            expires=NOW + timedelta(hours=24),
        )
    )

    with caplog.at_level(logging.WARNING):
        resolved_value = await uc.redeem(
            generated.display(), "gateway", "tel", "Pixel", agent_id="a1"
        )

    assert resolved_value.user_id == "alberto"
    assert await uc.resolver("gateway", "tel") is not None
    assert any(
        r.levelno == logging.WARNING and "telegram:1" in r.getMessage() for r in caplog.records
    )


async def test_relabel_fails_does_not_undo(store, caplog) -> None:
    uc = _build(store, relabeler=_Relabeler(failure=True))
    token = await _signup_with_token(store)

    with caplog.at_level(logging.ERROR):
        resolved_value = await uc.redeem(token, "telegram", "1", "@beto", agent_id="a1")

    assert resolved_value.user_id == "alberto"
    assert await uc.resolver("telegram", "1") is not None
    assert any(r.levelno >= logging.ERROR for r in caplog.records)


async def test_token_does_not_appear_in_logs(store, caplog) -> None:
    uc = _build(
        store,
        delivery=_Delivery(failure=True),
        relabeler=_Relabeler(failure=True),
    )
    token = await _signup_with_token(store)
    await uc.redeem(token, "telegram", "1", "@beto", agent_id="a1")
    second = generate_token()
    await store.issue_token(
        RegistrationToken(
            sha256=second.sha256,
            user_id="alberto",
            source=TokenOrigin.INVITATION,
            created_at=NOW,
            expires=NOW + timedelta(hours=24),
        )
    )
    bad = "ZZZZ-2222"

    with caplog.at_level(logging.DEBUG):
        await uc.redeem(second.display(), "gateway", "t", "P", agent_id="a1")
        with pytest.raises(InvalidTokenError) as exc:
            await uc.redeem(bad, "telegram", "9", "x", agent_id="a1")
        with pytest.raises(InvalidTokenError) as exc2:
            await uc.redeem(token, "telegram", "9", "x", agent_id="a1")  # ya usado

    for secret in (token, second.display(), bad):
        flat = secret.replace("-", "")
        assert secret not in caplog.text and flat not in caplog.text
        assert secret not in str(exc.value) + str(exc2.value)
        assert flat not in str(exc.value) + str(exc2.value)


async def test_concurrent_burst_does_not_exceed_cap(store) -> None:
    """Intentos simultáneos desde una puerta (Telegram corre con concurrent_updates):
    solo ``max_failed`` llegan a validarse; el resto se corta sin validar."""
    import asyncio

    uc = _build(store)

    results = await asyncio.gather(
        *(uc.redeem("ABCD-EFGH", "telegram", "1", "x", agent_id="a1") for _ in range(20)),
        return_exceptions=True,
    )

    invalid = [r for r in results if isinstance(r, InvalidTokenError)]
    exhausted = [r for r in results if isinstance(r, RedemptionsExhaustedError)]
    assert (len(invalid), len(exhausted)) == (5, 15)


async def test_correct_redemption_does_not_spend_quota(store) -> None:
    """El intento se reserva mientras se valida, pero uno correcto lo devuelve."""
    uc = _build(store, limiter=RedemptionLimiter(max_failed=1))
    token = await _signup_with_token(store)

    await uc.redeem(token, "telegram", "1", "x", agent_id="a1")

    assert await uc.is_blocked("telegram", "1") is False
    with pytest.raises(InvalidTokenError):  # todavía le queda su único intento
        await uc.redeem("ABCD-EFGH", "telegram", "1", "x", agent_id="a1")


async def test_unlink_cuts_that_gate_and_no_other(store) -> None:
    uc = _build(store)
    for external_id, user in (("1", "ana"), ("2", "luis")):
        token = await _signup_with_token(store, user)
        await uc.redeem(token, "gateway", external_id, "x", agent_id="a1")

    assert await uc.unlink("gateway", "1") is True

    assert await uc.resolver("gateway", "1") is None
    assert await uc.resolver("gateway", "2") is not None
    assert await uc.unlink("gateway", "1") is False
