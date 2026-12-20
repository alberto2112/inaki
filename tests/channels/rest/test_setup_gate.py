"""La compuerta del primer arranque: código de un solo uso, sesión y bloqueo por intentos."""

from __future__ import annotations

import pytest

from inaki.channels.rest.setup_gate import (
    CodeAlreadyUsed,
    GateLocked,
    SetupGate,
    WrongCode,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _gate(clock: _Clock | None = None, announced: list[str] | None = None) -> SetupGate:
    return SetupGate(
        announce=(announced if announced is not None else []).append,
        clock=clock or _Clock(),
    )


def test_announces_a_six_digit_code_on_creation():
    announced: list[str] = []
    gate = _gate(announced=announced)
    assert announced == [gate.code]
    assert len(gate.code) == 6 and gate.code.isdigit()


def test_right_code_opens_a_session_and_cannot_be_redeemed_twice():
    gate = _gate()
    session = gate.redeem(gate.code)
    assert gate.is_session(session)
    with pytest.raises(CodeAlreadyUsed):
        gate.redeem(gate.code)


def test_code_is_accepted_with_spaces_or_dashes():
    gate = _gate()
    code = gate.code
    assert gate.is_session(gate.redeem(f" {code[:3]} {code[3:]}-"))


def test_unknown_or_missing_session_is_rejected():
    gate = _gate()
    gate.redeem(gate.code)
    assert not gate.is_session(None)
    assert not gate.is_session("")
    assert not gate.is_session("not-the-session")


def test_wrong_code_reports_remaining_attempts_and_opens_nothing():
    gate = _gate()
    wrong = "000000" if gate.code != "000000" else "111111"
    with pytest.raises(WrongCode) as exc:
        gate.redeem(wrong)
    assert exc.value.remaining == 4
    assert not gate.is_session(None)


def test_fifth_wrong_attempt_rotates_the_code_and_locks_entry():
    clock, announced = _Clock(), []
    gate = _gate(clock, announced)
    old = gate.code
    wrong = "000000" if old != "000000" else "111111"
    for _ in range(4):
        with pytest.raises(WrongCode):
            gate.redeem(wrong)
    with pytest.raises(GateLocked) as exc:
        gate.redeem(wrong)
    assert exc.value.seconds == 60
    assert gate.code != old and announced == [old, gate.code]
    # Bloqueada: ni el código nuevo entra, y el viejo ya no existe.
    with pytest.raises(GateLocked):
        gate.redeem(gate.code)
    clock.now += 61
    with pytest.raises(WrongCode):
        gate.redeem(old)
    assert gate.is_session(gate.redeem(gate.code))
