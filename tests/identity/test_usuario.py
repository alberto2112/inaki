"""Tests del dominio de usuario: validación del slug."""

from __future__ import annotations

import pytest

from inaki.identity.domain.usuario import Usuario
from inaki.kernel.domain.identity import Rol


@pytest.mark.parametrize("slug", ["al", "alberto", "ana-maria", "a1", "x" * 32, "0-9"])
def test_slug_valido(slug: str) -> None:
    usuario = Usuario(id=slug, nombre="Alberto", rol=Rol.OPERADOR)
    assert usuario.id == slug
    assert usuario.agentes is None
    assert usuario.revocado_en is None


@pytest.mark.parametrize("slug", ["A_1", "a", "x" * 33, "Alberto", "ana maria", "ana\n", "", "ñu"])
def test_slug_invalido(slug: str) -> None:
    with pytest.raises(ValueError):
        Usuario(id=slug, nombre="Alberto", rol=Rol.INVITADO)
