"""Tests de los tipos compartidos de identidad."""

from __future__ import annotations

import pytest

from inaki.shared.identity import (
    CANAL_USUARIO,
    IdentityScope,
    normalizar_token,
    parece_token,
)


@pytest.mark.parametrize("texto", ["K7QM-2XPA", "k7qm-2xpa", "K7QM2XPA", " k7qm-2xpa "])
def test_parece_token_acepta_formas_validas(texto: str) -> None:
    assert parece_token(texto) is True


@pytest.mark.parametrize(
    "texto",
    [
        "",
        "hola",
        "K7QM-2XP",
        "K7QM-2XPAA",
        "K7QM-2XP1",
        "K7QM 2XPA",
        "hola K7QM-2XPA",
        "K7QM--2XPA",
    ],
)
def test_parece_token_rechaza_ruido(texto: str) -> None:
    assert parece_token(texto) is False


def test_normalizar_token_canonico() -> None:
    assert normalizar_token(" k7qm-2xpa ") == "K7QM-2XPA"
    assert normalizar_token("k7qm2xpa") == "K7QM-2XPA"


def test_identity_scope_es_namedtuple_hashable() -> None:
    a = IdentityScope("user", "alberto")
    assert a == ("user", "alberto")
    assert a.channel == "user"
    assert a.chat_id == "alberto"
    assert {a: 1}[IdentityScope("user", "alberto")] == 1
    canal, chat = a
    assert (canal, chat) == ("user", "alberto")


def test_canal_usuario_es_user() -> None:
    assert CANAL_USUARIO == "user"
