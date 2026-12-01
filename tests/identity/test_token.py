"""Tests del token de registro: formato, hash normalizado y no filtrado en repr."""

from __future__ import annotations

import hashlib
import re

from inaki.identity.domain.token import generar_token, hashear_token
from inaki.shared.identity import parece_token


def test_formato() -> None:
    for _ in range(50):
        token = generar_token()
        texto = token.mostrar()
        assert re.fullmatch(r"[A-Z2-7]{4}-[A-Z2-7]{4}", texto)
        assert parece_token(texto)
        assert token.sha256 == hashear_token(texto)


def test_hash_normalizado() -> None:
    esperado = hashlib.sha256(b"K7QM-2XPA").hexdigest()
    assert hashear_token("K7QM-2XPA") == esperado
    assert hashear_token("k7qm2xpa") == esperado
    assert hashear_token("  k7qm-2xpa \n") == esperado
    assert hashear_token("K7QM-2XPB") != esperado


def test_no_se_loguea_en_repr() -> None:
    token = generar_token()
    texto = token.mostrar()
    plano = texto.replace("-", "")
    for volcado in (repr(token), str(token), f"{token}", f"{token!r}", "%s" % (token,)):
        assert texto not in volcado
        assert plano not in volcado
