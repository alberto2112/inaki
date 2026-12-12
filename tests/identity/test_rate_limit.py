"""Tests del ``RedemptionLimiter`` — IG-5, CI-7 (reloj controlado con freezegun)."""

from __future__ import annotations

from datetime import timedelta

from freezegun import freeze_time

from inaki.identity.rate_limit import RedemptionLimiter

DOOR = ("telegram", "123")


def _fail(limiter: RedemptionLimiter, times: int, door: tuple[str, str] = DOOR) -> None:
    for _ in range(times):
        limiter.record_failure(*door)


def test_sixth_attempt_blocked() -> None:
    limiter = RedemptionLimiter(max_failed=5)

    _fail(limiter, 4)
    assert limiter.is_blocked(*DOOR) is False  # el 5º intento aún se valida
    _fail(limiter, 1)

    assert limiter.is_blocked(*DOOR) is True  # el 6º ya no se valida


def test_correct_redemption_does_not_count() -> None:
    limiter = RedemptionLimiter(max_failed=5)

    _fail(limiter, 4)
    # Un canje correcto no llama a ``record_failure``: no suma.
    assert limiter.is_blocked(*DOOR) is False
    _fail(limiter, 1)
    assert limiter.is_blocked(*DOOR) is True


def test_window_expires() -> None:
    with freeze_time("2026-11-01 12:00:00") as clock:
        limiter = RedemptionLimiter(max_failed=5)
        _fail(limiter, 5)
        assert limiter.is_blocked(*DOOR) is True

        clock.tick(timedelta(minutes=59))
        assert limiter.is_blocked(*DOOR) is True

        clock.tick(timedelta(minutes=2))
        assert limiter.is_blocked(*DOOR) is False


def test_global_between_bots() -> None:
    # Un único limitador por proceso: da igual por qué bot (agente) entre el intento.
    limiter = RedemptionLimiter(max_failed=5)

    _fail(limiter, 3)  # bot A
    _fail(limiter, 2)  # bot B

    assert limiter.is_blocked(*DOOR) is True
    assert limiter.is_blocked("telegram", "otra") is False
    assert limiter.is_blocked("gateway", "123") is False
