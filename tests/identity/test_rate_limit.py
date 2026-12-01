"""Tests del ``LimitadorDeCanjes`` — IG-5, CI-7 (reloj controlado con freezegun)."""

from __future__ import annotations

from datetime import timedelta

from freezegun import freeze_time

from inaki.identity.rate_limit import LimitadorDeCanjes

PUERTA = ("telegram", "123")


def _fallar(limitador: LimitadorDeCanjes, veces: int, puerta: tuple[str, str] = PUERTA) -> None:
    for _ in range(veces):
        limitador.registrar_fallo(*puerta)


def test_sexto_intento_bloqueado() -> None:
    limitador = LimitadorDeCanjes(maximo_fallidos=5)

    _fallar(limitador, 4)
    assert limitador.esta_bloqueado(*PUERTA) is False  # el 5º intento aún se valida
    _fallar(limitador, 1)

    assert limitador.esta_bloqueado(*PUERTA) is True  # el 6º ya no se valida


def test_canje_correcto_no_cuenta() -> None:
    limitador = LimitadorDeCanjes(maximo_fallidos=5)

    _fallar(limitador, 4)
    # Un canje correcto no llama a ``registrar_fallo``: no suma.
    assert limitador.esta_bloqueado(*PUERTA) is False
    _fallar(limitador, 1)
    assert limitador.esta_bloqueado(*PUERTA) is True


def test_ventana_expira() -> None:
    with freeze_time("2026-11-01 12:00:00") as reloj:
        limitador = LimitadorDeCanjes(maximo_fallidos=5)
        _fallar(limitador, 5)
        assert limitador.esta_bloqueado(*PUERTA) is True

        reloj.tick(timedelta(minutes=59))
        assert limitador.esta_bloqueado(*PUERTA) is True

        reloj.tick(timedelta(minutes=2))
        assert limitador.esta_bloqueado(*PUERTA) is False


def test_global_entre_bots() -> None:
    # Un único limitador por proceso: da igual por qué bot (agente) entre el intento.
    limitador = LimitadorDeCanjes(maximo_fallidos=5)

    _fallar(limitador, 3)  # bot A
    _fallar(limitador, 2)  # bot B

    assert limitador.esta_bloqueado(*PUERTA) is True
    assert limitador.esta_bloqueado("telegram", "otra") is False
    assert limitador.esta_bloqueado("android", "123") is False
